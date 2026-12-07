# Impairment & Reconnection Test Report

What the Connect-4 server and client do when a client disconnects abruptly (closed terminal window, temporary
network drop, TCP reset, packet impairment), the protocol and FSM changes that let a dropped player rejoin
without losing the game, and the test results. All console output and log lines below are verbatim from the
test run, unedited.
Regenerate with `python src/tests/test_impairment_reconnect.py` (writes `src/tests/capture_output/impairment_*.txt`
and `reconnect_*.txt`).

| Field | Value |
|---|---|
| Captured | 2026-12-06 17:32:40 MST |
| Host | Local test machine (Windows 11, Python 3.15.2), loopback `127.0.0.1` (not yet the CML topology) |
| Impairment server | `python server.py --port 0 --heartbeat 0.5 --liveness 2 --grace 4 --turn-timeout 30` (short timers so the suite runs in ~20 s) |
| Real-client server | `python server.py --port 0` (production defaults: heartbeat 5 s, liveness 15 s, grace 60 s, turn 60 s) |
| Clients | Raw TCP test clients, some through `ImpairmentProxy`; then two real `client.py` processes |
| Transport / framing | Unchanged: TCP `AF_INET`/`SOCK_STREAM`, 4-byte big-endian length prefix + compact JSON |
| Result | **All 4 suites pass**: unit, FSM simulation (40 assertions), socket integration (24 checks), impairment (30 checks) |

---

## 1. Problem: behaviour before this change

Before this change, any mid-game disconnect ended the match as a forfeit as soon as the server noticed it.
Whether the server noticed at all depended on how the client went away:

| Event | What reached the server | Old behaviour |
|---|---|---|
| Terminal window closed / process killed / Ctrl+C | FIN (`recv()` → `b""`) or RST (`ConnectionResetError`) | Detected at once. **Immediate forfeit**, session deleted. Player cannot return. |
| Temporary network drop (cable, Wi-Fi) | **Nothing**: no FIN, no RST (half-open TCP connection) | Not detected. Only the 60 s turn timer ended the game, again by forfeit. A dead client in the matchmaking queue was never removed, so the next player could be matched against it. |
| Packet loss / delay / reordering | Nothing at application level: TCP retransmits and reorders | Game slower but intact. |

## 2. Design: stateful disconnect and reconnect

1. **Liveness.** The server sends `PING` to every connection every `--heartbeat` seconds (default 5 s).
   Any bytes from the client count as proof it is alive; the client's reader thread replies to every PING
   with `PONG`. A connection silent for `--liveness` seconds (default 15 s) is declared dropped. This is
   what detects a half-open connection.
2. **State preservation.** A dropped player's seat is held. The FSM stays in `CLIENT_DISCONNECT` (a
   resting state now) for `--grace` seconds (default 60 s). The `GameSession` keeps the board, scores,
   colours, and whose turn it is. The other player gets a `STATE` notice with `paused: true`, and any
   `MOVE` they send is refused with `GAME_PAUSED`.
3. **Reconnect handshake.** The player re-runs `client.py` with the same `--name`. The server matches the
   `CONNECT` `player_id` to the dropped seat, fires `PLAYER_RECONNECTED`, and binds the new socket to that seat.
4. **Resumption.** Both clients receive `STATE_RESUME`: board, scores, colour, player number, and whose turn it
   is. The player whose turn it is gets `YOUR_TURN`, and play continues exactly where it stopped.
5. **Forfeit when it is right to.** If the grace period ends with no reconnect, the dropped player forfeits as
   before. An intentional quit (`q` or Ctrl+C sends `LEAVE`) and an idle-but-connected player hitting the turn
   timer also forfeit immediately, with no grace period.

### Reconnection sequence

