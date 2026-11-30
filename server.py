#!/usr/bin/env python3
"""
Smart Classroom Attendance - Teacher Server
===========================================

Runs three services at once:

  UDP  :50000  Beacon listener. Students' phones send a small "HELLO" datagram
               (usually a broadcast on the class Wi-Fi). The server answers with
               a one-time CHALLENGE nonce. Fast, connectionless, may be lost.

  TCP  :50001  Check-in service. The student opens a TCP connection, proves it
               received the nonce, and gets a reliable ACK. This is the
               "official" attendance record.

  HTTP :8080   Live dashboard for the teacher (roster, packet stats, AI alerts).

Why both protocols?
  * UDP broadcast lets a phone find the teacher's server without knowing its IP,
    and only reaches devices on the same local network (proof of presence).
  * TCP guarantees the check-in is delivered exactly once, in order, with a reply.

Usage:
  python3 server.py --class NET101 --roster roster.json --late-after 60 --udp-loss 0.2
"""
import argparse
import csv
import io
import json
import os
import random
import secrets
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import AttendanceAgent

NONCE_TTL = 30  # seconds a challenge stays valid


class State:
    """Everything the server knows, shared between threads (protected by a lock)."""

    def __init__(self, class_code, roster, late_after, db_path):
        self.lock = threading.Lock()
        self.class_code = class_code
        self.roster = roster                  # {student_id: name}
        self.started = time.time()
        self.late_after = late_after          # seconds after start => "late"
        self.pending = {}                     # nonce -> challenge info
        self.checkins = {}                    # student_id -> record
        self.events = []                      # recent protocol log
        self.alerts = []                      # written by the AI agent
        self.summary = "Waiting for students..."
        self.stats = {
            "udp_received": 0, "udp_dropped": 0, "udp_replies": 0,
            "tcp_connections": 0, "tcp_accepted": 0, "tcp_rejected": 0,
        }
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS attendance ("
            "class TEXT, date TEXT, student_id TEXT, name TEXT, status TEXT,"
            "time TEXT, ip TEXT, device TEXT)"
        )
        self.db.commit()

    def bump(self, key):
        with self.lock:
            self.stats[key] += 1

    def log(self, proto, msg):
        line = {"t": time.strftime("%H:%M:%S"), "proto": proto, "msg": msg}
        with self.lock:
            self.events.append(line)
            del self.events[:-300]
        print(f"{line['t']} [{proto:5}] {msg}", flush=True)

    def snapshot(self):
        """A copy of the state that is safe to read without the lock (used by agent + dashboard)."""
        with self.lock:
            return {
                "class_code": self.class_code,
                "elapsed": int(time.time() - self.started),
                "late_after": self.late_after,
                "roster": dict(self.roster),
                "checkins": {k: dict(v) for k, v in self.checkins.items()},
                "events": list(self.events[-80:]),
                "alerts": list(self.alerts),
                "summary": self.summary,
                "stats": dict(self.stats),
            }


# --------------------------------------------------------------------------- UDP
def udp_service(state, host, udp_port, tcp_port, loss):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, udp_port))
    state.log("UDP", f"listening for beacons on {host}:{udp_port} (simulated loss {loss:.0%})")

    while True:
        data, addr = sock.recvfrom(4096)
        state.bump("udp_received")

        # Simulated bad Wi-Fi: silently drop some datagrams. UDP gives no
        # warning to the sender - the client must time out and retry.
        if random.random() < loss:
            state.bump("udp_dropped")
            state.log("UDP", f"DROPPED datagram from {addr[0]}:{addr[1]} (simulated loss)")
            continue

        try:
            msg = json.loads(data.decode())
        except (ValueError, UnicodeDecodeError):
            state.log("UDP", f"ignored malformed datagram from {addr[0]}")
            continue

        if msg.get("type") != "HELLO" or msg.get("class") != state.class_code:
            continue  # another class on the same network - not for us

        sid = str(msg.get("student_id", "")).strip()
        nonce = secrets.token_hex(8)
        with state.lock:
            # forget expired challenges
            now = time.time()
            for n in [n for n, p in state.pending.items() if now - p["issued"] > NONCE_TTL]:
                del state.pending[n]
            state.pending[nonce] = {
                "student_id": sid,
                "name": str(msg.get("name", "")),
                "device": str(msg.get("device", "")),
                "ip": addr[0],
                "issued": now,
            }

        reply = {"type": "CHALLENGE", "nonce": nonce, "tcp_port": tcp_port, "ttl": NONCE_TTL}
        sock.sendto(json.dumps(reply).encode(), addr)
        state.bump("udp_replies")
        state.log("UDP", f"HELLO from {sid} @ {addr[0]} -> CHALLENGE {nonce[:6]}...")


# --------------------------------------------------------------------------- TCP
def tcp_service(state, host, tcp_port):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, tcp_port))
    srv.listen(64)
    state.log("TCP", f"check-in service listening on {host}:{tcp_port}")
    while True:
        conn, addr = srv.accept()
        state.bump("tcp_connections")
        threading.Thread(target=handle_checkin, args=(state, conn, addr), daemon=True).start()


