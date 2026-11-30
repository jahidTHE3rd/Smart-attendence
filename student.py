#!/usr/bin/env python3
"""
Smart Classroom Attendance - Student Client
===========================================

Two-step check-in:

  1. UDP  Send a HELLO beacon (broadcast by default, so the student does not need
          to know the teacher's IP). Wait for a CHALLENGE. UDP can lose packets,
          so we time out and RETRY ourselves - UDP will not do it for us.

  2. TCP  Connect to the server that answered, send CHECKIN with the nonce, and
          receive a reliable ACK/NACK. TCP handles retransmission and ordering.

Usage:
  python3 student.py --id S001 --name "Kim Minji"                    # broadcast on LAN
  python3 student.py --id S001 --name "Kim Minji" --server 127.0.0.1 # same machine
"""
import argparse
import hashlib
import json
import socket
import time
import uuid


def default_device_id():
    # A stable per-machine id (hash of the MAC address) - stands in for a phone's device id.
    return hashlib.sha256(str(uuid.getnode()).encode()).hexdigest()[:16]


def check_in(student_id, name, class_code="NET101", server="255.255.255.255",
             udp_port=50000, device=None, retries=6, timeout=1.0, verbose=True):
    device = device or default_device_id()
    say = print if verbose else (lambda *a, **k: None)

    # ---------- step 1: UDP beacon with manual retry ----------
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    udp.settimeout(timeout)
    hello = json.dumps({"type": "HELLO", "class": class_code, "student_id": student_id,
                        "name": name, "device": device}).encode()
    challenge, server_ip = None, None
    t0 = time.time()
    for attempt in range(1, retries + 1):
        udp.sendto(hello, (server, udp_port))
        say(f"[UDP] attempt {attempt}: HELLO sent to {server}:{udp_port}")
        try:
            data, addr = udp.recvfrom(4096)
            msg = json.loads(data.decode())
            if msg.get("type") == "CHALLENGE":
                challenge, server_ip = msg, addr[0]
                say(f"[UDP] CHALLENGE received from {server_ip} after {attempt} attempt(s), "
                    f"{(time.time() - t0) * 1000:.0f} ms")
                break
        except socket.timeout:
            say(f"[UDP] no reply within {timeout}s (packet lost?) - retrying")
    udp.close()
    if not challenge:
        say("[UDP] gave up: no teacher server found on this network")
        return {"type": "FAIL", "reason": "no UDP reply", "attempts": retries}

    # ---------- step 2: reliable TCP check-in ----------
    with socket.create_connection((server_ip, challenge["tcp_port"]), timeout=5) as tcp:
        say(f"[TCP] connected to {server_ip}:{challenge['tcp_port']} (3-way handshake done)")
        req = {"type": "CHECKIN", "student_id": student_id, "nonce": challenge["nonce"], "device": device}
        tcp.sendall((json.dumps(req) + "\n").encode())
        reply = json.loads(tcp.makefile("rb").readline().decode())
    reply["attempts"] = attempt
    if reply["type"] == "ACK":
        say(f"[TCP] ACK: {reply.get('name', student_id)} marked {reply['status'].upper()}")
    else:
        say(f"[TCP] NACK: {reply.get('reason')}")
    return reply


def main():
    ap = argparse.ArgumentParser(description="Student check-in client")
    ap.add_argument("--id", required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--class", dest="class_code", default="NET101")
    ap.add_argument("--server", default="255.255.255.255", help="broadcast address or teacher IP")
    ap.add_argument("--udp-port", type=int, default=50000)
    ap.add_argument("--device", default=None, help="override device id (for testing)")
    ap.add_argument("--retries", type=int, default=6)
    ap.add_argument("--timeout", type=float, default=1.0)
    a = ap.parse_args()
    check_in(a.id, a.name, a.class_code, a.server, a.udp_port, a.device, a.retries, a.timeout)


if __name__ == "__main__":
    main()
