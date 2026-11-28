#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Production probe: did this chain PRODUCE something useful, and when?

Not "did the program run". One question per chain, answered from its output.

States:
  PRODUCED  the newest useful output is within its threshold
  SILENT    nothing useful since the threshold, or the last run FAILED
  UNKNOWN   the probe is blind (file missing or unreadable, bad JSON, wrong host).
            Never reported as a production failure.

Planted defect ("witness <id>"): the real probe is replayed with the clock
advanced by witness.shift_hours -- exactly what it would see if the chain
stopped producing for that long. The verdict MUST be SILENT and the summary
carries WITNESS. A probe that has never turned red is not in service.

    production_probe.py --chain <id> [--witness] [--now ISO] [--registry FILE]
    production_probe.py --all                    every active chain of this host
    production_probe.py --ssh                    forced-command mode (see below)
    production_probe.py --check-registry         every chain can turn red

Forced-command mode: in authorized_keys,
    restrict,command="/usr/bin/python3 /srv/probe/production_probe.py --ssh" ssh-ed25519 ...
The requested command arrives in SSH_ORIGINAL_COMMAND and may only be "<id>"
or "witness <id>". Exit code is 0 whenever the probe could answer; the verdict
is in the JSON (Gatus tests [BODY].state == PRODUCED).

Read-only: nothing is written, nothing is executed. Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob as _glob
import json
import os
import re
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.environ.get("PROBE_REGISTRY", os.path.join(HERE, "chains.json"))

PRODUCED, SILENT, UNKNOWN = "PRODUCED", "SILENT", "UNKNOWN"
TIMED = ("file", "glob", "json_timestamp", "heartbeat")
ID_RE = re.compile(r"[a-z0-9-]{1,64}")