def handle_checkin(state, conn, addr):
    with conn:
        conn.settimeout(10)
        f = conn.makefile("rwb")
        try:
            line = f.readline(4096)  # one JSON message per line
            msg = json.loads(line.decode())
            reply = process_checkin(state, msg, addr)
        except (ValueError, UnicodeDecodeError, socket.timeout) as e:
            reply = {"type": "NACK", "reason": f"bad request ({e.__class__.__name__})"}
        if reply["type"] == "ACK":
            state.bump("tcp_accepted")
        else:
            state.bump("tcp_rejected")
        f.write((json.dumps(reply) + "\n").encode())
        f.flush()


def process_checkin(state, msg, addr):
    sid = str(msg.get("student_id", "")).strip()
    nonce = msg.get("nonce", "")
    device = str(msg.get("device", ""))

    with state.lock:
        p = state.pending.pop(nonce, None)

    def reject(reason):
        state.log("TCP", f"REJECT {sid or '?'} @ {addr[0]}: {reason}")
        return {"type": "NACK", "reason": reason}

    if p is None:
        return reject("unknown or already-used nonce")
    if time.time() - p["issued"] > NONCE_TTL:
        return reject("nonce expired")
    if p["student_id"] != sid or p["device"] != device:
        return reject("nonce was issued to a different student/device")
    if p["ip"] != addr[0]:
        return reject("nonce forwarded from another IP")
    if state.roster and sid not in state.roster:
        return reject("student not on class roster")

    elapsed = time.time() - state.started
    status = "late" if elapsed > state.late_after else "present"
    now = time.strftime("%H:%M:%S")
    name = state.roster.get(sid) or p["name"] or sid

    with state.lock:
        if sid in state.checkins:
            prev = state.checkins[sid]
            state.checkins[sid].setdefault("extra_devices", [])
            if device != prev["device"]:
                state.checkins[sid]["extra_devices"].append(device)
            already = True
        else:
            state.checkins[sid] = {
                "student_id": sid, "name": name, "status": status, "time": now,
                "elapsed": int(elapsed), "ip": addr[0], "device": device, "flag": "",
            }
            state.db.execute(
                "INSERT INTO attendance VALUES (?,?,?,?,?,?,?,?)",
                (state.class_code, time.strftime("%Y-%m-%d"), sid, name, status, now, addr[0], device),
            )
            state.db.commit()
            already = False

    if already:
        state.log("TCP", f"{sid} already checked in - duplicate ignored")
        return {"type": "ACK", "status": "already", "name": name}

    state.log("TCP", f"ACK {sid} ({name}) -> {status.upper()} at {now}")
    return {"type": "ACK", "status": status, "name": name, "time": now}


# --------------------------------------------------------------------------- HTTP
def make_http_handler(state):
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "dashboard.html"), "rb") as fh:
        page = fh.read()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep console clean
            pass

        def send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self.send(200, page, "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self.send(200, json.dumps(state.snapshot()).encode(), "application/json")
            elif self.path == "/export.csv":
                snap = state.snapshot()
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["student_id", "name", "status", "time", "ip", "device", "flag"])
                ids = sorted(set(snap["roster"]) | set(snap["checkins"]))
                for sid in ids:
                    r = snap["checkins"].get(sid)
                    if r:
                        w.writerow([sid, r["name"], r["status"], r["time"], r["ip"], r["device"], r["flag"]])
                    else:
                        w.writerow([sid, snap["roster"].get(sid, ""), "absent", "", "", "", ""])
                self.send(200, buf.getvalue().encode(), "text/csv")
            else:
                self.send(404, b"not found", "text/plain")

    return Handler


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Smart Classroom Attendance server")
    ap.add_argument("--class", dest="class_code", default="NET101")
    ap.add_argument("--roster", default="roster.json", help="JSON {student_id: name}; empty = accept anyone")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--udp-port", type=int, default=50000)
    ap.add_argument("--tcp-port", type=int, default=50001)
    ap.add_argument("--http-port", type=int, default=8080)
    ap.add_argument("--late-after", type=int, default=60, help="seconds after start before check-ins count as late")
    ap.add_argument("--udp-loss", type=float, default=0.0, help="fraction of UDP datagrams to drop (0-1) to simulate bad Wi-Fi")
    ap.add_argument("--db", default="attendance.db")
    args = ap.parse_args()

    roster = {}
    if args.roster and os.path.exists(args.roster):
        with open(args.roster) as fh:
            roster = json.load(fh)

    state = State(args.class_code, roster, args.late_after, args.db)
    state.log("INFO", f"class {args.class_code}, {len(roster)} students on roster, late after {args.late_after}s")

    threading.Thread(target=udp_service, args=(state, args.host, args.udp_port, args.tcp_port, args.udp_loss), daemon=True).start()
    threading.Thread(target=tcp_service, args=(state, args.host, args.tcp_port), daemon=True).start()
    AttendanceAgent(state).start()

    httpd = ThreadingHTTPServer((args.host, args.http_port), make_http_handler(state))
    state.log("HTTP", f"dashboard at http://localhost:{args.http_port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
