# =============================================================
# NEKOVA Interpreter - per-thread execution state
# Phase 29 (step 2.5): one interpreter, many threads
# =============================================================
# The web server handles each request on its own thread, but every
# request runs on the SAME Interpreter object. Anything on that object
# that describes "where this call stack currently is" therefore has to
# belong to the thread, not to the interpreter - otherwise one request
# can read, overwrite or corrupt another request's variables.
#
# That state is:
#
#   env                 the scope code is currently running in
#   global_names        names declared `global` in the current task
#   call_depth          nested task calls (checked against MAX_CALL_DEPTH)
#   current_line        line of the statement being run (error messages)
#   sandbox_mode        "" | "strict" | "relaxed" for a `sandbox` block
#   sandbox_allow       tasks the current sandbox block may call
#   sandbox_violations  what the current sandbox block has tripped
#
# Everything else on the interpreter - the global scope, registered
# types, shapes and schemas, usage counters - is program-wide on
# purpose and stays shared.
#
# HOW IT STAYS FAST
# A normal program has one thread, and the interpreter reads `env` about
# nine times per loop iteration. Routing each read through a property
# and a thread-local made a loop-heavy program ~58% slower, so an
# Interpreter keeps these seven as PLAIN attributes until a second
# thread is about to run code on it. At that point (a route handler
# starting, or before `autonomous parallel` / `every` spawn threads)
# enter_threaded_mode() switches the instance to a subclass that makes
# them per-thread. Single-threaded programs never pay for any of this.
#
# In threaded mode the thread that was running the program (the
# "owner") keeps its state on the instance; every other thread gets its
# own, created at the global scope, in thread-local storage (which is
# cleaned up when the thread ends). A thread the interpreter starts
# itself runs code on behalf of the thread that started it, so it is
# handed a fork() of that thread's state and keeps working in the same
# scope.
# =============================================================

import threading
from operator import attrgetter
from threading import get_ident


class ExecState:
    """The parts of an interpreter that belong to ONE call stack."""

    __slots__ = ("env", "global_names", "call_depth", "current_line",
                 "sandbox_mode", "sandbox_allow", "sandbox_violations")

    def __init__(self, env):
        self.env = env
        self.global_names = set()
        self.call_depth = 0
        self.current_line = 0
        self.sandbox_mode = ""
        self.sandbox_allow = None
        self.sandbox_violations = []

    def fork(self) -> "ExecState":
        """
        State for a thread that runs code on behalf of this one.

        It works in the very same scope object (so variables are shared,
        exactly as they were when every thread shared one interpreter)
        and reports sandbox violations into the same list, but has its
        own recursion counter and `global` declarations.
        """
        child = ExecState(self.env)
        child.global_names = set(self.global_names)
        child.call_depth = self.call_depth
        child.current_line = self.current_line
        child.sandbox_mode = self.sandbox_mode
        child.sandbox_allow = self.sandbox_allow
        child.sandbox_violations = self.sandbox_violations
        return child


# interpreter attribute -> ExecState field
FIELDS = (
    ("env",                 "env"),
    ("_global_names",       "global_names"),
    ("_call_depth",         "call_depth"),
    ("_current_line",       "current_line"),
    ("_sandbox_mode",       "sandbox_mode"),
    ("_sandbox_allow",      "sandbox_allow"),
    ("_sandbox_violations", "sandbox_violations"),
)


def _per_thread(field: str) -> property:
    """
    A property for `field` of the calling thread's ExecState.

    The getter is a pure-C attribute chain (no Python frame). On a
    thread that has no state yet it raises AttributeError, which Python
    hands to PerThreadState.__getattr__ - that creates the state, so the
    common path never checks for it.

    The setter is generated with the field name written out literally:
    the interpreter writes env, the call depth and the current line
    several times per statement, and a dynamic setattr() on each write
    was a measurable share of the cost.
    """
    namespace = {}
    exec(
        "def setter(self, value):\n"
        "    try:\n"
        f"        self._tls.state.{field} = value\n"
        "    except AttributeError:\n"
        f"        self._thread_state().{field} = value\n",
        namespace,
    )
    return property(attrgetter("_tls.state." + field), namespace["setter"],
                    doc=f"{field} - belongs to the calling thread")


_FIELD_OF = dict(FIELDS)


class PerThreadState:
    """
    Mixed in ahead of an interpreter class by enter_threaded_mode(): the
    seven execution-state attributes become per-thread properties. The
    class needs `globals`, `_owner_ident`, `_owner_state` and `_tls`.
    """

    _threaded = True

    env                 = _per_thread("env")
    _global_names       = _per_thread("global_names")
    _call_depth         = _per_thread("call_depth")
    _current_line       = _per_thread("current_line")
    _sandbox_mode       = _per_thread("sandbox_mode")
    _sandbox_allow      = _per_thread("sandbox_allow")
    _sandbox_violations = _per_thread("sandbox_violations")

    def __getattr__(self, name):
        # Only reached when a normal lookup failed. For the per-thread
        # attributes that means this thread has no state yet.
        field = _FIELD_OF.get(name)
        if field is None:
            raise AttributeError(
                f"{type(self).__name__!r} object has no attribute {name!r}")
        return getattr(self._thread_state(), field)

    def _thread_state(self) -> ExecState:
        """
        The state the calling thread starts with: the owner thread keeps
        the state it already had; any other thread starts at the global
        scope.
        """
        if get_ident() == self._owner_ident:
            state = self._owner_state
        else:
            state = ExecState(self.globals)
        self._tls.state = state
        return state

    def _current_state(self) -> ExecState:
        try:
            return self._tls.state
        except AttributeError:
            return self._thread_state()

    def _capture_state(self) -> ExecState:
        """
        Snapshot of the calling thread's state, to hand to a thread this
        interpreter is about to start (see ExecState.fork).
        """
        return self._current_state().fork()

    def _adopt_state(self, state: ExecState) -> None:
        """Make `state` the calling thread's state (first thing a worker does)."""
        self._tls.state = state


_threaded_classes = {}
_upgrade_lock = threading.Lock()


def _threaded_class(cls):
    """cls with PerThreadState mixed in (created once per class)."""
    threaded = _threaded_classes.get(cls)
    if threaded is None:
        threaded = type(cls.__name__, (PerThreadState, cls), {})
        threaded.__module__ = cls.__module__
        threaded.__qualname__ = cls.__qualname__
        _threaded_classes[cls] = threaded
    return threaded


def enter_threaded_mode(interp) -> None:
    """
    Make the execution state of `interp` per-thread. Idempotent and safe
    to call from several threads at once.

    Call it BEFORE a second thread runs code on the interpreter. The
    thread that was running the program (interp._owner_ident) keeps its
    current state, so nothing it is in the middle of changes.
    """
    if interp._threaded:
        return
    with _upgrade_lock:
        if interp._threaded:
            return
        plain = interp.__dict__
        state = ExecState(plain["env"])
        for attr, field in FIELDS[1:]:
            if attr in plain:
                setattr(state, field, plain[attr])
        interp._owner_state = state
        interp._tls = threading.local()
        interp.__class__ = _threaded_class(type(interp))
        for attr, _ in FIELDS:  # the properties own these names now
            plain.pop(attr, None)