```mermaid
sequenceDiagram
    autonumber
    actor C1 as Client 1 (Player X)
    participant S as Game Server
    actor C2 as Client 2 (Player O)

    Note over C1,C2: Active game in progress (turn: Player X)
    loop every --heartbeat (5 s)
        S-->>C1: PING
        C1->>S: PONG
        S-->>C2: PING
        C2->>S: PONG
    end
    C1-xS: FIN / RST (window closed, crash) or silence > --liveness (network drop)
    Note over S: _drop() -> PLAYER_DROPPED<br/>PLAYER_TURN -> CLIENT_DISCONNECT<br/>board, scores, turn kept in GameSession<br/>grace deadline = now + --grace (60 s)
    S-->>C2: STATE {paused: true, notice: "X disconnected. Game paused..."}
    opt Client 2 tries to move while paused
        C2->>S: MOVE
        S-->>C2: ERROR GAME_PAUSED
    end
    Note over C1: Player re-runs client.py --name X
    C1->>S: CONNECT {player_id: "X"}
    Note over S: player_id matches dropped seat<br/>PLAYER_RECONNECTED -> resume_player<br/>CLIENT_DISCONNECT -> PLAYER_TURN
    S-->>C1: STATE_RESUME (board, scores, color, next: X)
    S-->>C2: STATE_RESUME (board, scores, color, next: X)
    S-->>C1: YOUR_TURN
    Note over C1,C2: Game resumes without state loss
    alt no CONNECT before the grace deadline
        Note over S: FORFEIT_DECIDED -> GAME_RESULT -> MATCHMAKING
        S-->>C2: RESULT {outcome: FORFEIT, winner: O}
        S-->>C2: CLOSE
    end
```

## 3. Protocol changes

### New and changed messages

| Message | Direction | Fields | Purpose |
|---|---|---|---|
| `PING` | SERVER → CLIENT | `timestamp` | Liveness probe, sent to every connection (in game or queued) every `--heartbeat` s |
| `PONG` | CLIENT → SERVER | `timestamp` | Reply to `PING`. Sent from the client's reader thread, so it works while the player sits at a prompt |
| `LEAVE` | CLIENT → SERVER | `timestamp` | Intentional quit (`q`, Ctrl+C): forfeit now, no reconnect grace |
| `STATE_RESUME` | SERVER → CLIENTS | same as `WELCOME` + `rejoined` | Sent to both players after a reconnect. `color`, `player_num`, `opponent`, `next`, `board`, `guide`, `scores`, `rejoined` |
| `STATE` (extended) | SERVER → CLIENT | + `paused: true`, `notice` | Tells the remaining player the opponent dropped and the game is paused |
| `CONNECT` (reused) | CLIENT → SERVER | `player_id` | Unchanged format. If `player_id` matches a dropped seat during grace, it is a reconnect |

### New error codes

| Code | When |
|---|---|
| `GAME_PAUSED` | A `MOVE` arrives while the opponent is disconnected (`CLIENT_DISCONNECT`) |
| `RECLAIM_PENDING` | A `CONNECT` names a seat whose old socket still looks alive (half-open, not yet past `--liveness`). The new connection is held and attached as soon as the old one is declared dropped. A seat with a connection that still answers `PING` can never be taken |

### Timers (server command line)

| Flag | Default | Meaning |
|---|---|---|
| `--heartbeat` | 5 s | Interval between `PING`s |
| `--liveness` | 15 s | Silence before a connection is declared dropped (3 missed heartbeats) |
| `--grace` | 60 s | How long a dropped seat is held. `--grace 0` restores the old immediate-forfeit behaviour |
| `--turn-timeout` | 60 s | Unchanged. An idle player who is still connected forfeits with no grace. The returning player gets a fresh turn clock |

The client also treats 20 s with no bytes from the server (normally a PING arrives every 5 s) as a lost
connection (`socket.settimeout`), so a client no longer hangs forever on a dead server.

## 4. FSM changes

One new event, two new transitions. `CLIENT_DISCONNECT` becomes a resting state: `Server._next_event()`
returns `None` there until a reconnect, a second drop, or `forfeit_now` (grace expired, `LEAVE`, turn timeout).

