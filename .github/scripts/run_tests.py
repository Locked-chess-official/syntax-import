#!/usr/bin/env python3
"""CI test driver: run pytest, then rerun only the tests that failed, once.

The job fails only if a test fails again. Usage::

    python .github/scripts/run_tests.py [--label TEXT] [--tests PATH] [--timeout SECONDS]
                                        [--forbid-skip REGEX] [other pytest options, e.g. -m gui]

Why a second pytest run instead of a plugin such as pytest-rerunfailures: a failing unittest
subTest is reported as "SUBFAILED" while its test counts as passed, and the plugin does not
rerun it. Here every failure line of the first run ("FAILED", "ERROR", "SUBFAILED") names a test,
and the second run executes exactly those tests again, in a fresh process.

* first run exits 0                        -> done;
* first run exits 1 (tests failed)         -> rerun the failed tests, exit with the rerun's status;
* first run exits 2, 3, 4 (interrupted, internal or usage error), or 1 without any failure line
  (a timeout in thread mode kills pytest before it can print its summary)
                                           -> rerun the whole suite once;
* first run exits 5 (no tests collected)   -> fail (a rerun cannot help).

pytest-timeout is used when it is installed (a hung test then fails instead of stalling the job).
A summary is written to $GITHUB_STEP_SUMMARY and ::warning:: / ::error:: annotations are printed.
Works on Python 3.9+ without any third-party package besides pytest.
"""

import argparse
import importlib.util
import os
import re
import signal
import subprocess
import sys

FAIL_LINE = re.compile(r"^(?:FAILED|ERROR|SUBFAILED|SUBFAIL)(?:\(.*?\))? (\S+?\.py(?:::\S+)?)(?: - .*)?$")
SKIP_LINE = re.compile(r"^SKIPPED \[\d+\] .*$")
RESULT_LINE = re.compile(r"^=+ (.*\b(?:passed|failed|error|errors|skipped|deselected|no tests ran).* in [\d.]+s.*?) =+$")
GITHUB = bool(os.environ.get("GITHUB_ACTIONS"))


def run(cmd, label):
    print(("\n::group::%s" % label) if GITHUB else ("\n=== %s ===" % label), flush=True)
    print("$ " + " ".join(cmd), flush=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", env=env)
    lines = []
    for line in proc.stdout:
        sys.stdout.write(line)
        lines.append(line.rstrip("\n"))
    proc.wait()
    if GITHUB:
        print("::endgroup::", flush=True)
    return proc.returncode, lines


def failed_ids(lines):
    ids = []
    for line in lines:
        m = FAIL_LINE.match(line.strip())
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def result_line(lines):
    for line in reversed(lines):
        m = RESULT_LINE.match(line.strip())
        if m:
            return m.group(1)
    return "no pytest result line"


def bullets(items):
    return ["- `%s`" % i for i in items]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--label", default=os.environ.get("CI_LABEL", "tests"))
    ap.add_argument("--tests", default="tests")
    ap.add_argument("--timeout", type=int, default=180, help="seconds per test (needs pytest-timeout)")
    ap.add_argument("--forbid-skip", metavar="REGEX", default=None,
                    help="fail if a skipped test's reason matches (e.g. 'Tk not available' on a job that must run the GUI tests)")
    args, pytest_args = ap.parse_known_args(argv)    # everything else goes to pytest, e.g. -m gui

    options = ["-rfEs", "--color=no", "-p", "no:cacheprovider"] + pytest_args
    if args.timeout and importlib.util.find_spec("pytest_timeout") is not None:
        method = "signal" if hasattr(signal, "SIGALRM") else "thread"
        options += ["--timeout=%d" % args.timeout, "--timeout-method=%s" % method]
    base = [sys.executable, "-m", "pytest"] + options

    rc1, out1 = run(base + [args.tests], "%s: first run" % args.label)
    summary = ["## %s" % args.label, "", "First run: **%s** (exit code %d)" % (result_line(out1), rc1)]
    skipped = [l.strip() for l in out1 if SKIP_LINE.match(l.strip())]
    final = rc1
    if rc1 == 0:
        summary.append("No test failed, nothing was rerun.")
    elif rc1 == 5:
        summary.append("**No tests were collected.**")
        print("::error title=%s::no tests were collected" % args.label)
    else:
        ids = failed_ids(out1) if rc1 == 1 else []
        if ids:
            summary += ["", "Failed in the first run (%d), rerun once:" % len(ids)] + bullets(ids)
            rc2, out2 = run(base + ids, "%s: rerun of %d failed test(s)" % (args.label, len(ids)))
            again = set(failed_ids(out2))
            if rc2 and not again:
                again = set(ids)       # the rerun itself broke (crash, timeout): count all of them as failed
            flaky = [i for i in ids if i not in again]
        else:
            why = ("the run did not finish normally (exit code %d)" % rc1) if rc1 != 1 else "no failure line was found"
            summary += ["", "%s: the whole suite was rerun once." % why.capitalize()]
            rc2, out2 = run(base + [args.tests], "%s: rerun of the whole suite" % args.label)
            again = set(failed_ids(out2))
            flaky = []
        final = rc2
        summary += ["", "Rerun: **%s** (exit code %d)" % (result_line(out2), rc2)]
        if flaky:
            summary += ["", "Flaky (failed once, passed on the rerun):"] + bullets(flaky)
            for i in flaky:
                print("::warning title=%s: flaky test::%s failed once and passed on the rerun" % (args.label, i))
        if rc2:
            summary += ["", "**Failed again:**"] + bullets(sorted(again)) if again else ["", "**The rerun failed.**"]
            print("::error title=%s::tests failed again on the rerun" % args.label)
        else:
            summary.append("The job passes: the failures were gone on the rerun.")
    if args.forbid_skip:
        bad = [l for l in skipped if re.search(args.forbid_skip, l)]
        if bad:
            summary += ["", "**Forbidden skips (%d)** - these tests must run on this job:" % len(bad)] + bullets(bad[:20])
            print("::error title=%s::%d test(s) were skipped that must run (%s)" % (args.label, len(bad), args.forbid_skip))
            final = final or 1
    if skipped:
        summary += ["", "<details><summary>%d skipped test group(s)</summary>" % len(skipped), "",
                    "```"] + skipped + ["```", "", "</details>"]

    text = "\n".join(summary) + "\n"
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    else:
        print("\n" + text)
    return final


if __name__ == "__main__":
    sys.exit(main())
