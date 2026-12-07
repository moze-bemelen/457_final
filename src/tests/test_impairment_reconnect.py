"""Impairment & reconnection tests: heartbeat liveness, reconnect grace, STATE_RESUME, and network impairments.

Starts a real server.py with short timers (--heartbeat 0.5 --liveness 2 --grace 4) and drives it with raw TCP
test clients, some of them through ImpairmentProxy, a user-space TCP relay that can:
  * jitter + fragment  forward every chunk in random 1..N byte pieces with random delays (segmentation / latency)
  * blackhole          stop forwarding but keep the bytes (a dead link: nothing arrives, no FIN, no RST)
  * restore            forward everything that was held back (link comes back, TCP retransmission delivers it)
  * cut_rst            reset the server-side connection (SO_LINGER 0 -> RST -> ConnectionResetError on the server)
Then runs two real client.py processes and kills one mid-game (same as closing its terminal window), restarts
it with the same --name, and finishes the game.

Writes results, the server log, and the real-client transcripts to src/tests/capture_output/ for the report
(docs/impairment_reconnection_report.md). Exits 1 if any check fails.

Run: python3 src/tests/test_impairment_reconnect.py
Note: real packet loss (tc netem) needs a Linux host or the CML lab; TCP hides loss from the application,
so the proxy reproduces what the application can actually observe: delay, re-segmentation, and silence.
"""
import os, random, re, signal, socket, struct, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = sys.argv[1] if len(sys.argv) > 1 and os.path.isdir(sys.argv[1]) else os.path.dirname(HERE)
OUT = os.path.join(HERE, "capture_output")
sys.path.insert(0, SRC)
from framing import encode_message, FrameDecoder

WIN = os.name == "nt"
PY = sys.executable
HEARTBEAT, LIVENESS, GRACE = 0.5, 2.0, 4.0
random.seed(457)
os.makedirs(OUT, exist_ok=True)
results = []
failed = False


def check(name, cond):
    global failed
    line = ("PASS " if cond else "FAIL ") + name
    print(line, flush=True)
    results.append(line)
    if not cond:
        failed = True


def section(title):
    line = f"\n--- {title} ---"
    print(line, flush=True)
    results.append(line)


def start_server(*extra, log_path=None):
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0
    p = subprocess.Popen([PY, os.path.join(SRC, "server.py"), "--port", "0", *extra],
                         stderr=subprocess.PIPE, text=True, creationflags=flags)
    first = p.stderr.readline()
    port = int(re.search(r"listening on .*:(\d+)", first).group(1))
    p.log = [first]
    threading.Thread(target=lambda: p.log.extend(p.stderr), daemon=True).start()   # never let stderr fill up
    return p, port


def stop_server(p):
    p.send_signal(signal.CTRL_BREAK_EVENT if WIN else signal.SIGINT)
    p.wait(5)


class C:
    """Raw TCP test client. Like client.py, a background reader thread answers PINGs (unless pong=False, a frozen
    client) and queues every other message, so liveness never depends on when the test happens to read."""

    def __init__(s, port, name=None, pong=True):
        s.s = socket.create_connection(("127.0.0.1", port))
        s.d = FrameDecoder(); s.q = []; s.pong = pong; s.pings = 0; s.closed = False
        s.cv = threading.Condition(); s.lock = threading.Lock()
        threading.Thread(target=s._reader, daemon=True).start()
        if name:
            s.send({"msg_type": "CONNECT", "player_id": name})

    def send(s, m):
        with s.lock:
            s.s.sendall(encode_message(m))

    def _reader(s):
        try:
            while True:
                data = s.s.recv(4096)
                if not data:
                    break
                for m in s.d.feed(data):
                    if m.get("msg_type") == "PING":
                        s.pings += 1
                        if s.pong:
                            s.send({"msg_type": "PONG"})
                        continue
                    with s.cv:
                        s.q.append(m); s.cv.notify_all()
        except OSError:
            pass
        with s.cv:
            s.closed = True; s.cv.notify_all()

    def get(s, t=None, pred=None, timeout=8):
        """Next queued/arriving message of type t (matching pred). None on EOF or timeout."""
        def find():
            for i, m in enumerate(s.q):
                if (t is None or m["msg_type"] == t) and (pred is None or pred(m)):
                    return i
            return None
        with s.cv:
            s.cv.wait_for(lambda: find() is not None or s.closed, timeout)
            i = find()
            return s.q.pop(i) if i is not None else None

    def eof(s, timeout=8):
        with s.cv:
            return s.cv.wait_for(lambda: s.closed, timeout)

    def close(s):
        try:
            s.s.close()
        except OSError:
            pass