| From | Event | To | Action |
|---|---|---|---|
| `CLIENT_DISCONNECT` | `PLAYER_RECONNECTED` *(new)* | `PLAYER_TURN` | `resume_player`: bind the new socket to the seat, send `STATE_RESUME` to both, send `YOUR_TURN` if needed |
| `CLIENT_DISCONNECT` | `PLAYER_DROPPED` *(new)* | `CLIENT_DISCONNECT` | `mark_player_gone` (the second player drops while paused → `BOTH_DROPPED` follows) |
| `CLIENT_DISCONNECT` | `FORFEIT_DECIDED` | `GAME_RESULT` | Unchanged, now fired only when `forfeit_now` is set or `--grace 0` |
| `CLIENT_DISCONNECT` | `BOTH_DROPPED` | `MATCHMAKING` | Unchanged |
| `GAME_RESULT` | `PLAYER_DROPPED` | `MATCHMAKING` | Unchanged: a finished game is not resumed |

```mermaid
stateDiagram-v2
    PLAYER_TURN --> CLIENT_DISCONNECT : PLAYER_DROPPED (FIN/RST, heartbeat silence, LEAVE, turn timeout)
    CLIENT_DISCONNECT --> PLAYER_TURN : PLAYER_RECONNECTED (CONNECT, same player_id) / STATE_RESUME
    CLIENT_DISCONNECT --> CLIENT_DISCONNECT : PLAYER_DROPPED (other player)
    CLIENT_DISCONNECT --> GAME_RESULT : FORFEIT_DECIDED (grace expired, LEAVE, turn timeout)
    CLIENT_DISCONNECT --> MATCHMAKING : BOTH_DROPPED
    GAME_RESULT --> MATCHMAKING : RESULT_SENT
```

## 5. Code changes

About 230 added lines of production code (including comments), no restructuring. Every socket failure still goes through `Server._drop()`.

| File | Change |
|---|---|
| `protocol.py` | `PING`, `PONG`, `LEAVE`, `STATE_RESUME`; error codes `GAME_PAUSED`, `RECLAIM_PENDING`; `PONG`/`LEAVE` accepted by `validate_incoming` |
| `fsm.py` | `Event.PLAYER_RECONNECTED`; the two transitions above |
| `connection.py` | `last_seen` (updated on every successful `recv`), `last_ping` |
| `session.py` | `forfeit_now`, `reprompt`; `mark_player_gone` sends the paused notice; `resume_player`; `dropped_slot`, `has_live_player`; `WELCOME` and `STATE_RESUME` share `_send_setup` |
| `server.py` | `--grace`, `--heartbeat`, `--liveness`; `_check_liveness()` in the main loop; `_try_resume()`, `RECLAIM_PENDING` hold (`reclaiming`), `GAME_PAUSED`, `LEAVE`; grace deadline reuses the turn-deadline code; `SIGBREAK` handled on Windows |
| `client.py` | Reader thread answers `PING`; send lock (two threads now send); 20 s server-silence timeout; prints `[INFO]` notice and `GAME RESUMED`; sends `LEAVE` on `q` or Ctrl+C |

## 6. Test method

There's no `tc netem` on the Windows test host, and loopback TCP cannot lose packets. So the impairment suite puts a
user-space relay, `ImpairmentProxy`, between a test client and the server. Packet loss never reaches the
application: TCP turns it into delay. So the proxy reproduces what the application *can* observe:

| Proxy mode | Simulates | How |
|---|---|---|
| jitter + fragment | Loss/retransmission delay, re-segmentation | Every chunk forwarded in random 1–5 byte pieces with a random 0–3 ms gap between pieces, both directions |
| `blackhole()` | Temporary network drop / pulled cable (half-open) | Stops forwarding but keeps the bytes. Neither side gets a FIN or RST, as when a link dies |
| `restore()` | Link comes back | Forwards everything held, as TCP retransmission would |
| `cut_rst()` | Crash or reset | `SO_LINGER {1, 0}` + `close()` toward the server → RST → `ConnectionResetError` |
| `process.kill()` | Closing the terminal window | Real `client.py` terminated (TerminateProcess). The OS closes the socket |

The test clients answer `PING` from a background reader thread, like `client.py`. A client created with
`pong=False` simulates a frozen client that stays connected but never answers.

## 7. Results: impairment & reconnection suite

`src/tests/capture_output/impairment_results.txt`:

