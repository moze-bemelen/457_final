"""FSM / session simulation with fake connections (no sockets): board fixes, action-name coverage, win, single broadcast,
scores, rematch, forfeit, post-result drop, illegal-message handling, and the reconnect path: pause on drop,
GAME_PAUSED, resume via CONNECT, grace expiry, LEAVE, turn timeout without grace, both-dropped, held reclaim.

Run: python3 src/tests/test_fsm_simulation.py
"""
import os, sys
# src/ is the parent of this tests/ folder; optional argv[1] overrides it
SRC = sys.argv[1] if len(sys.argv) > 1 and os.path.isdir(sys.argv[1]) else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)
for m in ["board","framing","protocol","fsm","connection","session","server","client"]:
    __import__(m)
print("all 8 modules import")

import board as b
g=b.create_board(); assert not b.is_full(g)
for c in range(7):
    for r in range(6): g[r][c]="X" if (c//2+r)%2 else "O"
assert b.is_full(g)
g=b.create_board()
for _ in range(4): b.drop_disc(g,6,"X")
assert b.check_winner(g)=="X", "vertical col 6"
g=b.create_board()
for r,c in [(2,6),(3,5),(4,4),(5,3)]: g[r][c]="O"
assert b.check_winner(g)=="O", "down-left from col 6"
print("board fixes OK")

import fsm, server, session
names=set(server.Server._build_actions(server.Server.__new__(server.Server)).keys()) | set(session.GameSession(players=[None,None]).actions())
missing={a for _,a in fsm.TRANSITIONS.values() if a and a not in names}
assert not missing, missing
print("every FSM action name resolves")

from fsm import Event, State
from protocol import *
class FakeConn:
    def __init__(s,n): s.player_id=None; s.closed=False; s.close_after_flush=False; s.out=[]; s.addr=(n,0); s.sock=n
    def close(s): s.closed=True
def fake_validate(m): return m
server.validate_incoming=fake_validate
class FakeSel:
    def modify(*a,**k): pass
    def unregister(*a): pass
def mk(grace=60):
    S=server.Server.__new__(server.Server)
    S.__init__("h",0,grace=grace); S.sel=FakeSel()
    S.open_listener=lambda **d:None
    S.fsm.actions=S._build_actions()
    S._send=lambda c,m: c.out.append(m)
    S._fire(Event.SERVER_READY)
    a,c=FakeConn("a"),FakeConn("b")
    S._dispatch(a,{"msg_type":CONNECT,"player_id":"A"})
    S._dispatch(c,{"msg_type":CONNECT,"player_id":"B"})
    return S,a,c
S,a,c=mk()
assert S.fsm.state is State.PLAYER_TURN and a.out[-1]["msg_type"]==YOUR_TURN
S._dispatch(c,{"msg_type":MOVE,"col":0}); assert c.out[-1]["code"]==OUT_OF_TURN and S.fsm.state is State.PLAYER_TURN
# third client during game is held, not an FSM crash
d=FakeConn("d"); S._dispatch(d,{"msg_type":CONNECT,"player_id":"D"}); assert d in S.waiting
for i in range(3):
    S._dispatch(a,{"msg_type":MOVE,"col":0}); S._dispatch(c,{"msg_type":MOVE,"col":1})
n=len(c.out); S._dispatch(a,{"msg_type":MOVE,"col":0})
assert S.fsm.state is State.GAME_RESULT
res=[m for m in c.out[n:] if m["msg_type"]==RESULT]; assert len(res)==1 and res[0]["winner"]=="A" and res[0]["scores"]["A"]==1
assert not any(m["msg_type"]==STATE for m in c.out[n:]), "only one end broadcast"
states=[m for m in c.out if m["msg_type"]==STATE]; assert len(states)==6, f"one STATE per non-final move, got {len(states)}"
# drop after result must not become forfeit
S._dispatch(a,{"msg_type":REMATCH,"accept":True}); S._dispatch(c,{"msg_type":REMATCH,"accept":True})
assert S.fsm.state is State.PLAYER_TURN and S.session.turn==1 and S.session.wins==[1,0]
print("win, single broadcast, scores, rematch OK")
import time
def types(conn): return [m["msg_type"] for m in conn.out]
# --- reconnect: a mid-game drop pauses the game instead of forfeiting
S._dispatch(c,{"msg_type":MOVE,"col":3})                       # B moves so the board is non-empty
S._drop(a)
assert S.fsm.state is State.CLIENT_DISCONNECT and S.session is not None and S.session.dropped=={0}
assert not any(m["msg_type"]==RESULT for m in c.out[-2:]), "no forfeit during grace"
assert c.out[-1]["msg_type"]==STATE and c.out[-1]["paused"] and "disconnected" in c.out[-1]["notice"]
assert S.turn_deadline is not None and S.turn_deadline-time.monotonic() > 50, "grace deadline armed"
print("mid-game drop -> CLIENT_DISCONNECT (paused), opponent notified, grace armed OK")
S._dispatch(c,{"msg_type":MOVE,"col":0}); assert c.out[-1]["code"]==GAME_PAUSED and S.fsm.state is State.CLIENT_DISCONNECT
print("MOVE while paused -> GAME_PAUSED OK")
board_before=[r[:] for r in S.session.board]
a2=FakeConn("a2"); S._dispatch(a2,{"msg_type":CONNECT,"player_id":"A"})
assert S.fsm.state is State.PLAYER_TURN and S.session.players[0] is a2 and not S.session.dropped
ra,rc=a2.out[0],[m for m in c.out if m["msg_type"]==STATE_RESUME][-1]
assert ra["msg_type"]==STATE_RESUME and ra["board"]==board_before and rc["board"]==board_before
assert ra["scores"]=={"A":1,"B":0,"draws":0} and ra["color"]=="X" and rc["color"]=="O" and ra["next"]=="A"
assert a2.out[-1]["msg_type"]==YOUR_TURN and ra["rejoined"]=="A"
print("CONNECT with same player_id -> PLAYER_RECONNECTED -> STATE_RESUME to both, board/scores/turn kept OK")
S._dispatch(a2,{"msg_type":MOVE,"col":2}); assert S.session.board[5][2]=="X" and S.fsm.state is State.PLAYER_TURN
print("play continues after resume OK")
# --- grace expiry -> forfeit
S._drop(a2); assert S.fsm.state is State.CLIENT_DISCONNECT
S.turn_deadline=time.monotonic()-1; S._check_turn_timeout()
assert any(m["msg_type"]==RESULT and m["outcome"]==FORFEIT and m["winner"]=="B" for m in c.out)
assert c.close_after_flush and S.session is None and S.fsm.state is State.MATCHMAKING
print("grace expiry -> forfeit -> CLOSE -> MATCHMAKING OK (held client D waiting:", d in S.waiting, ")")
# --- late reconnect after the forfeit is just a new player
late=FakeConn("late"); S._dispatch(late,{"msg_type":CONNECT,"player_id":"A"})
assert not any(m["msg_type"]==STATE_RESUME for m in late.out)
print("reconnect after grace expired -> treated as a new player OK")
# --- grace 0 keeps the old behaviour (immediate forfeit)
S,a,c=mk(grace=0); S._drop(a)
assert any(m["msg_type"]==RESULT and m["outcome"]==FORFEIT for m in c.out) and S.fsm.state is State.MATCHMAKING
print("--grace 0 -> immediate forfeit OK")
# --- LEAVE: intentional quit forfeits at once, no notice
S,a,c=mk(); S._dispatch(a,{"msg_type":LEAVE}); S._process_pending_drops()
assert any(m["msg_type"]==RESULT and m["outcome"]==FORFEIT for m in c.out) and not any(m.get("paused") for m in c.out)
print("LEAVE -> immediate forfeit, no grace OK")
# --- turn timeout (connected but idle) forfeits at once, no grace
S,a,c=mk(); S.turn_deadline=time.monotonic()-1; S._check_turn_timeout()
assert a.out[-2]["code"]==TIMED_OUT and any(m["msg_type"]==RESULT and m["winner"]=="B" for m in c.out)
assert S.fsm.state is State.MATCHMAKING
print("turn timeout -> immediate forfeit, no grace OK")
# --- both players drop during the grace window
S,a,c=mk(); S._drop(a); S._drop(c)
assert S.fsm.state is State.MATCHMAKING and S.session is None and not any(m["msg_type"]==RESULT for m in c.out)
print("second drop while paused -> BOTH_DROPPED -> MATCHMAKING OK")
# --- half-open: a returning client cannot take a live seat; it is held, then attached once the old one drops
S,a,c=mk(); imp=FakeConn("new"); S._dispatch(imp,{"msg_type":CONNECT,"player_id":"A"})
assert imp.out[-1]["code"]==RECLAIM_PENDING and S.session.players[0] is a and S.reclaiming["A"] is imp
S._drop(a)
assert S.session.players[0] is imp and S.fsm.state is State.PLAYER_TURN and imp.out[-2]["msg_type"]==STATE_RESUME
print("CONNECT for a live seat -> RECLAIM_PENDING (held), attached when the old socket drops OK")
# --- resume does not double-prompt the player who stayed (their prompt is still open)
S,a,c=mk(); S._dispatch(a,{"msg_type":MOVE,"col":0})          # now B's turn; B has a YOUR_TURN prompt open
S._drop(a); n=len(c.out); a2=FakeConn("a2"); S._dispatch(a2,{"msg_type":CONNECT,"player_id":"A"})
assert [m["msg_type"] for m in c.out[n:]]==[STATE_RESUME], "no second YOUR_TURN for B"
S._drop(a2); S._dispatch(c,{"msg_type":MOVE,"col":1}); assert c.out[-1]["code"]==GAME_PAUSED
n=len(c.out); a3=FakeConn("a3"); S._dispatch(a3,{"msg_type":CONNECT,"player_id":"A"})
assert [m["msg_type"] for m in c.out[n:]]==[STATE_RESUME,YOUR_TURN], "B re-prompted after GAME_PAUSED"
print("resume re-prompts only when needed (returning player's turn, or MOVE refused while paused) OK")
S,a,c=mk()
for i in range(3):
    S._dispatch(a,{"msg_type":MOVE,"col":0}); S._dispatch(c,{"msg_type":MOVE,"col":1})
S._dispatch(a,{"msg_type":MOVE,"col":0})
S._drop(a)
assert S.session is None and S.fsm.state is State.MATCHMAKING
assert not any(m["msg_type"]==RESULT and m["outcome"]==FORFEIT for m in c.out)
print("drop after GAME_RESULT keeps real result OK")
S,a,c=mk(); S._dispatch(a,{"msg_type":REMATCH,"accept":True}); assert a.out[-1]["code"]==UNEXPECTED_MESSAGE
print("illegal message -> ERROR, no crash OK")
