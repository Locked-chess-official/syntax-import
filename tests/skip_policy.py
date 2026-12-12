"""Which skips are acceptable in CI.

With SYNTAX_IMPORT_STRICT_SKIPS=1 (set by .github/workflows/tests.yml) tests/conftest.py turns every
skip that is not allowed here into a failure. Skips that mean "this environment is broken"
(Tk / tkinter / idlelib missing, no display, ...) must never hide a test in CI.
"""

import re
import sys

ENV_VAR = "SYNTAX_IMPORT_STRICT_SKIPS"

# (reason regex, condition under which the skip is legitimate, explanation)
ALLOWED = [
    (re.compile(r"no colored tracebacks before 3\.13"), lambda: sys.version_info < (3, 13),
     "the feature does not exist before Python 3.13"),
    (re.compile(r"screen \d+x\d+ is too small for the whole toolbar"), lambda: not sys.platform.startswith("linux"),
     "Windows/macOS runners have a fixed 1024x768 screen; Linux (Xvfb 1920x1080) must run the test"),
]


def reason_of(longrepr):
    """The skip reason from the ``longrepr`` of a skipped report: (path, lineno, 'Skipped: reason')."""
    text = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
    return text[len("Skipped: "):] if text.startswith("Skipped: ") else text


def is_allowed(reason):
    """(allowed, why) for a skip reason."""
    for pattern, condition, why in ALLOWED:
        if pattern.search(reason):
            if condition():
                return True, why
            return False, "this skip is only allowed when: " + why
    return False, "not on the list of allowed skips (tests/skip_policy.py)"