```text
captured 2026-12-06 17:32:40 Mountain Standard Time on win32, Python 3.15.2
server: server.py --port 0 --heartbeat 0.5 --liveness 2.0 --grace 4.0 --turn-timeout 30

--- 1. Heartbeat ---
PASS server PINGs every 0.5s (A saw 3 PINGs in 2.0s)
PASS clients that answer PING are never dropped while idle (4.5s idle)
PASS LEAVE (intentional quit) -> immediate FORFEIT, no grace

--- 2. Jitter + fragmentation impairment (proxy: 1-5 byte pieces, 0-3 ms between pieces, both clients) ---
PASS full game through impaired links completes (1.5s): WIN A2, no ERROR, no drop
PASS re-segmented frames decode identically on both sides (same final board)

--- 3. Short outage (blackhole 1.0s < liveness 2s): TCP hides it ---
PASS no move reaches the server during the outage
PASS after restore the held move is delivered and applied (X in col 3)
PASS no pause notice: outage was shorter than the liveness timeout

--- 4. Long outage (blackhole > liveness): half-open connection detected by heartbeat, then reconnect ---
PASS silent drop detected by heartbeat in 2.0s (liveness 2s) -> opponent gets paused notice
PASS re-run with same alias -> STATE_RESUME to both with the pre-drop board, scores, and turn
PASS returning player is prompted (YOUR_TURN)
PASS game continues on the new socket
PASS old (impaired) socket was closed by the server: EOF once the link returns

--- 5. Abrupt reset (RST -> ConnectionResetError) and reconnect ---
PASS RST detected immediately (0.00s) -> game paused, not deleted
PASS opponent's MOVE during the pause -> ERROR GAME_PAUSED
PASS reconnect -> STATE_RESUME, B (whose turn it was) re-prompted

--- 6. Reconnect before the old socket is declared dead (RECLAIM_PENDING) ---
PASS CONNECT for a seat that still looks alive -> ERROR RECLAIM_PENDING (held, not queued)
PASS held client attached automatically once the old socket is declared dropped (2.0s)

--- 7. Alias cannot hijack a live seat ---
PASS impostor held with RECLAIM_PENDING while the real A7 keeps playing
PASS impostor never receives STATE_RESUME while A7 answers PINGs

--- 8. No reconnect: grace period (4s) expires -> forfeit ---
PASS FORFEIT to B8 after 4.0s of grace, score kept (B8=1)
PASS remaining player gets CLOSE
PASS late reconnect after the forfeit is a new player (no STATE_RESUME)

--- 9. Both players drop during the grace window ---
PASS BOTH_DROPPED discards the paused session; server matches the next pair

--- 10. Dead client in the matchmaking queue is removed ---
PASS silent queued client dropped after the liveness timeout; next arrivals are matched with each other
PASS ghost connection closed by the server
PASS server exits cleanly (exit code 0) after all impairment scenarios

--- 11. Real client.py: closed terminal window mid-game, re-run with the same --name ---
PASS killing Bob's client mid-game -> Alice sees the pause notice
PASS re-running client.py --name Bob -> both clients print GAME RESUMED with the board
PASS game finishes normally after the resume (Alice wins, 4 in column 3)

30 passed, 0 failed
```

### Server log: silent network drop, heartbeat detection, reconnect (scenario 4)

The proxy blackholes A4 at 22.575. Exactly 2.0 s later (`--liveness 2`) the heartbeat declares it dropped,
the game pauses, A4 reconnects on a new port, and the next move is applied on the new socket:

```text
2026-12-06 17:32:22,575 fsm STATE_UPDATE -- STATE_SENT --> PLAYER_TURN at 2026-12-06 17:32:22.574998
2026-12-06 17:32:24,604 connect4.server no traffic from 127.0.0.1:64136 (A4) for 2.0s, declaring it dropped
2026-12-06 17:32:24,604 connect4.server A4 (127.0.0.1:64136) dropped
2026-12-06 17:32:24,604 fsm PLAYER_TURN -- PLAYER_DROPPED --> CLIENT_DISCONNECT at 2026-12-06 17:32:24.604723
2026-12-06 17:32:24,605 connect4.server accepted connection from 127.0.0.1:64138
2026-12-06 17:32:24,605 connect4.server A4 reconnected from 127.0.0.1:64138, resuming session
2026-12-06 17:32:24,605 fsm CLIENT_DISCONNECT -- PLAYER_RECONNECTED --> PLAYER_TURN at 2026-12-06 17:32:24.605659
2026-12-06 17:32:24,606 fsm PLAYER_TURN -- MOVE_RECEIVED --> EVALUATE_PLACEMENT at 2026-12-06 17:32:24.605996
2026-12-06 17:32:24,606 fsm EVALUATE_PLACEMENT -- MOVE_VALID --> STATE_UPDATE at 2026-12-06 17:32:24.606074
```

