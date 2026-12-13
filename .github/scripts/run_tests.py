#!/usr/bin/env python3
"""CI test driver: run pytest, rerun only the tests that failed (once), and never stall the job.

The job fails only if a test fails again. Usage::

    python .github/scripts/run_tests.py [--label TEXT] [--tests PATH] [--timeout SECONDS]
                                        [--idle-timeout SECONDS] [--heartbeat SECONDS]
                                              [--run-timeout SECONDS] [--deadline SECONDS]
                                        [other pytest options, e.g. -m gui]

Reruns. A second pytest run executes exactly the tests that failed in the first one, in a fresh
process. (A plugin such as pytest-rerunfailures is not used: a failing unittest subTest is reported
as "SUBFAILED" while its test counts as passed, and the plugin does not rerun it.)

Hangs. Every pytest run is watched: if it prints nothing for --idle-timeout seconds, the whole
process tree is killed and the test that was running (the last "path::test" line without a result,
pytest runs with -v) is reported as hung. The same goes for a process that crashes (Tk on macOS has been seen to
die with "Bus error" / "Aborted" inside update()): the test named on the "Fatal Python error" line is the
crashed one. A hung or crashed test is rerun alone, once; the tests that had not
run yet are run in a new process, so one hang does not hide the rest. pytest-timeout (when
installed) fires first with --timeout-method=thread: it dumps the stacks of all threads and kills
the process even if the main thread is blocked inside Tk (the "signal" method cannot interrupt
that). --run-timeout limits a single pytest run and
    --deadline is the wall-clock budget of the whole driver.

Exit status: 0 if every failed test passed on the rerun, 1 otherwise (5: no tests collected).
A summary is written to $GITHUB_STEP_SUMMARY; ::warning:: / ::error:: annotations are printed.
Needs Python 3.9+ and pytest only.
"""

import argparse
import codecs
import importlib.util
import os
import re
import signal
import subprocess
import sys
import threading
import time

FAIL_LINE = re.compile(r"^(?:FAILED|ERROR|SUBFAILED|SUBFAIL)(?:\(.*?\))? (\S+?\.py(?:::\S+)?)(?: - .*)?$")
SKIP_LINE = re.compile(r"^SKIPPED \[\d+\] .*$")
RESULT_LINE = re.compile(r"^=+ (.*\b(?:passed|failed|error|errors|skipped|deselected|no tests ran).* in [\d.]+s.*?) =+$")
STATUS_LINE = re.compile(r"^(\S+\.py::\S+) (PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)\b")
SUBFAIL_LINE = re.compile(r"^(\S+\.py::\S+) SUBFAIL")
# a test that has started: the id alone on its line, or followed by text that is not a result, e.g. the
# "Fatal Python error: Bus error" that faulthandler prints on the same line when the process crashes
START_LINE = re.compile(r"^(\S+\.py::\S+)(?:\s+(?!(?:PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS|SUBFAIL)\b).*)?$")
FATAL_LINE = re.compile(r"Fatal Python error: (.+?)\s*$")
COLLECTED_ID = re.compile(r"^(\S+\.py::\S+)$")
GITHUB = bool(os.environ.get("GITHUB_ACTIONS"))
BT = chr(96)


class Result:
    def __init__(self, rc, lines, killed):
        self.rc = rc
        self.lines = lines
        self.killed = killed            # None, or why the driver killed the process
        self.statuses = {}              # test id -> last status of the test itself
        self.failed = []                # test ids that failed (any of the ways pytest shows it)
        self.inflight = None            # test that was running when the process ended abnormally
        self.fatal = None               # "Bus error", "Aborted", ...: Python's faulthandler report
        current = None
        finished = False                # the pytest result line was printed: the run ended normally
        for line in lines:
            s = line.strip()
            if RESULT_LINE.match(s):
                finished = True
                current = None          # nothing after it (warnings summary, ...) is a running test
                continue
            if finished:
                continue
            m = FATAL_LINE.search(s)
            if m and self.fatal is None:
                self.fatal = m.group(1)
            m = STATUS_LINE.match(s)
            if m:
                self.statuses[m.group(1)] = m.group(2)
                if m.group(1) == current:
                    current = None
                if m.group(2) in ("FAILED", "ERROR"):
                    self._fail(m.group(1))
                continue
            m = SUBFAIL_LINE.match(s)
            if m:
                self._fail(m.group(1))
                continue
            m = FAIL_LINE.match(s)
            if m:
                self._fail(m.group(1))
                continue
            m = START_LINE.match(s)
            if m:
                current = m.group(1)
        self.inflight = current

    def _fail(self, test_id):
        if test_id not in self.failed:
            self.failed.append(test_id)

    @property
    def why_ended(self):
        """Why the test that was running when the process ended did not finish."""
        if self.killed:
            return self.killed
        if self.fatal:
            return "the process crashed (Fatal Python error: %s)" % self.fatal
        return "the process ended while the test was running"

    @property
    def result_line(self):
        for line in reversed(self.lines):
            m = RESULT_LINE.match(line.strip())
            if m:
                return m.group(1)
        return "no pytest result line"


def kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def execute(cmd, label, idle, total, heartbeat=30):
    """Run cmd, echo its output as it comes (also an unfinished line: with -v pytest prints the id of a
    test BEFORE it runs, without a newline, so a hung test would otherwise leave no trace in the log),
    kill the process tree when it is silent for idle seconds or runs longer than total seconds, and say
    every heartbeat seconds of silence which test it is waiting for. Returns a Result."""
    print(("\n::group::%s" % label) if GITHUB else ("\n=== %s ===" % label), flush=True)
    print("$ " + " ".join(cmd), flush=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, **kwargs)
    lines = []
    state = {"last": time.time(), "partial": ""}

    def pump():
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = proc.stdout.fileno()
        buf = ""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            text = decoder.decode(chunk)
            sys.stdout.write(text)
            sys.stdout.flush()
            state["last"] = time.time()
            buf += text
            *done, buf = buf.split("\n")
            lines.extend(l.rstrip("\r") for l in done)
            state["partial"] = buf
        buf += decoder.decode(b"", final=True)
        if buf:
            lines.append(buf.rstrip("\r"))       # an unfinished last line: the test that was starting
            state["partial"] = ""

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    started = time.time()
    killed = None
    next_beat = heartbeat
    while proc.poll() is None:
        time.sleep(0.5)
        now = time.time()
        silent = now - state["last"]
        if heartbeat and silent >= next_beat:
            waiting = state["partial"].strip() or "(no test line is open)"
            print("\n[driver] %s: no output for %d s, still waiting for: %s" % (label, silent, waiting), flush=True)
            next_beat += heartbeat
        elif silent < heartbeat:
            next_beat = heartbeat
        if idle and now - state["last"] > idle:
            killed = "no output for %d s" % idle
        elif total and now - started > total:
            killed = "ran longer than %d s" % total
        if killed:
            print("\n::error::%s: killing the process tree (%s)" % (label, killed), flush=True)
            kill_tree(proc)
            break
    proc.wait()
    reader.join(15)
    if GITHUB:
        print("::endgroup::", flush=True)
    return Result(proc.returncode, lines, killed)


def collect_ids(base_options, tests):
    cmd = [sys.executable, "-m", "pytest", "--collect-only", "-q", "--color=no", "-p", "no:cacheprovider"]
    cmd += [o for o in base_options if o not in ("-v", "-rfEs")] + [tests]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    ids = [l.strip() for l in proc.stdout.splitlines() if COLLECTED_ID.match(l.strip())]
    return ids or None


