#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Config drift guard: is the PRODUCTION LiteLLM config the one in origin/main?

A gateway config hand-edited in production while the repository still
describes the old aliases is invisible until something compares the two.

The single admitted difference: general_settings.master_key. Production may
keep a literal value; the repository carries os.environ/LITELLM_MASTER_KEY.
Production is normalised to that reference BEFORE hashing. No key value is ever
printed: diffs are masked, and a literal key in the repository is refused
(rates such as input_cost_per_token are not keys).

    config_drift.py              compare (0 identical, 1 DRIFT, 2 blind)
    config_drift.py --deploy     install origin/main in production (master_key re-injected),
                                 with a backup; roll back if the gateway stops answering
    config_drift.py --witness    run the witnesses

Environment (or the matching --options):
    DRIFT_CONF     production config        (default /etc/litellm/config.yaml)
    DRIFT_MIRROR   git clone of the repo    (default /srv/repo-mirror)
    DRIFT_PATH     config path in the repo  (default litellm/config.yaml)
    DRIFT_SERVICE  systemd unit to restart  (default litellm)
    DRIFT_PORT     local gateway port       (default 4000)
"""
import argparse
import datetime
import difflib
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

CONF = os.environ.get("DRIFT_CONF", "/etc/litellm/config.yaml")
MIRROR = os.environ.get("DRIFT_MIRROR", "/srv/repo-mirror")
PATH = os.environ.get("DRIFT_PATH", "litellm/config.yaml")
SERVICE = os.environ.get("DRIFT_SERVICE", "litellm")
PORT = os.environ.get("DRIFT_PORT", "4000")
REFERENCE = "os.environ/LITELLM_MASTER_KEY"
MK_LINE = re.compile(r"^(\s*master_key:\s*)(.*)$", re.M)
# A key value that is NOT an environment reference: refused in the repository.
LITERAL_KEY = re.compile(r"^\s*(api_key|master_key|[\w-]*(token|secret|password))\s*:\s*(?!os\.environ/)\S", re.M | re.I)


def normalise(text):
    """Production as the repository must carry it: master_key -> reference."""
    return MK_LINE.sub(lambda m: m.group(1) + REFERENCE, text)


def inject(repo_text, prod):
    """The repository file with production's literal master_key (never printed)."""
    m = MK_LINE.search(prod)
    if not m:
        raise ValueError("no master_key in production")
    value = m.group(2).strip()
    if not value or value.startswith("os.environ/"):
        raise ValueError("production has no literal master_key to re-inject")
    if len(MK_LINE.findall(repo_text)) != 1:
        raise ValueError("the repository must carry exactly one master_key line")
    return MK_LINE.sub(lambda mm: mm.group(1) + value, repo_text)


def literal_keys(text):
    """Line numbers of literal keys; *_per_token rates are excluded."""
    return [text[:m.start()].count("\n") + 1 for m in LITERAL_KEY.finditer(text)
            if not m.group(1).lower().endswith("per_token")]


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask(line):
    return re.sub(r"(?i)((api_key|master_key|token|secret|password)\s*:\s*)(?!os\.environ/)\S.*", r"\1<masked>", line)


def compare(repo_text, prod):
    """(identical, diff lines with key values masked)."""
    n = normalise(prod)
    if digest(n) == digest(repo_text):
        return True, []
    return False, [mask(l.rstrip("\n")) for l in difflib.unified_diff(
        repo_text.splitlines(True), n.splitlines(True), "origin/main", "production", n=0)]


def git(*args):
    return subprocess.run(["git", "-C", MIRROR] + list(args), capture_output=True, text=True, timeout=120)


def read_repo():
    """(text, revision) of origin/main, after a fetch: a mirror is only a staging point."""
    f = git("fetch", "-q", "origin", "main")
    if f.returncode != 0:
        raise RuntimeError("mirror fetch failed: %s" % f.stderr.strip()[:160])
    rev = git("rev-parse", "--short", "origin/main").stdout.strip()
    s = git("show", "origin/main:" + PATH)
    if s.returncode != 0:
        raise RuntimeError("%s absent from origin/main" % PATH)
    return s.stdout, rev