def load_registry(path: str = REGISTRY) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def to_epoch(v):
    """Epoch seconds from a number or an ISO-8601 string; None if unreadable."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    try:
        return float(s)
    except ValueError:
        pass
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def _key(doc, dotted: str):
    v = doc
    for seg in str(dotted).split("."):
        if not isinstance(v, dict) or seg not in v:
            raise KeyError(dotted)
        v = v[seg]
    return v


def _json(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def read_raw(c: dict) -> dict:
    """Raw reading of one criterion: {"ok", "epoch"?, "value"?, "code"?, "error"?}."""
    t = c.get("type")
    try:
        if t == "file":
            st = os.stat(c["path"])
            if st.st_size == 0 and not c.get("allow_empty"):
                return {"ok": True, "empty": True, "detail": "file is empty"}
            return {"ok": True, "epoch": st.st_mtime, "detail": os.path.basename(c["path"])}
        if t == "glob":
            paths = [p for p in _glob.glob(c["pattern"]) if os.path.isfile(p)]
            if not paths:
                return {"ok": False, "error": "no file matches " + c["pattern"]}
            newest = max(paths, key=lambda p: os.stat(p).st_mtime)
            return {"ok": True, "epoch": os.stat(newest).st_mtime, "detail": os.path.basename(newest)}
        if t == "json_timestamp":
            ep = to_epoch(_key(_json(c["path"]), c["key"]))
            if ep is None:
                return {"ok": False, "error": "unreadable timestamp at " + c["key"]}
            return {"ok": True, "epoch": ep, "detail": c["key"]}
        if t == "heartbeat":
            d = _json(c["path"])
            ep = to_epoch(_key(d, c.get("epoch_key", "epoch")))
            if ep is None:
                return {"ok": False, "error": "heartbeat without a readable epoch"}
            code = _key(d, c.get("code_key", "exit_code"))
            return {"ok": True, "epoch": ep, "code": int(code), "detail": "exit code %s" % code}
        if t == "json_value":
            return {"ok": True, "value": _key(_json(c["path"]), c["key"])}
        return {"ok": False, "error": "unknown criterion type: %r" % (t,)}
    except FileNotFoundError as exc:
        return {"ok": False, "error": "not found: %s" % exc.filename}
    except PermissionError as exc:
        return {"ok": False, "error": "unreadable (permissions): %s" % exc.filename}
    except KeyError as exc:
        return {"ok": False, "error": "key absent: %s" % exc}
    except Exception as exc:  # a broken probe is UNKNOWN, never a crash
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, str(exc)[:200])}


def _age_h(now: float, epoch: float) -> float:
    return round(max(0.0, (now - float(epoch)) / 3600.0), 2)


def evaluate(c: dict, now: float, raw: dict | None = None) -> dict:
    """Raw reading -> verdict of one criterion. Pure when `raw` is given."""
    r = raw if raw is not None else read_raw(c)
    out = {"id": c["id"], "label": c.get("label", c["id"]), "blocking": c.get("blocking", True), "age_h": None}
    if not r.get("ok"):
        out.update(state=UNKNOWN, detail="blind probe: " + str(r.get("error", "?")))
        return out
    t = c.get("type")
    if t == "json_value":
        ok = r["value"] in (c.get("values") or [])
        out.update(state=PRODUCED if ok else SILENT,
                   detail="%s = %r (admitted: %s)" % (c["key"], r["value"], c.get("values")))
        return out
    if r.get("empty"):
        out.update(state=SILENT, detail=r.get("detail", "empty output"))
        return out
    threshold = c.get("threshold_hours")
    age = _age_h(now, r["epoch"])
    out["age_h"] = age
    detail = "%.1f h ago (threshold %s h) -- %s" % (age, threshold, r.get("detail", ""))
    if t == "heartbeat":
        code = r.get("code")
        if code not in (0, None) and code not in (c.get("empty_input_codes") or ()):
            out.update(state=SILENT, detail="last run FAILED: " + detail)
            return out
    if threshold is None or age <= float(threshold):
        out.update(state=PRODUCED, detail=detail)
    else:
        out.update(state=SILENT, detail=detail)
    return out


def aggregate(criteria: list) -> str:
    """SILENT wins over UNKNOWN, UNKNOWN over PRODUCED; non-blocking criteria never decide."""
    blocking = [c for c in criteria if c["blocking"]]
    if any(c["state"] == SILENT for c in blocking):
        return SILENT
    if any(c["state"] == UNKNOWN for c in blocking):
        return UNKNOWN
    return PRODUCED


def witness_shift(ch: dict) -> float:
    return float((ch.get("witness") or {}).get("shift_hours", 0))


def probe_chain(ch: dict, now: float, witness: bool = False) -> dict:
    criteria = [evaluate(c, now) for c in ch["criteria"]]
    state = aggregate(criteria)
    culprits = [c for c in criteria if c["blocking"] and c["state"] == state and state != PRODUCED]
    if culprits:
        summary = "%s -- %s: %s" % (state, culprits[0]["label"], culprits[0]["detail"])
    else:
        summary = "%s -- %s" % (state, "; ".join(
            "%s %s" % (c["label"], "%.1f h" % c["age_h"] if c["age_h"] is not None else c["state"])
            for c in criteria if c["blocking"]))
    if witness:
        summary = "WITNESS (planted defect: clock +%s h) -- %s" % (witness_shift(ch), summary)
    return {"chain": ch["id"], "name": ch.get("name"), "state": state, "witness": witness,
            "summary": summary[:600], "criteria": criteria, "host": socket.gethostname(),
            "measured_utc": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def suspension(ch: dict, now: float) -> str | None:
    """None if probed; "retired" (active false, no date) or "suspended" (before resume_on)."""
    if ch.get("active") is not False:
        return None
    ep = to_epoch(ch.get("resume_on"))
    if ep is None:
        return "retired"       # no date, or unreadable: never resume by chance
    return None if now >= ep else "suspended"


def run(reg: dict, ident: str, witness: bool = False, now: float | None = None) -> dict:
    t = now if now is not None else dt.datetime.now(dt.timezone.utc).timestamp()
    ch = {c["id"]: c for c in reg.get("chains", [])}.get(ident)
    if ch is None:
        return {"chain": ident, "state": UNKNOWN, "summary": "UNKNOWN -- chain absent from the registry"}
    s = suspension(ch, t)
    if s == "retired":
        return {"chain": ident, "state": UNKNOWN, "summary": "UNKNOWN -- retired (active: false), not probed"}
    if s == "suspended":
        return {"chain": ident, "state": PRODUCED,
                "summary": "PRODUCED -- SUSPENDED until %s; probed again from that date on" % ch["resume_on"]}
    machine = (reg.get("hosts", {}).get(ch.get("host"), {}) or {}).get("machine")
    if machine and machine != socket.gethostname():
        return {"chain": ident, "state": UNKNOWN,
                "summary": "UNKNOWN -- probe runs on %s, the chain lives on %s" % (socket.gethostname(), machine)}
    if witness:
        t += witness_shift(ch) * 3600.0
    return probe_chain(ch, t, witness)


def ssh_answer(reg: dict, original_command: str | None, now: float | None = None) -> dict:
    """Forced-command mode: only "<id>" or "witness <id>"; anything else is refused."""
    words = (original_command or "").strip().split()
    if len(words) == 2 and words[0] == "witness":
        ident, witness = words[1], True
    elif len(words) == 1:
        ident, witness = words[0], False
    else:
        return {"state": UNKNOWN, "summary": "UNKNOWN -- command refused"}
    if not ID_RE.fullmatch(ident):
        return {"state": UNKNOWN, "summary": "UNKNOWN -- identifier refused"}
    return run(reg, ident, witness, now)


def check_registry(reg: dict) -> list:
    """Problems that would keep a chain from ever turning red (empty list = sound)."""
    problems, seen = [], set()
    for ch in reg.get("chains", []):
        i = ch.get("id", "?")
        if not ID_RE.fullmatch(str(i)):
            problems.append("%s: identifier does not match %s" % (i, ID_RE.pattern))
        if i in seen:
            problems.append("%s: duplicate identifier" % i)
        seen.add(i)
        timed = [c for c in ch.get("criteria", []) if c.get("blocking", True) and c.get("type") in TIMED]
        if not timed:
            problems.append("%s: no blocking time-based criterion, the witness cannot turn it red" % i)
            continue
        limits = [float(c["threshold_hours"]) for c in timed if c.get("threshold_hours") is not None]
        if not limits:
            problems.append("%s: no threshold_hours on any blocking time-based criterion" % i)
        elif witness_shift(ch) <= min(limits):
            problems.append("%s: witness.shift_hours must exceed the smallest threshold (%s h)" % (i, min(limits)))
    return problems


def self_test(verbose=True):
    """Witnesses on files planted in a temporary directory; returns the failure count."""
    import tempfile
    failures = []

    def check(cond, name):
        if verbose:
            print("  %-4s %s" % ("ok" if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    now = 1_800_000_000.0
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "export.csv")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("row\n")
        os.utime(out, (now - 2 * 3600, now - 2 * 3600))
        beat = os.path.join(d, "beat.json")
        with open(beat, "w", encoding="utf-8") as fh:
            json.dump({"epoch": now - 3600, "exit_code": 0}, fh)
        bad = os.path.join(d, "bad.json")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        crit = {"id": "out", "type": "file", "path": out, "threshold_hours": 26}
        chain = {"id": "export", "host": "h", "witness": {"shift_hours": 48}, "criteria": [crit]}
        reg = {"hosts": {"h": {}}, "chains": [chain]}

        check(run(reg, "export", now=now)["state"] == "PRODUCED", "1. fresh output -> PRODUCED")
        check(run(reg, "export", now=now + 30 * 3600)["state"] == "SILENT", "2. stale output -> SILENT")
        r = evaluate(dict(crit, path=os.path.join(d, "missing.csv")), now)
        check(r["state"] == "UNKNOWN", "3. missing file -> UNKNOWN (blind), not SILENT")
        check(evaluate({"id": "j", "type": "json_timestamp", "path": bad, "key": "t"}, now)["state"] == "UNKNOWN",
              "4. unreadable JSON -> UNKNOWN")
        w = run(reg, "export", witness=True, now=now)
        check(w["state"] == "SILENT" and "WITNESS" in w["summary"], "5. witness mode -> SILENT, summary carries WITNESS")
        hb = {"id": "hb", "type": "heartbeat", "path": beat, "threshold_hours": 2}
        check(evaluate(hb, now)["state"] == "PRODUCED", "6. fresh heartbeat with exit code 0 -> PRODUCED")
        with open(beat, "w", encoding="utf-8") as fh:
            json.dump({"epoch": now - 60, "exit_code": 3}, fh)
        check(evaluate(hb, now)["state"] == "SILENT", "7. fresh heartbeat with exit code 3 -> SILENT (failed run)")
        check(evaluate(dict(hb, empty_input_codes=[3]), now)["state"] == "PRODUCED",
              "8. declared empty-input code -> PRODUCED")
        mixed = [{"blocking": True, "state": "UNKNOWN"}, {"blocking": True, "state": "SILENT"},
                 {"blocking": False, "state": "SILENT"}]
        check(aggregate(mixed) == "SILENT" and aggregate(mixed[:1] + mixed[2:]) == "UNKNOWN",
              "9. SILENT beats UNKNOWN; a non-blocking criterion never decides")
        resume = now + 10 * 86400.0
        iso = dt.datetime.fromtimestamp(resume, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        reg2 = {"hosts": {"h": {}}, "chains": [dict(chain, id="paused", active=False, resume_on=iso)]}
        before = run(reg2, "paused", now=resume - 3600)
        after = run(reg2, "paused", now=resume + 30 * 3600)
        check(before["state"] == "PRODUCED" and "SUSPENDED" in before["summary"] and after["state"] == "SILENT",
              "10. suspended -> PRODUCED until resume_on, then probed for real")
        check(run({"chains": [dict(chain, active=False)]}, "export", now=now)["state"] == "UNKNOWN",
              "11. retired without a date -> never probed")
        refused = [ssh_answer(reg, c, now)["summary"] for c in
                   ("export; rm -rf /", "witness ../etc", "", "cat export x", "EXPORT")]
        check(all("refused" in s for s in refused), "12. ssh: anything but '<id>' or 'witness <id>' is refused")
        check(ssh_answer(reg, "witness export", now)["state"] == "SILENT", "13. ssh: 'witness <id>' replays the witness")
        lame = dict(chain, id="lame", witness={"shift_hours": 10})
        check(check_registry(reg) == [] and len(check_registry({"chains": [lame]})) == 1,
              "14. registry check: a shift below the threshold cannot turn red")
    if verbose:
        print("  %d witness(es), %d failure(s)" % (14, len(failures)))
    return len(failures)


def main(argv: list) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--ssh", action="store_true", help="forced-command mode (SSH_ORIGINAL_COMMAND)")
    p.add_argument("--chain")
    p.add_argument("--all", action="store_true")
    p.add_argument("--witness", action="store_true", help="planted defect: clock advanced")
    p.add_argument("--now", help="ISO-8601, to date the verdict elsewhere")
    p.add_argument("--registry", default=REGISTRY)
    p.add_argument("--check-registry", action="store_true")
    p.add_argument("--self-test", action="store_true", help="run the witnesses")
    a = p.parse_args(argv)
    if a.self_test:
        return 1 if self_test() else 0
    reg = load_registry(a.registry)
    now = to_epoch(a.now) if a.now else None
    if a.ssh:
        print(json.dumps(ssh_answer(reg, os.environ.get("SSH_ORIGINAL_COMMAND"), now), ensure_ascii=False))
        return 0
    if a.check_registry:
        problems = check_registry(reg)
        for pr in problems:
            print("PROBLEM " + pr)
        print("%d problem(s)" % len(problems))
        return 1 if problems else 0
    if a.all:
        t = now if now is not None else dt.datetime.now(dt.timezone.utc).timestamp()
        ids = [c["id"] for c in reg.get("chains", []) if suspension(c, t) is None]
    elif a.chain:
        ids = [a.chain]
    else:
        p.error("--chain, --all, --ssh or --check-registry")
    worst = 0
    for ident in ids:
        r = run(reg, ident, a.witness, now)
        print(json.dumps(r, ensure_ascii=False))
        worst = max(worst, {PRODUCED: 0, SILENT: 1, UNKNOWN: 3}.get(r["state"], 3))
    return worst


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
