# =============================================================
# NEKOVA Interpreter — Helpers for state that threads share
# =============================================================
# Global variables belong to the whole program, so every request
# thread can read and write them. Python lets a thread read or write
# a dict safely, but walking one (deepcopy, json.dumps) raises
# "dictionary changed size during iteration" if another thread
# inserts into it halfway through.
#
# The walk only reads, so the fix is to do it again. That needs no
# lock, writers are never held up, and a program that never has two
# threads touch the same dict never takes the retry path.
# =============================================================

import copy
import time

from nekova.interpreter.exceptions import NEKOVARuntimeError

# What CPython says when a container changes under a walk.
_RACE_MARKERS = (
    "changed size during iteration",
    "keys changed during iteration",
)

# Each retry yields the thread first, so the writer that interrupted
# us can finish. A writer that never stops is not going to settle.
_ATTEMPTS = 50


def _is_race(error: RuntimeError) -> bool:
    message = str(error)
    return any(marker in message for marker in _RACE_MARKERS)


def retry_on_race(fn, *args, **kwargs):
    """
    Call fn(*args, **kwargs), repeating it if a container it was walking
    changed size under it. Any other error passes through untouched.
    """
    for _ in range(_ATTEMPTS):
        try:
            return fn(*args, **kwargs)
        except RuntimeError as error:
            if not _is_race(error):
                raise
            time.sleep(0)   # let the writer finish
    raise NEKOVARuntimeError(
        "A shared value kept changing while it was being read.\n"
        "  Another request is writing to it faster than it can be copied.\n"
        "  Copy it less often, or split the work so one request owns it."
    )


def copy_shared(value):
    """copy.deepcopy that survives another thread writing to the value."""
    return retry_on_race(copy.deepcopy, value)