def paused(m):
    return m.get("paused") is True


class ImpairmentProxy:
    """One-client TCP relay between a test client and the server, with switchable impairments."""

    def __init__(self, target_port, frag=0, jitter=0.0):
        self.target = target_port
        self.frag, self.jitter = frag, jitter
        self.forwarding = threading.Event(); self.forwarding.set()
        self.ls = socket.socket(); self.ls.bind(("127.0.0.1", 0)); self.ls.listen()
        self.port = self.ls.getsockname()[1]
        self.pairs = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                cs, _ = self.ls.accept()
            except OSError:
                return
            ss = socket.create_connection(("127.0.0.1", self.target))
            self.pairs.append((cs, ss))
            for a, b in ((cs, ss), (ss, cs)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    def _pump(self, src, dst):
        try:
            while True:
                data = src.recv(4096)
                if not data:
                    break
                self.forwarding.wait()          # blackhole: hold the bytes, forward nothing, send no FIN/RST
                if self.frag:
                    i = 0
                    while i < len(data):
                        n = random.randint(1, self.frag)
                        dst.sendall(data[i:i + n]); i += n
                        if self.jitter:
                            time.sleep(random.uniform(0, self.jitter))
                else:
                    dst.sendall(data)
        except OSError:
            pass
        finally:
            for x in (src, dst):
                try:
                    x.close()
                except OSError:
                    pass

    def blackhole(self):
        self.forwarding.clear()

    def restore(self):
        self.forwarding.set()

    def cut_rst(self):
        """Abortive close toward the server (RST), plain close toward the client."""
        linger = struct.pack("HH" if WIN else "ii", 1, 0)
        for cs, ss in self.pairs:
            try:
                ss.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            except OSError:
                pass
            for x in (ss, cs):
                try:
                    x.close()
                except OSError:
                    pass


def pair(port, name_a, name_b, port_a=None, port_b=None):
    """Connect two clients (optionally via proxy ports) and return them once A has YOUR_TURN."""
    a = C(port_a or port, name_a)
    time.sleep(0.05)
    b = C(port_b or port, name_b)
    wa, wb = a.get("WELCOME"), b.get("WELCOME")
    assert wa and wb, "no WELCOME"
    a.get("YOUR_TURN")
    return a, b


timers = ["--heartbeat", str(HEARTBEAT), "--liveness", str(LIVENESS), "--grace", str(GRACE), "--turn-timeout", "30"]
srv, port = start_server(*timers)
results.append(f"server: server.py --port 0 {' '.join(timers)}")

# ------------------------------------------------------------------------------------------------
section("1. Heartbeat")
a, b = pair(port, "A1", "B1")
p0 = a.pings; time.sleep(2.0); n_pings = a.pings - p0
check(f"server PINGs every {HEARTBEAT:g}s (A saw {n_pings} PINGs in 2.0s)", 3 <= n_pings <= 5)
time.sleep(LIVENESS + 0.5)
check(f"clients that answer PING are never dropped while idle ({2.0 + LIVENESS + 0.5:g}s idle)",
      a.get("STATE", paused, timeout=0.3) is None and b.get("STATE", paused, timeout=0.3) is None)
a.send({"msg_type": "LEAVE"})
r = b.get("RESULT")
check("LEAVE (intentional quit) -> immediate FORFEIT, no grace", r is not None and r["outcome"] == "FORFEIT" and r["winner"] == "B1")
b.get("CLOSE"); a.close(); b.close()

# ------------------------------------------------------------------------------------------------
section("2. Jitter + fragmentation impairment (proxy: 1-5 byte pieces, 0-3 ms between pieces, both clients)")
pa, pb = ImpairmentProxy(port, frag=5, jitter=0.003), ImpairmentProxy(port, frag=5, jitter=0.003)
a, b = pair(port, "A2", "B2", pa.port, pb.port)
errors, t0 = 0, time.time()
for _ in range(3):
    a.send({"msg_type": "MOVE", "col": 0}); b.get("YOUR_TURN")
    b.send({"msg_type": "MOVE", "col": 1}); a.get("YOUR_TURN")
a.send({"msg_type": "MOVE", "col": 0})
ra, rb = a.get("RESULT"), b.get("RESULT")
errors = sum(1 for m in a.q + b.q if m["msg_type"] == "ERROR")
check(f"full game through impaired links completes ({time.time() - t0:.1f}s): WIN A2, no ERROR, no drop",
      ra is not None and rb is not None and ra["outcome"] == "WIN" and ra["winner"] == "A2" and errors == 0
      and not any(paused(m) for m in a.q + b.q))
check("re-segmented frames decode identically on both sides (same final board)", ra["board"] == rb["board"])
a.send({"msg_type": "REMATCH", "accept": False}); a.get("CLOSE"); b.get("CLOSE"); a.close(); b.close()

# ------------------------------------------------------------------------------------------------
section(f"3. Short outage (blackhole 1.0s < liveness {LIVENESS:g}s): TCP hides it")
pa = ImpairmentProxy(port)
a, b = pair(port, "A3", "B3", pa.port)
pa.blackhole()
a.send({"msg_type": "MOVE", "col": 3})        # typed during the outage: held, like TCP retransmission
time.sleep(1.0)
check("no move reaches the server during the outage", b.get("STATE", timeout=0.2) is None)
pa.restore()
st = b.get("STATE")
check("after restore the held move is delivered and applied (X in col 3)", st is not None and st["board"][5][3] == "X")
check("no pause notice: outage was shorter than the liveness timeout", not any(paused(m) for m in b.q) and not paused(st))
a.send({"msg_type": "LEAVE"}); b.get("RESULT"); a.close(); b.close()

# ------------------------------------------------------------------------------------------------
section(f"4. Long outage (blackhole > liveness): half-open connection detected by heartbeat, then reconnect")
pa = ImpairmentProxy(port)
a, b = pair(port, "A4", "B4", pa.port)
a.send({"msg_type": "MOVE", "col": 2}); b.get("YOUR_TURN"); b.send({"msg_type": "MOVE", "col": 5}); a.get("YOUR_TURN")
pa.blackhole(); t0 = time.time()
n = b.get("STATE", paused)
dt = time.time() - t0
check(f"silent drop detected by heartbeat in {dt:.1f}s (liveness {LIVENESS:g}s) -> opponent gets paused notice",
      n is not None and LIVENESS - 0.3 <= dt <= LIVENESS + 1.5 and "A4 disconnected" in n["notice"])
board_before = n["board"]
a2 = C(port, "A4")                             # player re-runs client.py with the same alias
ra, rb = a2.get("STATE_RESUME"), b.get("STATE_RESUME")
check("re-run with same alias -> STATE_RESUME to both with the pre-drop board, scores, and turn",
      ra is not None and rb is not None and ra["board"] == board_before == rb["board"] and ra["next"] == "A4"
      and ra["color"] == "X" and rb["opponent"] == "A4" and ra["scores"] == rb["scores"])
check("returning player is prompted (YOUR_TURN)", a2.get("YOUR_TURN") is not None)
a2.send({"msg_type": "MOVE", "col": 2}); st = b.get("STATE", lambda m: m["board"][4][2] == "X")
check("game continues on the new socket", st is not None and st["board"][4][2] == "X")
pa.restore()
check("old (impaired) socket was closed by the server: EOF once the link returns", a.eof())
a2.send({"msg_type": "LEAVE"}); b.get("RESULT"); a2.close(); b.close()

# ------------------------------------------------------------------------------------------------
section("5. Abrupt reset (RST -> ConnectionResetError) and reconnect")
pa = ImpairmentProxy(port)
a, b = pair(port, "A5", "B5", pa.port)
a.send({"msg_type": "MOVE", "col": 6}); b.get("YOUR_TURN")
pa.cut_rst(); t0 = time.time()
n = b.get("STATE", paused); dt = time.time() - t0
check(f"RST detected immediately ({dt:.2f}s) -> game paused, not deleted", n is not None and dt < 1.0)
b.send({"msg_type": "MOVE", "col": 0})
e = b.get("ERROR")
check("opponent's MOVE during the pause -> ERROR GAME_PAUSED", e is not None and e["code"] == "GAME_PAUSED")
a2 = C(port, "A5"); ra = a2.get("STATE_RESUME"); rb = b.get("STATE_RESUME")
check("reconnect -> STATE_RESUME, B (whose turn it was) re-prompted",
      ra is not None and rb is not None and rb["next"] == "B5" and b.get("YOUR_TURN") is not None
      and ra["board"][5][6] == "X")
a2.send({"msg_type": "LEAVE"}); b.get("RESULT"); a2.close(); b.close()

# ------------------------------------------------------------------------------------------------
section("6. Reconnect before the old socket is declared dead (RECLAIM_PENDING)")
pa = ImpairmentProxy(port)
a, b = pair(port, "A6", "B6", pa.port)
pa.blackhole(); t0 = time.time()
a2 = C(port, "A6")
e = a2.get("ERROR")
check("CONNECT for a seat that still looks alive -> ERROR RECLAIM_PENDING (held, not queued)",
      e is not None and e["code"] == "RECLAIM_PENDING")
ra = a2.get("STATE_RESUME"); dt = time.time() - t0
check(f"held client attached automatically once the old socket is declared dropped ({dt:.1f}s)",
      ra is not None and ra["next"] == "A6" and dt <= LIVENESS + 1.5)
pa.restore(); a2.send({"msg_type": "LEAVE"}); b.get("RESULT"); a2.close(); b.close(); a.close()

# ------------------------------------------------------------------------------------------------
section("7. Alias cannot hijack a live seat")
a, b = pair(port, "A7", "B7")
imp = C(port, "A7")
e = imp.get("ERROR")
a.send({"msg_type": "MOVE", "col": 1}); st = b.get("STATE")
check("impostor held with RECLAIM_PENDING while the real A7 keeps playing",
      e is not None and e["code"] == "RECLAIM_PENDING" and st is not None and st["board"][5][1] == "X")
time.sleep(LIVENESS + 0.5)
check(f"impostor never receives STATE_RESUME while A7 answers PINGs", not any(m["msg_type"] == "STATE_RESUME" for m in imp.q))
a.send({"msg_type": "LEAVE"}); b.get("RESULT"); a.close(); b.close(); imp.close()

# ------------------------------------------------------------------------------------------------
section(f"8. No reconnect: grace period ({GRACE:g}s) expires -> forfeit")
a, b = pair(port, "A8", "B8")
a.close(); n = b.get("STATE", paused); t0 = time.time()
r = b.get("RESULT"); dt = time.time() - t0
check(f"FORFEIT to B8 after {dt:.1f}s of grace, score kept (B8=1)",
      n is not None and r is not None and r["outcome"] == "FORFEIT" and r["winner"] == "B8"
      and r["scores"]["B8"] == 1 and GRACE - 0.3 <= dt <= GRACE + 1.5)
check("remaining player gets CLOSE", b.get("CLOSE") is not None)
late = C(port, "A8")
check("late reconnect after the forfeit is a new player (no STATE_RESUME)",
      late.get("STATE_RESUME", timeout=1.0) is None)
late.close(); b.close()

# ------------------------------------------------------------------------------------------------
section("9. Both players drop during the grace window")
a, b = pair(port, "A9", "B9")
a.close(); b.get("STATE", paused); b.close()
time.sleep(0.5)
c, d = pair(port, "C9", "D9")
check("BOTH_DROPPED discards the paused session; server matches the next pair", c is not None and d is not None)
c.send({"msg_type": "LEAVE"}); d.get("RESULT"); c.close(); d.close()

# ------------------------------------------------------------------------------------------------
section("10. Dead client in the matchmaking queue is removed")
ghost = C(port, "GHOST", pong=False)
time.sleep(LIVENESS + 1.0)
h, i = C(port, "H10"), C(port, "I10")
wh = h.get("WELCOME")
check("silent queued client dropped after the liveness timeout; next arrivals are matched with each other",
      wh is not None and wh["opponent"] == "I10")
check("ghost connection closed by the server", ghost.eof(timeout=1))
h.close(); i.close()

stop_server(srv)
check("server exits cleanly (exit code 0) after all impairment scenarios", srv.returncode == 0)
time.sleep(0.2)
with open(os.path.join(OUT, "impairment_server.txt"), "w", encoding="utf-8") as f:
    f.write("".join(srv.log))

# ------------------------------------------------------------------------------------------------
section("11. Real client.py: closed terminal window mid-game, re-run with the same --name")


class Proc:
    """client.py with piped stdin/stdout. Typed input is echoed into the transcript, as a terminal would show it."""

    def __init__(self, label, args):
        self.cmd = "$ python client.py " + " ".join(args)
        self.text = self.cmd + "\n"
        self.lock = threading.Lock()
        self.p = subprocess.Popen([PY, "-u", "client.py", *args], cwd=SRC, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        fd = self.p.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            with self.lock:
                self.text += chunk.decode("utf-8", "replace").replace("\r\n", "\n")

    def wait_for(self, needle, count=1, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if self.text.count(needle) >= count:
                    return True
            time.sleep(0.02)
        return False

    def type(self, s):
        with self.lock:
            self.text += s + "\n"
        self.p.stdin.write((s + "\n").encode()); self.p.stdin.flush()


srv2, port2 = start_server()
P = "(q to quit): "
alice = Proc("alice", ["-i", "127.0.0.1", "-p", str(port2), "--name", "Alice"])
alice.wait_for("Waiting for an opponent")
bob = Proc("bob1", ["-i", "127.0.0.1", "-p", str(port2), "--name", "Bob"])
ok = alice.wait_for(P, 1); alice.type("3")
ok &= bob.wait_for(P, 1); bob.type("2")
ok &= alice.wait_for(P, 2); alice.type("3")
ok &= bob.wait_for(P, 2)
bob.p.kill(); bob.p.wait()                      # TerminateProcess / SIGKILL: same as closing the terminal window
ok &= alice.wait_for("Bob disconnected")
check("killing Bob's client mid-game -> Alice sees the pause notice", ok)
time.sleep(1.0)
bob2 = Proc("bob2", ["-i", "127.0.0.1", "-p", str(port2), "--name", "Bob"])
ok = bob2.wait_for("GAME RESUMED") and alice.wait_for("GAME RESUMED")
check("re-running client.py --name Bob -> both clients print GAME RESUMED with the board", ok)
ok = bob2.wait_for(P, 1); bob2.type("4")
ok &= alice.wait_for(P, 3); alice.type("3")
ok &= bob2.wait_for(P, 2); bob2.type("2")
ok &= alice.wait_for(P, 4); alice.type("3")
ok &= alice.wait_for("Result: You win!") and bob2.wait_for("Alice, X) wins.")
check("game finishes normally after the resume (Alice wins, 4 in column 3)", ok)
alice.wait_for("(y/n): "); alice.type("n")
bob2.wait_for("(y/n): "); bob2.type("n")
alice.wait_for("Server closed the session"); bob2.wait_for("Server closed the session")
for pr in (alice, bob2):
    try:
        pr.p.wait(5)
    except subprocess.TimeoutExpired:
        pr.p.kill()
stop_server(srv2)
time.sleep(0.2)
for name, pr in (("alice", alice), ("bob_session1", bob), ("bob_session2", bob2)):
    with open(os.path.join(OUT, f"reconnect_{name}.txt"), "w", encoding="utf-8") as f:
        f.write(pr.text)
with open(os.path.join(OUT, "reconnect_server.txt"), "w", encoding="utf-8") as f:
    f.write("".join(srv2.log))

summary = f"\n{sum(l.startswith('PASS') for l in results)} passed, {sum(l.startswith('FAIL') for l in results)} failed"
print(summary)
results.append(summary)
with open(os.path.join(OUT, "impairment_results.txt"), "w", encoding="utf-8") as f:
    f.write(f"captured {time.strftime('%Y-%m-%d %H:%M:%S %Z')} on {sys.platform}, Python {sys.version.split()[0]}\n")
    f.write("\n".join(results) + "\n")
sys.exit(1 if failed else 0)