### Server log: RECLAIM_PENDING attached automatically (scenario 6)

A6's replacement connected at 24.713 while the old socket still looked alive. It was held, then attached in the
same millisecond the old socket hit the liveness timeout:

```text
2026-12-06 17:32:24,713 connect4.server accepted connection from 127.0.0.1:64148
2026-12-06 17:32:26,738 connect4.server no traffic from 127.0.0.1:64146 (A6) for 2.1s, declaring it dropped
2026-12-06 17:32:26,738 connect4.server A6 (127.0.0.1:64146) dropped
2026-12-06 17:32:26,738 fsm PLAYER_TURN -- PLAYER_DROPPED --> CLIENT_DISCONNECT at 2026-12-06 17:32:26.738348
2026-12-06 17:32:26,738 connect4.server A6 reconnected from 127.0.0.1:64148, resuming session
2026-12-06 17:32:26,738 fsm CLIENT_DISCONNECT -- PLAYER_RECONNECTED --> PLAYER_TURN at 2026-12-06 17:32:26.738580
```

### Server log: grace expiry (scenario 8)

```text
2026-12-06 17:32:29,345 connect4.server A8 (127.0.0.1:64152) dropped
2026-12-06 17:32:29,345 fsm PLAYER_TURN -- PLAYER_DROPPED --> CLIENT_DISCONNECT at 2026-12-06 17:32:29.345417
2026-12-06 17:32:33,387 connect4.server reconnect grace of 4s expired, forfeiting
2026-12-06 17:32:33,387 fsm CLIENT_DISCONNECT -- FORFEIT_DECIDED --> GAME_RESULT at 2026-12-06 17:32:33.387358
2026-12-06 17:32:33,387 fsm GAME_RESULT -- RESULT_SENT --> MATCHMAKING at 2026-12-06 17:32:33.387447
```

## 8. Real clients: closed terminal window and rejoin (scenario 11)

This run used real `client.py` processes against a server with production defaults. Alice (X) and Bob (O) play 3 turns.
Then, at Bob's prompt, Bob's process is killed (same as closing the window). Bob re-runs `client.py` with the same
`--name Bob`, and the game finishes from the same board. Typed input is shown after each `(q to quit):` prompt.

| Turn | Player | Input | Result |
|---|---|---|---|
| 1 | Alice (X) | `3` | X in column 3 |
| 2 | Bob (O) | `2` | O in column 2 |
| 3 | Alice (X) | `3` | X stacks in column 3 |
| 4 | Bob (O) | *(process killed)* | Server: `PLAYER_TURN → CLIENT_DISCONNECT`; Alice sees the pause notice |
| 4 | Bob (O), new process | `4` | `STATE_RESUME` to both, same board; O in column 4 |
| 5 | Alice (X) | `3` | X stacks in column 3 |
| 6 | Bob (O) | `2` | O stacks in column 2 |
| 7 | Alice (X) | `3` | Four in a row: **Alice wins**, score Alice 1 – Bob 0 |

### Bob, first session (killed at the Turn 4 prompt)

```text
... Waiting for Player 1 (Alice)...

========== Turn 4 ==========
    0   1   2   3   4   5   6
  +---+---+---+---+---+---+---+
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   | X |   |   |   |
  |   |   | O | X |   |   |   |
  +---+---+---+---+---+---+---+
>>> Your Turn
Your move, column 0-6 (q to quit):
```

### Alice (stays connected)