def bullets(items):
    return ["- %s%s%s" % (BT, i, BT) for i in items]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--label", default=os.environ.get("CI_LABEL", "tests"))
    ap.add_argument("--tests", default="tests")
    ap.add_argument("--timeout", type=int, default=90, help="seconds per test (needs pytest-timeout; 0: off)")
    ap.add_argument("--idle-timeout", type=int, default=150, help="kill a pytest run that prints nothing for this long")
    ap.add_argument("--heartbeat", type=int, default=30, help="say which test is awaited after this many silent seconds (0: off)")
    ap.add_argument("--run-timeout", type=int, default=900, help="kill a single pytest run after this long")
    ap.add_argument("--deadline", type=int, default=1080, help="wall-clock budget of the whole driver")
    args, pytest_args = ap.parse_known_args(argv)    # everything else goes to pytest, e.g. -m gui

    options = ["-v", "-rfEs", "--color=no", "-p", "no:cacheprovider"] + pytest_args
    if args.timeout and importlib.util.find_spec("pytest_timeout") is not None:
        # "thread": dumps all stacks and kills the process even when the main thread is blocked in C code
        options += ["--timeout=%d" % args.timeout, "--timeout-method=thread"]
        # pytest's own faulthandler plugin dumps the stacks of ALL threads (without killing anything) when a
        # test runs longer than this, so the log shows where a stalled test sits well before it is killed
        options += ["-o", "faulthandler_timeout=%d" % max(10, args.timeout // 2)]
    base = [sys.executable, "-m", "pytest"] + options
    t0 = time.time()

    def run(ids, label):
        left = args.deadline - (time.time() - t0)
        if left <= 5:
            print("::error title=%s::the driver's %d s deadline is used up" % (args.label, args.deadline))
            return Result(1, [], "deadline used up")
        return execute(base + ids, label, args.idle_timeout, min(args.run_timeout, int(left)), args.heartbeat)

    first = run([args.tests], "%s: first run" % args.label)
    summary = ["## %s" % args.label, "", "First run: **%s** (exit code %d)" % (first.result_line, first.rc)]
    skipped = [l.strip() for l in first.lines if SKIP_LINE.match(l.strip())]
    final = first.rc
    hung = []

    if first.rc == 5:
        summary.append("**No tests were collected.**")
        print("::error title=%s::no tests were collected" % args.label)
    elif first.rc != 0 or first.inflight or first.killed or first.fatal:
        failed = list(first.failed)
        done = dict(first.statuses)
        res = first
        if res.inflight:
            hung.append((res.inflight, res.why_ended))
        # a hang or crash ended the run early: run the tests that never started in new processes
        guard = 0
        while (res.inflight or res.killed or res.fatal) and guard < 30:
            guard += 1
            ids = collect_ids(options, args.tests)
            if not ids:
                break
            pending = [i for i in ids if i not in done and i not in [h[0] for h in hung]]
            if not pending:
                break
            summary += ["", "The run ended early; %d test(s) had not run, running them now." % len(pending)]
            res = run(pending, "%s: remaining %d test(s)" % (args.label, len(pending)))
            done.update(res.statuses)
            for i in res.failed:
                if i not in failed:
                    failed.append(i)
            if res.inflight:
                hung.append((res.inflight, res.why_ended))
        if hung:
            summary += ["", "**Hung or crashed tests** (the process was killed or died; the test running at that moment):"]
            summary += ["- %s%s%s: %s" % (BT, i, BT, why) for i, why in hung]
            for i, why in hung:
                print("::error title=%s: hung or crashed test::%s (%s)" % (args.label, i, why))
        hung_ids = [h[0] for h in hung]
        to_rerun = [i for i in failed if i not in hung_ids]
        if not to_rerun and not hung_ids:
            # exit code != 0 but no test is named: run the whole suite once more
            summary += ["", "No failed test could be identified (exit code %d): rerunning the whole suite once." % first.rc]
            again_res = run([args.tests], "%s: rerun of the whole suite" % args.label)
            final = again_res.rc
            summary += ["", "Rerun: **%s** (exit code %d)" % (again_res.result_line, again_res.rc)]
            if final:
                print("::error title=%s::tests failed again on the rerun" % args.label)
        else:
            summary += ["", "Failed in the first run (%d), rerun once:" % (len(to_rerun) + len(hung_ids))]
            summary += bullets(to_rerun + hung_ids)
            again = []
            rc2 = 0
            if to_rerun:
                r2 = run(to_rerun, "%s: rerun of %d failed test(s)" % (args.label, len(to_rerun)))
                rc2 = rc2 or r2.rc
                summary += ["", "Rerun: **%s** (exit code %d)" % (r2.result_line, r2.rc)]
                again += r2.failed + ([r2.inflight] if r2.inflight else [])
                if r2.rc and not r2.failed and not r2.inflight:
                    again += to_rerun             # the rerun itself broke: count them all as failed
            for h in hung_ids:                    # a hung or crashed test is rerun alone
                r3 = run([h], "%s: rerun of hung or crashed test %s" % (args.label, h))
                rc2 = rc2 or r3.rc
                if r3.rc or r3.inflight or r3.killed:
                    again.append(h)
                summary += ["", "Rerun of the hung or crashed test: **%s** (exit code %d)%s" % (
                    r3.result_line, r3.rc, ", killed: " + r3.killed if r3.killed else "")]
            again = list(dict.fromkeys(again))
            flaky = [i for i in to_rerun + hung_ids if i not in again]
            final = 1 if again else 0
            if flaky:
                summary += ["", "Flaky (failed once, passed on the rerun):"] + bullets(flaky)
                for i in flaky:
                    print("::warning title=%s: flaky test::%s failed once and passed on the rerun" % (args.label, i))
            if again:
                summary += ["", "**Failed again:**"] + bullets(again)
                print("::error title=%s::tests failed again on the rerun" % args.label)
            else:
                summary.append("The job passes: the failures were gone on the rerun.")
    else:
        summary.append("No test failed, nothing was rerun.")

    if skipped:
        summary += ["", "<details><summary>%d skipped test group(s)</summary>" % len(skipped), "", BT * 3] + skipped + [BT * 3, "", "</details>"]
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
