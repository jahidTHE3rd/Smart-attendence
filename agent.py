"""
AI Attendance Agent
===================

An autonomous agent that runs beside the server in an observe -> decide -> act loop:

  OBSERVE  read a snapshot of check-ins, protocol events and packet statistics
  DECIDE   run a set of detectors ("tools") that look for suspicious patterns
  ACT      raise alerts on the dashboard, flag records for teacher review,
           and write a plain-language class summary

If the environment variable ANTHROPIC_API_KEY is set, the summary is written by
Claude (via the Messages API, using only urllib). Otherwise a built-in rule-based
writer is used, so the project works fully offline.
"""
import json
import os
import threading
import time
import urllib.request
from collections import defaultdict

MODEL = os.environ.get("ATTENDANCE_MODEL", "claude-sonnet-5-5")


class AttendanceAgent(threading.Thread):
    def __init__(self, state, interval=3.0, llm_every=30.0):
        super().__init__(daemon=True)
        self.state = state
        self.interval = interval
        self.llm_every = llm_every
        self._last_llm = 0.0
        self._raised = set()   # alert keys already raised (avoid duplicates)
        self.use_llm = bool(os.environ.get("ANTHROPIC_API_KEY"))

    # ------------------------------------------------------------------ loop
    def run(self):
        self.state.log("AGENT", f"started (summary writer: {'Claude API' if self.use_llm else 'built-in rules'})")
        while True:
            time.sleep(self.interval)
            try:
                snap = self.state.snapshot()            # OBSERVE
                findings = self.decide(snap)            # DECIDE
                self.act(findings, snap)                # ACT
            except Exception as e:  # the agent must never crash the server
                self.state.log("AGENT", f"error: {e}")

    # ------------------------------------------------------------- detectors
    def decide(self, snap):
        findings = []
        findings += self.shared_devices(snap)
        findings += self.ip_clusters(snap)
        findings += self.rejected_attempts(snap)
        findings += self.network_health(snap)
        findings += self.absentees(snap)
        return findings

    def shared_devices(self, snap):
        """One phone checking in for several students = likely proxy attendance."""
        by_dev = defaultdict(list)
        for r in snap["checkins"].values():
            by_dev[r["device"]].append(r["student_id"])
        out = []
        for dev, ids in by_dev.items():
            if len(ids) > 1:
                out.append({
                    "key": f"dev:{dev}:{','.join(sorted(ids))}", "level": "high",
                    "text": f"Same device ({dev[:8]}…) checked in {len(ids)} students: {', '.join(sorted(ids))}. Possible proxy attendance.",
                    "flag": ids,
                })
        for r in snap["checkins"].values():
            if r.get("extra_devices"):
                out.append({
                    "key": f"multi:{r['student_id']}:{len(r['extra_devices'])}", "level": "medium",
                    "text": f"{r['student_id']} tried to check in again from {len(r['extra_devices'])} other device(s).",
                    "flag": [r["student_id"]],
                })
        return out

    def ip_clusters(self, snap):
        """Many students behind one IP is normal on NAT, but worth noting if unusual."""
        by_ip = defaultdict(list)
        for r in snap["checkins"].values():
            by_ip[r["ip"]].append(r["student_id"])
        n = max(len(snap["checkins"]), 1)
        out = []
        for ip, ids in by_ip.items():
            if len(ids) >= 4 and len(ids) / n > 0.8 and ip not in ("127.0.0.1",):
                out.append({"key": f"ip:{ip}", "level": "low",
                            "text": f"{len(ids)} check-ins came from one IP ({ip}). Fine if the room uses NAT; check otherwise.",
                            "flag": []})
        return out

    def rejected_attempts(self, snap):
        out = []
        for e in snap["events"]:
            if e["proto"] == "TCP" and e["msg"].startswith("REJECT"):
                out.append({"key": f"rej:{e['t']}:{e['msg']}", "level": "medium",
                            "text": f"Rejected check-in at {e['t']}: {e['msg'][7:]}", "flag": []})
        return out

    def network_health(self, snap):
        s = snap["stats"]
        if s["udp_received"] >= 10:
            rate = s["udp_dropped"] / s["udp_received"]
            if rate >= 0.15:
                bucket = int(rate * 10)  # re-alert only when it gets notably worse
                if bucket <= getattr(self, "_worst_loss", 0):
                    return []
                self._worst_loss = bucket
                return [{"key": f"loss:{bucket}", "level": "low",
                         "text": f"Wi-Fi looks unreliable: {rate:.0%} of UDP beacons were lost. "
                                 f"Clients are retrying; TCP check-ins are unaffected.",
                         "flag": []}]
        return []

    def absentees(self, snap):
        if snap["elapsed"] < snap["late_after"] or not snap["roster"]:
            return []
        missing = sorted(set(snap["roster"]) - set(snap["checkins"]))
        if not missing:
            return []
        return [{"key": "absent", "level": "info",  # once, when the late period begins
                 "text": f"Late period started. Still missing: {', '.join(missing)}.", "flag": []}]

    # ------------------------------------------------------------------- act
    def act(self, findings, snap):
        for f in findings:
            if f["key"] in self._raised:
                continue
            self._raised.add(f["key"])
            with self.state.lock:
                self.state.alerts.append({"t": time.strftime("%H:%M:%S"), "level": f["level"], "text": f["text"]})
                for sid in f["flag"]:
                    if sid in self.state.checkins:
                        self.state.checkins[sid]["flag"] = "review"
            self.state.log("AGENT", f"[{f['level']}] {f['text']}")

        if self.use_llm and time.time() - self._last_llm > self.llm_every and snap["checkins"]:
            self._last_llm = time.time()
            self._llm_text = self.llm_summary(snap) or getattr(self, "_llm_text", None)
        summary = getattr(self, "_llm_text", None) or self.rule_summary(snap)
        with self.state.lock:
            self.state.summary = summary

    # --------------------------------------------------------------- summary
    def rule_summary(self, snap):
        c = snap["checkins"].values()
        present = sum(1 for r in c if r["status"] == "present")
        late = sum(1 for r in c if r["status"] == "late")
        total = len(snap["roster"]) or len(snap["checkins"])
        absent = max(total - present - late, 0)
        review = [r["student_id"] for r in c if r.get("flag")]
        s = snap["stats"]
        text = f"{present} present, {late} late, {absent} not yet checked in (of {total})."
        if review:
            text += f" Needs review: {', '.join(sorted(review))}."
        if s["udp_received"]:
            text += f" Network: {s['udp_dropped']}/{s['udp_received']} UDP beacons lost, {s['tcp_accepted']} TCP check-ins confirmed."
        return text

    def llm_summary(self, snap):
        prompt = (
            "You are a classroom attendance assistant. Using the JSON below, write a short (max 4 sentences) "
            "plain-language summary for the teacher: attendance numbers, anything suspicious and what to do "
            "about it, and whether the network is healthy.\n\n"
            + json.dumps({k: snap[k] for k in ("class_code", "elapsed", "late_after", "roster", "checkins", "alerts", "stats")})
        )
        body = json.dumps({"model": MODEL, "max_tokens": 300,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages", data=body,
            headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                     "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.load(resp)
            return "[Claude] " + "".join(b.get("text", "") for b in data.get("content", [])).strip()
        except Exception as e:
            self.state.log("AGENT", f"LLM call failed, using built-in summary ({e.__class__.__name__})")
            return None