```text
========== Turn 4 ==========
    0   1   2   3   4   5   6
  +---+---+---+---+---+---+---+
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   | X |   |   |   |
  |   |   | O | X |   |   |   |
  +---+---+---+---+---+---+---+
... Waiting for Player 2 (Bob)...

[INFO] Bob disconnected. Game paused, waiting up to 60s for them to reconnect...

*********** GAME RESUMED (Bob reconnected) ***********
You are Player 1 (Alice, X)  vs  Player 2 (Bob, O)
Enter a column number 0-6 on your turn. Connect four in a row to win.
Score  |  Player 1 (Alice, X): 0  |  Player 2 (Bob, O): 0  |  Draws: 0

========== Turn 4 ==========
    0   1   2   3   4   5   6
  +---+---+---+---+---+---+---+
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   | X |   |   |   |
  |   |   | O | X |   |   |   |
  +---+---+---+---+---+---+---+
... Waiting for Player 2 (Bob)...
```

### Bob, second session (same `--name`)

```text
$ python client.py -i 127.0.0.1 -p 64162 --name Bob
Connected to 127.0.0.1 (127.0.0.1:64162) as Bob.
Waiting for an opponent...

*********** GAME RESUMED (Bob reconnected) ***********
You are Player 2 (Bob, O)  vs  Player 1 (Alice, X)
Enter a column number 0-6 on your turn. Connect four in a row to win.
Score  |  Player 1 (Alice, X): 0  |  Player 2 (Bob, O): 0  |  Draws: 0

========== Turn 4 ==========
    0   1   2   3   4   5   6
  +---+---+---+---+---+---+---+
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   | X |   |   |   |
  |   |   | O | X |   |   |   |
  +---+---+---+---+---+---+---+
>>> Your Turn
Your move, column 0-6 (q to quit): 4
...
************ GAME OVER *************
    0   1   2   3   4   5   6
  +---+---+---+---+---+---+---+
  |   |   |   |   |   |   |   |
  |   |   |   |   |   |   |   |
  |   |   |   | X |   |   |   |
  |   |   |   | X |   |   |   |
  |   |   | O | X |   |   |   |
  |   |   | O | X | O |   |   |
  +---+---+---+---+---+---+---+
Result: Player 1 (Alice, X) wins.
Score  |  Player 1 (Alice, X): 1  |  Player 2 (Bob, O): 0  |  Draws: 0
Play again? (y/n): n
Server closed the session: session finished
```

### Server console

```text
2026-12-06 17:32:38,612 fsm STATE_UPDATE -- STATE_SENT --> PLAYER_TURN at 2026-12-06 17:32:38.612033
2026-12-06 17:32:38,632 connect4.server Bob (127.0.0.1:64164) dropped
2026-12-06 17:32:38,632 fsm PLAYER_TURN -- PLAYER_DROPPED --> CLIENT_DISCONNECT at 2026-12-06 17:32:38.632784
2026-12-06 17:32:39,727 connect4.server accepted connection from 127.0.0.1:64165
2026-12-06 17:32:39,728 connect4.server Bob reconnected from 127.0.0.1:64165, resuming session
2026-12-06 17:32:39,728 fsm CLIENT_DISCONNECT -- PLAYER_RECONNECTED --> PLAYER_TURN at 2026-12-06 17:32:39.728267
2026-12-06 17:32:39,738 fsm PLAYER_TURN -- MOVE_RECEIVED --> EVALUATE_PLACEMENT at 2026-12-06 17:32:39.738732
2026-12-06 17:32:39,738 fsm EVALUATE_PLACEMENT -- MOVE_VALID --> STATE_UPDATE at 2026-12-06 17:32:39.738814
```

Full transcripts: `src/tests/capture_output/reconnect_alice.txt`, `reconnect_bob_session1.txt`,
`reconnect_bob_session2.txt`, `reconnect_server.txt`.

## 9. Other suites (regression)

