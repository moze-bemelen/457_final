# Connect-4 Networked Game (CS 457)

A two-player Connect-4 game played from the command line over TCP. A central server holds the game,
enforces the rules and keeps score; each player runs a client that connects to it by DNS name
(`server.bemelen.edu` in the lab). The project is built and demonstrated on a Cisco Modeling Labs (CML)
topology of one router and three subnets.

What it does:

- **Custom application protocol:** each message is a 4-byte big-endian length prefix followed by compact JSON.
- **Single-threaded server:** one `selectors` event loop serves every socket, and a finite state machine (FSM)
  decides which events are legal in each game state.
- **Server-side rules:** move validation (out of turn, column out of range, column full), win and draw detection,
  running scores, rematches, and a per-turn time limit.
- **Recovery from abrupt disconnects:** a heartbeat (PING/PONG) detects dead links. A dropped player's seat is
  held for a grace period, and the player rejoins with the same `--name`; both clients then get the board,
  scores and turn back through `STATE_RESUME`.
- **Standard library only:** no third-party packages.

## Requirements

| Requirement | Notes |
|---|---|
| Python 3.10 or newer | Uses `X \| None` type syntax. Check with `python3 --version`. |
| No pip packages | Standard library only (`socket`, `selectors`, `threading`, `queue`, `struct`, `json`, `argparse`, ...). |
| Any OS | Linux and macOS (including the Alpine CML nodes) and Windows. `src/tests/capture_console.py` alone needs Linux or macOS (`pty`). |
| Network path to the server | In CML, a default route on every node and DNS on the router (see [Running in CML](#running-in-cml)). |

## Quick start (one machine)

```bash
git clone https://github.com/moze-bemelen/457_final.git
cd 457_final/src

# terminal 1: server
python3 server.py -p 5000

# terminals 2 and 3: two players
python3 client.py -p 5000 --name Alice
python3 client.py -p 5000 --name Bob
```

The game starts as soon as two players are connected. On Windows use `python` in place of `python3`.

### Playing

| Prompt | Input |
|---|---|
| `Your move, column 0-6 (q to quit):` | A column number `0`–`6`, or `q` to leave (counts as a forfeit) |
| `Play again? (y/n):` | `y` for a rematch (same session, scores carry over, the other player moves first), `n` to end |

The board is 6 rows by 7 columns. Player 1 is `X`, player 2 is `O`, and empty cells are `.`.
Only the player whose turn it is gets a prompt; the other sees a waiting message.

Ctrl+C on a client also sends `LEAVE` and forfeits. To test reconnection, kill the client instead
(`kill -9`, closing the window, or cutting the network) and rerun it with the same `--name` within the
grace period.

## Command-line flags

### `server.py`

| Flag | Default | Meaning |
|---|---|---|
| `-p`, `--port` | required | TCP port to listen on |
| `--host` | `127.0.0.1` | Address to bind. Use `0.0.0.0` to accept clients from other machines (required in CML). |
| `--turn-timeout` | `60` | Seconds a player has per move and to answer "Play again?"; running out forfeits |
| `--grace` | `60` | Seconds a dropped player's seat is held for a reconnect. `0` forfeits immediately. |
| `--heartbeat` | `5` | Seconds between `PING` liveness probes to each connection |
| `--liveness` | `15` | Seconds of silence before a connection is declared dropped |
| `--log-level` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, ...) |

Stop the server with Ctrl+C (Ctrl+Break also works on Windows); it sends `CLOSE` to every client before exiting.

### `client.py`

| Flag | Default | Meaning |
|---|---|---|
| `-p`, `--port` | required | Server port |
| `-i`, `--host` | `127.0.0.1` | Server IP address or DNS name (for example `server.bemelen.edu`), resolved with `socket.gethostbyname()` |
| `--name` | required | Player alias, at most 32 characters. It identifies the player and is how a dropped player reclaims their seat. |

The client treats 20 seconds with no data from the server as a lost connection (the server pings every 5 s).

## Running in CML

The lab topology (`docs/spring_4_topology.yaml`):

| Node | Interface → router | Address | Role |
|---|---|---|---|
| MB-R1 (Cisco IOSv) | Gi0/1, Gi0/2, Gi0/3; Gi0/0 to the external connector | 192.168.10.1, 192.168.11.1, 192.168.20.1 | Default gateway for each subnet, DHCP pools for Subnets A and B, DNS server (`server.bemelen.edu` → 192.168.20.100) |
| MB-Client1 (Alpine) | eth0 → Gi0/1 | 192.168.10.2 (DHCP) | Player 1 |
| MB-Client2 (Alpine) | eth0 → Gi0/2 | 192.168.11.2 (DHCP) | Player 2 |
| MB-Server (Alpine) | eth0 → Gi0/3 | 192.168.20.100/24 (static) | Game server |

1. **Give the server a default route.** Without one it cannot reply to either client. Add both lines to the
   server node's configuration so they persist:
   ```sh
   ip route add default via 192.168.20.1 dev eth0
   echo "nameserver 192.168.20.1" > /etc/resolv.conf
   ```
2. **Install Python and get the code on each node:**
   ```sh
   apk add python3 git
   git clone https://github.com/moze-bemelen/457_final.git && cd 457_final/src
   ```
3. **Start the server on all interfaces:**
   ```sh
   python3 server.py --host 0.0.0.0 -p 5000
   ```
4. **Start one client on each client node, using the DNS name:**
   ```sh
   python3 client.py -i server.bemelen.edu -p 5000 --name Alice    # MB-Client1
   python3 client.py -i server.bemelen.edu -p 5000 --name Bob      # MB-Client2
   ```

| Symptom | Likely cause |
|---|---|
| `Unable to resolve DNS hostname` | Client isn't using R1 for DNS (`cat /etc/resolv.conf`), or R1 lacks `ip dns server` / `ip host` |
| `Connection refused` | Server bound to `127.0.0.1` (add `--host 0.0.0.0`) or port mismatch |
| Connect hangs, then times out | Server has no default route (step 1) |
| `SyntaxError` at startup | Python older than 3.10 |

## Protocol summary

Every message on the wire is a 4-byte unsigned big-endian length, then that many bytes of UTF-8 JSON
(at most 64 KiB). Every JSON object has a `msg_type`.

| Direction | Message types |
|---|---|
| Client → server | `CONNECT`, `MOVE` (`col` 0–6), `REMATCH` (`accept`), `PONG`, `LEAVE` |
| Server → client | `WELCOME`, `YOUR_TURN`, `STATE`, `ERROR`, `RESULT`, `CLOSE`, `PING`, `STATE_RESUME` |

`ERROR` codes: `OUT_OF_TURN`, `COLUMN_RANGE`, `COLUMN_FULL`, `BAD_PAYLOAD`, `UNKNOWN_TYPE`,
`UNEXPECTED_MESSAGE`, `TURN_TIMEOUT`, `GAME_PAUSED`, `RECLAIM_PENDING`.

Full specifications: [docs/protocol_blueprint.md](docs/protocol_blueprint.md) (protocol and FSM),
[docs/fsm_specification.md](docs/fsm_specification.md) (state diagram),
[docs/impairment_reconnection_report.md](docs/impairment_reconnection_report.md) (heartbeat, disconnect and reconnect).

## Testing

```bash
python3 src/tests/run_all.py
```

Runs the four suites and exits non-zero on any failure:

- **Unit:** framing and message validation.
- **FSM simulation:** the state machine and session logic with fake connections and no sockets.
- **Integration:** a real server driven by raw TCP clients.
- **Impairment and reconnect:** clients connect through a proxy that adds jitter, fragments data,
  black-holes the link or resets it.

See [src/tests/README.md](src/tests/README.md) for details.

## Repository layout

```
457_final/
├── README.md                    this file
├── SOW.md                       statement of work and original protocol plan
├── docs/
│   ├── protocol_blueprint.md    application protocol, framing and FSM design
│   ├── fsm_specification.md     server state diagram (Mermaid)
│   ├── sequence_diagram.md      client/server message sequence (Mermaid)
│   ├── concurrency_design.md    why the server uses a single-threaded selectors loop
│   ├── impairment_reconnection_report.md   heartbeat, grace period, reconnect; test results
│   ├── console_capture.md       verbatim two-client game session
│   ├── spring_4_topology.yaml   CML lab export (router, two clients, server)
│   ├── sprint_4_network_report.pdf          Sprint 4 network report
│   ├── sprint_4_dns_lookup.pcap Wireshark capture of the DNS lookup
│   ├── agent_workflow.md        log of AI-agent sessions in this repo
│   └── ai_prompts.md            AI prompts used during development
└── src/
    ├── server.py                entry point: selectors event loop, matchmaking, timers, heartbeat, reconnect
    ├── client.py                entry point: CLI client (input thread + socket reader thread)
    ├── fsm.py                   game states, events and the transition table
    ├── session.py               GameSession: board, turn, scores, rematch, drop/resume actions
    ├── connection.py            per-socket wrapper: receive buffer, outbound buffer, liveness timestamps
    ├── framing.py               length-prefix encoder and FrameDecoder
    ├── protocol.py              message types, error codes, incoming-message validation
    ├── board.py                 6×7 board, disc drop, win and full-board checks
    └── tests/
        ├── run_all.py           runs all four suites
        ├── test_unit_framing_protocol.py
        ├── test_fsm_simulation.py
        ├── test_integration_sockets.py
        ├── test_impairment_reconnect.py
        ├── capture_console.py   records a scripted two-client game (Linux/macOS)
        ├── build_capture_doc.py builds docs/console_capture.md from the capture
        ├── capture_output/      captured console and server logs
        └── README.md            test documentation
```

## Architecture in brief

- **Server:** one thread. `selectors.DefaultSelector` watches the listening socket and every client socket.
  Each ready socket is read; complete frames are decoded, validated and turned into FSM events. Turn, grace and
  heartbeat deadlines are checked on every pass of the loop (0.5 s select timeout). Because only one thread
  touches game state, the server needs no locks. Details: [docs/concurrency_design.md](docs/concurrency_design.md).
- **Client:** two threads. The main thread blocks on `input()`. A daemon reader thread receives frames,
  answers `PING` with `PONG`, and passes the other messages to the main thread through a `queue.Queue`.
  A lock around `sendall` stops the two threads' frames from interleaving.
- **FSM states:** `INIT` → `MATCHMAKING` → `GAME_BEGIN` → `PLAYER_TURN` ⇄ `EVALUATE_PLACEMENT` /
  `STATE_UPDATE` / `ERROR` → `GAME_RESULT`. `CLIENT_DISCONNECT` holds a paused game until the player
  reconnects or the grace period runs out.
