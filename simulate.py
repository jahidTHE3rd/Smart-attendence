#!/usr/bin/env python3
"""
Classroom simulator - runs a whole class of virtual students against the server
so you can demo everything on one laptop.

Scenarios included:
  * most students arrive on time
  * a few arrive late
  * one student checks in for a friend using the SAME phone (proxy attendance)
  * one stranger who is not on the roster
  * one student tries to check in twice from two phones
  * a couple of students never show up

Start the server first, e.g.:
  python3 server.py --late-after 20 --udp-loss 0.25
then:
  python3 simulate.py
"""
import argparse
import hashlib
import json
import random
import threading
import time

from student import check_in


def dev(name):
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="127.0.0.1")
    ap.add_argument("--roster", default="roster.json")
    ap.add_argument("--class", dest="class_code", default="NET101")
    ap.add_argument("--speed", type=float, default=1.0, help=">1 = faster demo")
    a = ap.parse_args()

    roster = json.load(open(a.roster))
    ids = sorted(roster)
    random.seed(7)

    # (delay seconds, student_id, name, device)
    plan = []
    on_time, late, absent = ids[:-4], ids[-4:-2], ids[-2:]
    for sid in on_time:
        plan.append((random.uniform(1, 15), sid, roster[sid], dev(sid)))
    for sid in late:
        plan.append((random.uniform(24, 32), sid, roster[sid], dev(sid)))
    # proxy attendance: the 2nd on-time student's phone also checks in an absent friend
    plan.append((17, absent[0], roster[absent[0]], dev(on_time[1])))
    # stranger not on the roster
    plan.append((9, "S999", "Unknown Person", dev("stranger")))
    # duplicate: first student tries again from another phone
    plan.append((20, on_time[0], roster[on_time[0]], dev("second-phone")))

    def run(delay, sid, name, device):
        time.sleep(delay / a.speed)
        r = check_in(sid, name, a.class_code, a.server, device=device, verbose=False)
        status = r.get("status") or r.get("reason")
        print(f"{time.strftime('%H:%M:%S')}  {sid:5} {name:18} -> {r['type']:4} {status}  (UDP tries: {r.get('attempts')})")

    print(f"Simulating {len(plan)} check-ins ({absent[1]} will stay absent)...\n")
    threads = [threading.Thread(target=run, args=p) for p in sorted(plan)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("\nDone. Open the dashboard to see the AI agent's alerts.")


if __name__ == "__main__":
    main()