| Suite | Checks | New or changed for this work |
|---|---|---|
| `test_unit_framing_protocol.py` | framing + every validation code | `PONG`/`LEAVE` accepted; `PING`/`STATE_RESUME` rejected from clients (`UNKNOWN_TYPE`) |
| `test_fsm_simulation.py` | 40 assertions | Mid-game drop now pauses, `GAME_PAUSED`, `STATE_RESUME` keeps board/scores/turn, grace expiry, `--grace 0`, `LEAVE`, turn timeout without grace, both dropped, `RECLAIM_PENDING`, no double prompt on resume |
| `test_integration_sockets.py` | 24 | Section 2's two forfeit checks became six: disconnect → pause → `GAME_PAUSED` → reconnect → `STATE_RESUME` → grace-expiry forfeit. The other 18 original checks pass unchanged |
| `test_impairment_reconnect.py` | 30 | New (section 7) |

`python src/tests/run_all.py` → `PASS` for all four.

## 10. Behaviour after the change

| Event | Detected by | Time to detect (defaults) | Outcome |
|---|---|---|---|
| Terminal closed, crash, kill | FIN or RST on `recv` | Immediate | Paused; resume if the player returns within 60 s, else forfeit |
| Network drop shorter than 15 s | Not detected (TCP retransmits) | — | No visible effect; buffered moves arrive when the link returns |
| Network drop longer than 15 s | Heartbeat silence | 15 s | Paused, then as above (≤ 75 s from link loss to forfeit) |
| Packet loss / jitter | Not visible to the application | — | Delay only. Frames re-segment and decode correctly |
| Player rejoins before the old socket is declared dead | `RECLAIM_PENDING` hold | ≤ 15 s | Attached automatically once the old socket times out |
| `q` / Ctrl+C | `LEAVE` | Immediate | Forfeit, no grace (as before) |
| Idle on own turn while still connected | Turn timer | 60 s | Forfeit, no grace (as before) |
| Dead client waiting in the matchmaking queue | Heartbeat silence | 15 s | Removed from the queue; it no longer gets matched |

## 11. Findings and limitations

1. **The liveness timeout must be larger than the worst-case link delay.** An earlier run of scenario 2 used
   0–30 ms per 1–5 byte piece. Each ~600-byte `STATE` then took several seconds to cross the proxy, the `PING`
   queued behind it, and the `PONG` came back after the 2 s test liveness. The server declared a live
   client dropped. With the production defaults (15 s liveness, 5 s heartbeat), a link would need over 10 s
   of one-way delay for this to happen. Lowering `--liveness` gives faster detection but more false drops on a
   bad link. A false drop recovers through the normal reconnect path.
2. **The alias is an identifier, not authentication.** Anyone who knows a player's `--name` can take their
   seat *after* it has dropped, during the grace window. A seat whose connection still answers PINGs cannot
   be taken (scenario 7). A stronger option, not implemented: a `resume_token` in `WELCOME` that
   the client stores and sends back with `CONNECT`.
3. **The notice waits behind a blocking prompt.** If the remaining player is typing a move, `input()` blocks the
   main thread. They see the `[INFO]` notice after pressing Enter; their move is refused with `GAME_PAUSED` and they
   are prompted again on resume. A remaining player whose prompt is still open is not prompted twice.
4. **No automatic reconnect in the client.** The player re-runs `client.py`. The rejoining client prints
   `Waiting for an opponent...` before `GAME RESUMED`, because it doesn't know in advance that it is rejoining.
5. **A finished game is not resumable.** A drop at the "Play again?" prompt (`GAME_RESULT`) still ends the session,
   as before.
6. **Lab impairment still to do.** These runs are on loopback with a user-space proxy. `tc netem loss/delay` or
   an interface shutdown on the CML topology should show the same behaviour, because TCP hides the loss and
   the heartbeat reports only silence.
7. **Test-harness fix (Windows).** `test_integration_sockets.py` read only the first line of the server's
   stderr. On Windows the pipe filled up and the server blocked on logging, which hung the suite. Both socket
   suites now drain stderr on a thread and stop the server with `CTRL_BREAK_EVENT` on Windows (handled as `SIGBREAK`).

## 12. Reproduce

```bash
python src/tests/run_all.py                         # all four suites
python src/tests/test_impairment_reconnect.py       # this report's data -> src/tests/capture_output/

# manual, production timers
python src/server.py -p 5000
python src/client.py -p 5000 --name Alice
python src/client.py -p 5000 --name Bob             # close this window mid-game, then run it again within 60 s
```
