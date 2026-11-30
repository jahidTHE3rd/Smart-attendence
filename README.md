# Smart Classroom Attendance (UDP + TCP + AI Agent)

Students check in to class from their phone or laptop on the classroom Wi-Fi.
The teacher sees a live dashboard, and an **AI agent** watches every check-in and
flags cheating (one phone checking in for a friend), strangers, duplicates and bad Wi-Fi.

**Real-world problem:** paper roll calls waste class time, and QR-code attendance
is easy to cheat because someone can send the code to a friend at home. Here,
check-in only works for a device that is **physically on the classroom network**,
because UDP broadcast does not leave the local network.

## How it works

```
 Student device                           Teacher server
 ──────────────                           ──────────────
  1. UDP HELLO  (broadcast 255.255.255.255:50000)  ─────▶  UDP listener
     {class, student_id, device}                          creates one-time nonce
  2.            ◀─────  UDP CHALLENGE {nonce, tcp_port}
     (no reply in 1 s? → retry, up to 6 times)

  3. TCP connect :50001  (3-way handshake)        ─────▶  TCP check-in service
  4. CHECKIN {student_id, nonce, device}          ─────▶  verify nonce, device, IP, roster
  5.            ◀─────  ACK {status: present|late}  or  NACK {reason}
                                                          save to SQLite
                                                          ▼
                                     AI agent (observe → decide → act)
                                                          ▼
                                     HTTP dashboard :8080 (live, every 1 s)
```

### Why UDP for step 1?
* **Discovery without knowing the IP.** The student broadcasts. Whoever is the
  teacher server for that class code answers.
* **Proof of presence.** Routers don't forward broadcasts, so only devices on the
  classroom LAN can get a nonce.
* **Lightweight.** One small datagram, no connection setup.
* **Trade-off:** UDP can **lose packets without telling anyone**. The client has to
  detect this with a timeout and retry. Run the server with `--udp-loss 0.3` to watch it
  happen: the dashboard shows dropped datagrams, and clients needing 2–3 tries.

### Why TCP for step 2?
* The check-in is the official record, so it must arrive **exactly once, complete and in
  order, with a confirmation**. TCP gives us the handshake, acknowledgements,
  retransmission and ordering for free.
* Even with 30–40% simulated UDP loss, **0 check-ins are lost** once the TCP stage starts.

### Security checks on the TCP stage
| Check | Stops |
|---|---|
| Nonce must exist and be unused | Replaying an old check-in |
| Nonce expires after 30 s | Saving a nonce for later |
| Nonce bound to student + device | Using someone else's challenge |
| Nonce bound to the requesting IP | Forwarding the nonce to a friend elsewhere |
| Student must be on roster | Strangers |

## The AI agent (`agent.py`)
The agent runs on its own every 3 seconds in an **observe → decide → act** loop:

* **Observe:** reads the check-ins, protocol log and packet statistics.
* **Decide:** runs detectors for shared devices (proxy attendance), repeat check-ins
  from other phones, rejected attempts, high UDP loss, and students still missing
  when the late period starts.
* **Act:** posts alerts to the dashboard, marks suspicious records **"review"**,
  and writes a plain-language summary for the teacher.

If `ANTHROPIC_API_KEY` is set, the summary is written by Claude through the
Messages API, called with plain `urllib`. Without a key, a built-in rule-based writer
is used, so the project runs fully offline.

## Run it

Requires **Python 3.8+**. There's nothing to install; it uses only the standard library.

```bash
# Terminal 1 — teacher server (late after 20 s, drop 25% of UDP to simulate bad Wi-Fi)
python3 server.py --late-after 20 --udp-loss 0.25

# Open the dashboard
http://localhost:8080

# Terminal 2 — simulate a whole class (on-time, late, proxy cheater, stranger, duplicate, absent)
python3 simulate.py

# Or check in a single student manually
python3 student.py --id S003 --name "Park Seoyeon" --server 127.0.0.1
```

**On a real network:** run the server on the teacher's laptop. On other laptops on
the same Wi-Fi, run `python3 student.py --id S001` with no `--server`, so it
broadcasts. Allow UDP 50000 and TCP 50001 through the firewall.

Optional AI summary:
```bash
export ANTHROPIC_API_KEY=sk-ant-...
python3 server.py
```

## Files
| File | Purpose |
|---|---|
| `server.py` | UDP beacon listener, TCP check-in server, HTTP dashboard, SQLite storage |
| `student.py` | Client: UDP HELLO with retry, then TCP CHECKIN |
| `agent.py` | Autonomous AI agent (detectors, alerts, summaries, optional Claude API) |
| `simulate.py` | Runs a virtual class with realistic and cheating scenarios |
| `dashboard.html` | Live teacher dashboard |
| `roster.json` | Class list |

Attendance is saved to `attendance.db` (SQLite) and can be exported from the
dashboard as CSV.

## Demo script (2 minutes)
1. Start the server with `--udp-loss 0.3` and open the dashboard.
2. Run `simulate.py`. Watch the **purple UDP** lines (some DROPPED) and the **blue TCP**
   ACKs in the live log.
3. Point out the clients that needed 2–3 UDP tries, while every TCP check-in got through.
4. Show the agent's **high** alert: one device checked in two students.
5. Click **Export CSV**.

## How Agentic AI was used in development
This project was built with Claude acting as a coding agent. It planned the
architecture, wrote the server, client, agent and dashboard, then **ran the system
itself**, read the output and fixed bugs it found. For example, it stopped the Wi-Fi alert
from firing again when loss improved, and stopped the absentee alert from repeating.
I reviewed and tested every part and can explain each protocol decision above.