def check_once():
    try:
        with io.open(CONF, encoding="utf-8") as fh:
            prod = fh.read()
        repo_text, rev = read_repo()
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print("BLIND: %s" % e)
        return 2
    lit = literal_keys(repo_text)
    if lit:
        print("RED: the repository carries a literal key (lines %s) -- remove it from history" % lit)
        return 1
    ok, diff = compare(repo_text, prod)
    print("origin/main %s: %s" % (rev, digest(repo_text)[:16]))
    print("production (master_key normalised): %s" % digest(normalise(prod))[:16])
    if ok:
        print("IDENTICAL: production is origin/main (%s)" % CONF)
        return 0
    print("DRIFT: production differs from origin/main (%d diff line(s)):" % len(diff))
    for l in diff[:40]:
        print("   " + l)
    print("Fix: commit production to the repository, or deploy: %s --deploy" % sys.argv[0])
    return 1


def answers():
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s/health/liveliness" % PORT, timeout=5) as r:
            return r.status == 200
    except Exception:                                              # noqa: BLE001
        return False


def deploy():
    with io.open(CONF, encoding="utf-8") as fh:
        prod = fh.read()
    repo_text, rev = read_repo()
    if literal_keys(repo_text):
        print("REFUSED: literal key in the repository (lines %s)" % literal_keys(repo_text))
        return 1
    if compare(repo_text, prod)[0]:
        print("nothing to deploy: production is already origin/main %s" % rev)
        return 0
    rendered = inject(repo_text, prod)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = "%s.before-deploy-%s" % (CONF, stamp)
    shutil.copy2(CONF, backup)
    tmp = CONF + ".new"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(rendered)
    shutil.copymode(CONF, tmp)
    os.replace(tmp, CONF)
    subprocess.run(["systemctl", "restart", SERVICE], check=False, timeout=120)
    for _ in range(60):
        time.sleep(2)
        if answers():
            break
    if not answers():
        print("FAILED: the gateway stopped answering after deploy -- ROLLING BACK")
        shutil.copy2(backup, CONF)
        subprocess.run(["systemctl", "restart", SERVICE], check=False, timeout=120)
        return 1
    print("DEPLOYED: origin/main %s -> %s (backup %s); gateway alive" % (rev, CONF, backup))
    with io.open(CONF, encoding="utf-8") as fh:
        return 0 if compare(repo_text, fh.read())[0] else 1


def self_test(verbose=True):
    failures = []

    def check(cond, name):
        if verbose:
            print("  %-4s %s" % ("ok" if cond else "FAIL", name))
        if not cond:
            failures.append(name)

    ref = "os.environ/LITELLM_MASTER_KEY"   # literal here: a witness must not read the value it guards
    repo_text = ("model_list:\n- model_name: a\n  litellm_params:\n    api_key: os.environ/K\n"
                 "general_settings:\n  master_key: %s\n" % ref)
    prod = repo_text.replace(ref, "literal-test-value")
    check(compare(repo_text, prod)[0], "1. only the literal master_key differs -> IDENTICAL")
    check(not compare(repo_text, prod.replace("model_name: a", "model_name: b"))[0],
          "2. an alias changed in production -> DRIFT")
    d = compare(repo_text, prod.replace("os.environ/K", "leaked-test-value"))[1]
    check(bool(d) and not any("leaked-test-value" in l for l in d),
          "3. a literal key in production never appears in the diff")
    check(inject(repo_text, prod) == prod, "4. deploy re-injects production's master_key")
    check(literal_keys(repo_text) == [] and literal_keys(prod) == [6],
          "5. a literal key in the repository is found")
    try:
        inject(repo_text, repo_text)
        refused = False
    except ValueError:
        refused = True
    check(refused, "6. production without a literal value -> deploy refused")
    check(literal_keys("  model_info:\n    input_cost_per_token: 5.7e-07\n    output_cost_per_token: 0\n") == []
          and literal_keys("    access_token: abc\n") == [1],
          "7. a *_per_token rate is not a key; a literal access_token is")
    if verbose:
        print("  %d witness(es), %d failure(s)" % (7, len(failures)))
    return len(failures)


def main(argv):
    global CONF, MIRROR, PATH, SERVICE, PORT
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--deploy", action="store_true")
    p.add_argument("--witness", action="store_true")
    p.add_argument("--conf", default=CONF)
    p.add_argument("--mirror", default=MIRROR)
    p.add_argument("--path", default=PATH)
    p.add_argument("--service", default=SERVICE)
    p.add_argument("--port", default=PORT)
    a = p.parse_args(argv)
    CONF, MIRROR, PATH, SERVICE, PORT = a.conf, a.mirror, a.path, a.service, a.port
    if a.witness:
        return 1 if self_test() else 0
    return deploy() if a.deploy else check_once()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
