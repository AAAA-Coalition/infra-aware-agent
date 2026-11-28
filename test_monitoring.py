#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run the monitoring witnesses, then BREAK each guard on purpose and check that a witness turns red.

A green that cannot turn red proves nothing.

    python test_monitoring.py
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config_drift      # noqa: E402
import generate_gatus    # noqa: E402
import production_probe  # noqa: E402


def example_registry(verbose=True):
    """The shipped example must itself be able to turn red."""
    with open(os.path.join(HERE, "examples", "chains.example.json"), encoding="utf-8") as fh:
        reg = json.load(fh)
    problems = production_probe.check_registry(reg)
    text = generate_gatus.generate(reg)
    ok = not problems and text.count("group: WITNESS") == 1
    if verbose:
        print("  %-4s example registry: every chain can turn red, one WITNESS twin %s" % (
            "ok" if ok else "FAIL", problems or ""))
    return 0 if ok else 1


def main():
    total = 0
    for name, run in (("production_probe", production_probe.self_test),
                      ("generate_gatus", generate_gatus.self_test),
                      ("config_drift", config_drift.self_test),
                      ("examples", example_registry)):
        print(chr(10) + "== " + name)
        total += run()

    print(chr(10) + "== mutations: each broken guard must be caught")
    missed = 0

    def mutation(name, mod, attr, value, run):
        nonlocal missed
        saved = getattr(mod, attr)
        setattr(mod, attr, value)
        try:
            caught = run(verbose=False) > 0
        finally:
            setattr(mod, attr, saved)
        print("  %-4s %s" % ("ok" if caught else "FAIL", name + (" -> caught" if caught else " -> NOT caught")))
        missed += 0 if caught else 1

    p, g, c = production_probe, generate_gatus, config_drift
    mutation("witness clock shift set to 0", p, "witness_shift", lambda ch: 0.0, p.self_test)
    mutation("blind probe reported as SILENT", p, "UNKNOWN", p.SILENT, p.self_test)
    mutation("a failed run's exit code ignored", p, "read_raw",
             (lambda real: lambda cc: {k: v for k, v in real(cc).items() if k != "code"})(p.read_raw), p.self_test)
    mutation("suspension ignores resume_on", p, "suspension", lambda ch, now: None, p.self_test)
    mutation("ssh identifier check loosened", p, "ID_RE", re.compile(r".{1,64}"), p.self_test)
    mutation("WITNESS twin dropped", g, "twin_wanted", lambda reg, ch: False, g.self_test)
    mutation("private key written as a value", g, "KEY_REF", "BEGIN-KEY-PLACEHOLDER", g.self_test)
    mutation("--check always in step", g, "check", lambda text, path: True, g.self_test)
    mutation("master_key normalisation removed", c, "normalise", lambda text: text, c.self_test)
    mutation("diff no longer masked", c, "mask", lambda line: line, c.self_test)
    mutation("literal-key guard disabled", c, "LITERAL_KEY", re.compile(r"(?!x)x"), c.self_test)

    print(chr(10) + "TOTAL: %d witness failure(s), %d mutation(s) not caught" % (total, missed))
    return 1 if (total or missed) else 0


if __name__ == "__main__":
    sys.exit(main())
