"""
Phase 29 (step 2.5) - one interpreter, many threads

The Flask server handles every request on its own thread, but all of
them used to share ONE interpreter - including the pointer to the
"current scope". Under concurrent load a request could read another
request's local variables, and the pointer was left corrupted for good.
The state that belongs to a call stack (scope, recursion depth,
sandbox mode, ...) is now per-thread.

Covers:
  - concurrent requests do not see each other        (TestConcurrentRequests)
  - the per-thread attributes themselves             (TestPerThreadState)
  - threads the interpreter starts keep working      (TestThreadsTheInterpreterStarts)
  - routes and `every` run where they were declared  (TestScopeIsWhereYouDeclaredIt)
  - generators' producer threads                     (TestGeneratorsAreThreadSafe)
  - shared dicts copied/serialized mid-write         (TestSharedContainersSurviveConcurrentWrites)
  - the ai_usage() running total                     (TestUsageCounterIsLocked)
"""
import io
import os
import sys
import textwrap
import threading
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from nekova.lexer.lexer import Lexer
from nekova.parser.parser import Parser
from nekova.interpreter.interpreter import Interpreter
from nekova.interpreter.environment import Environment
from nekova.web import web_module as wm


def _parse(src):
    return Parser(Lexer(textwrap.dedent(src)).tokenize()).parse()


def _run(src):
    """Run a program, return (printed lines without progress chatter, error)."""
    it = Interpreter()
    buf, old = io.StringIO(), sys.stdout
    sys.stdout = buf
    err = None
    try:
        it.run(_parse(src))
    except Exception as e:
        err = type(e).__name__
    finally:
        sys.stdout = old
    lines = [l for l in buf.getvalue().splitlines()
             if not l.startswith(("\u26a1", "\u2713"))]  # progress chatter
    return lines, err


class _App:
    """A NEKOVA program served by the real Flask app's test client."""

    def __init__(self, source):
        wm._server = None
        self.interp = Interpreter()
        self.interp.run(_parse(source))
        self.flask = wm._server
        self.flask._setup_flask()
        self.app = self.flask._app

    def hammer(self, jobs, per_thread):
        """
        `jobs` is a list of (path, headers, check). One thread per job
        hits its path `per_thread` times; every response body must
        satisfy check(body). Returns (total, list of bad bodies).
        """
        bad, total = [], [0]
        lock = threading.Lock()
        # make the interpreter switch threads ~1000x more often than
        # normal, so a race that is rare in production shows up here
        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-5)

        def work(path, headers, check):
            client = self.app.test_client()
            for _ in range(per_thread):
                body = client.get(path, headers=headers).get_data(as_text=True)
                with lock:
                    total[0] += 1
                    if not check(body):
                        bad.append((path, body[:60]))

        threads = [threading.Thread(target=work, args=j) for j in jobs]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            sys.setswitchinterval(old_interval)
        return total[0], bad


class _WebCase(unittest.TestCase):
    def tearDown(self):
        wm._server = None


# ── concurrent requests ──────────────────────────────────────

class TestConcurrentRequests(_WebCase):

    TWO_USERS = '''
        route GET "/alice":
            let who = "alice"
            let n = 0
            for i in range(400):
                let n = n + 1
            return text(who)

        route GET "/bob":
            let who = "bob"
            let n = 0
            for i in range(400):
                let n = n + 1
            return text(who)
    '''

    def test_sequential_requests_are_correct(self):
        # the control: one request at a time has always worked
        app = _App(self.TWO_USERS)
        client = app.app.test_client()
        bad = []
        for _ in range(30):
            for path, want in (("/alice", "alice"), ("/bob", "bob")):
                body = client.get(path).get_data(as_text=True)
                if body != want:
                    bad.append((path, body))
        self.assertEqual(bad, [])

    def test_the_same_variable_name_never_crosses_requests(self):
        app = _App(self.TWO_USERS)
        jobs = [("/alice", None, lambda b: b == "alice"),
                ("/bob", None, lambda b: b == "bob")] * 4
        total, bad = app.hammer(jobs, 40)
        self.assertEqual(total, 320)
        self.assertEqual(bad, [], "%d of %d requests got another "
                         "request's value" % (len(bad), total))

    def test_a_route_cannot_read_another_routes_locals(self):
        app = _App('''
            route GET "/a":
                let only_in_a = "A-LOCAL"
                let n = 0
                for i in range(300):
                    let n = n + 1
                return text(only_in_a)

            route GET "/b":
                let n = 0
                for i in range(300):
                    let n = n + 1
                return text(only_in_a)
        ''')
        jobs = [("/a", None, lambda b: b == "A-LOCAL"),
                ("/b", None, lambda b: "A-LOCAL" not in b)] * 4
        total, bad = app.hammer(jobs, 40)
        self.assertEqual(bad, [], "%d of %d requests saw a variable that "
                         "belongs to another request" % (len(bad), total))

    def test_the_shared_scope_is_never_left_pointing_at_a_request(self):
        app = _App(self.TWO_USERS)
        app.hammer([("/alice", None, lambda b: True),
                    ("/bob", None, lambda b: True)] * 4, 30)
        self.assertIs(app.interp.env, app.interp.globals)

    def test_middleware_context_never_crosses_requests(self):
        app = _App('''
            task identify(request):
                request.set_context("who", request.get_header("x-who"))

            route GET "/me" with identify:
                let n = 0
                for i in range(300):
                    let n = n + 1
                return text(request.context["who"])
        ''')
        jobs = [("/me", {"X-Who": "user-%d" % i},
                 (lambda i: lambda b: b == "user-%d" % i)(i))
                for i in range(8)]
        total, bad = app.hammer(jobs, 30)
        self.assertEqual(bad, [], "%d of %d responses carried another "
                         "user's identity" % (len(bad), total))

    def test_recursion_depth_is_counted_per_request(self):
        # 8 requests x 300 nested calls: summed, that is over the
        # 500-call limit, so a shared counter makes healthy requests fail
        app = _App('''
            task down(n):
                if n == 0:
                    return 0
                return 1 + down(n - 1)

            route GET "/deep":
                return text(down(300))
        ''')
        jobs = [("/deep", None, lambda b: b == "300")] * 8
        total, bad = app.hammer(jobs, 12)
        self.assertEqual(bad, [], "%d of %d requests failed: %r"
                         % (len(bad), total, bad[:1]))


# ── the per-thread attributes ────────────────────────────────

STATE_ATTRS = ("env", "_global_names", "_call_depth", "_current_line",
               "_sandbox_mode", "_sandbox_allow", "_sandbox_violations")


class TestPerThreadState(unittest.TestCase):
    """
    An interpreter keeps plain attributes (fast) until a second thread
    is about to run code on it; _enter_threaded_mode() then makes the
    state per-thread. The web server, `autonomous parallel` and `every`
    all do that before they involve another thread.
    """

    def _in_thread(self, fn):
        box = {}

        def run():
            box["value"] = fn()

        t = threading.Thread(target=run)
        t.start()
        t.join()
        return box["value"]

    # -- single-threaded programs pay nothing --

    def test_single_threaded_programs_keep_plain_attributes(self):
        it = Interpreter()
        it.run(_parse("let x = 1\nshow x\n"))
        self.assertIs(type(it), Interpreter)
        self.assertFalse(it._threaded)
        for attr in STATE_ATTRS:
            self.assertNotIsInstance(Interpreter.__dict__.get(attr), property,
                                     attr + " must stay a plain attribute")
            self.assertIn(attr, vars(it), attr)

    # -- once threaded --

    def test_attributes_do_not_leak_between_threads(self):
        # (attribute, a value for this thread, a different value for another)
        cases = [
            ("env",                 lambda it: Environment(parent=it.globals),
                                    lambda it: Environment(parent=it.globals)),
            ("_global_names",       lambda it: {"x"},                 lambda it: {"y"}),
            ("_call_depth",         lambda it: 7,                     lambda it: 8),
            ("_current_line",       lambda it: 42,                    lambda it: 43),
            ("_sandbox_mode",       lambda it: "strict",              lambda it: "relaxed"),
            ("_sandbox_allow",      lambda it: ["a"],                 lambda it: ["b"]),
            ("_sandbox_violations", lambda it: [{"operation": "x"}],  lambda it: [{"operation": "y"}]),
        ]
        problems = []
        for attr, make_mine, make_other in cases:
            it = Interpreter()
            it._enter_threaded_mode()
            default = getattr(Interpreter(), attr)
            mine = make_mine(it)
            setattr(it, attr, mine)

            # a new thread starts from the default, not from my value ...
            seen = self._in_thread(lambda a=attr: getattr(it, a))
            fresh = (seen is it.globals) if attr == "env" else (seen == default)
            if not fresh:
                problems.append("%s: a new thread saw %r, not the default"
                                % (attr, seen))

            # ... and what another thread sets never reaches me
            other = make_other(it)
            self._in_thread(lambda a=attr, o=other: setattr(it, a, o))
            if getattr(it, attr) is not mine:
                problems.append("%s: another thread's assignment reached "
                                "this thread" % attr)
        self.assertEqual(problems, [])

    def test_a_new_thread_starts_at_globals_even_inside_a_scope(self):
        it = Interpreter()
        it._enter_threaded_mode()
        it.env = Environment(parent=it.globals)
        self.assertIs(self._in_thread(lambda: it.env), it.globals)

    def test_the_main_thread_behaves_the_same_before_and_after(self):
        for threaded in (False, True):
            it = Interpreter()
            if threaded:
                it._enter_threaded_mode()
            self.assertIs(it.env, it.globals)
            scope = Environment(parent=it.globals)
            it.env = scope
            self.assertIs(it.env, scope)
            it._call_depth += 3
            self.assertEqual(it._call_depth, 3)

    def test_entering_threaded_mode_keeps_what_the_thread_is_doing(self):
        it = Interpreter()
        scope = Environment(parent=it.globals)
        it.env = scope
        it._call_depth = 4
        it._global_names = {"counter"}
        it._sandbox_mode = "strict"
        it._enter_threaded_mode()
        self.assertIs(it.env, scope)
        self.assertEqual(it._call_depth, 4)
        self.assertEqual(it._global_names, {"counter"})
        self.assertEqual(it._sandbox_mode, "strict")

    def test_the_switch_can_happen_on_another_thread(self):
        # this is the web server: the main thread is inside the program
        # (blocked in `serve`) and the FIRST REQUEST flips the switch
        it = Interpreter()
        scope = Environment(parent=it.globals)
        it.env = scope
        it._call_depth = 2
        self._in_thread(it._enter_threaded_mode)
        self.assertTrue(it._threaded)
        self.assertIs(it.env, scope)            # the owner is undisturbed
        self.assertEqual(it._call_depth, 2)
        self.assertIs(self._in_thread(lambda: it.env), it.globals)

    def test_switching_from_many_threads_at_once_is_safe(self):
        it = Interpreter()
        scope = Environment(parent=it.globals)
        it.env = scope
        barrier = threading.Barrier(16)
        classes = []

        def go():
            barrier.wait()
            it._enter_threaded_mode()
            classes.append(type(it))

        threads = [threading.Thread(target=go) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(classes)), 1)
        self.assertTrue(it._threaded)
        self.assertIs(it.env, scope)

    def test_entering_twice_changes_nothing(self):
        it = Interpreter()
        it._enter_threaded_mode()
        cls = type(it)
        it.env = Environment(parent=it.globals)
        scope = it.env
        it._enter_threaded_mode()
        self.assertIs(type(it), cls)
        self.assertIs(it.env, scope)

    def test_the_interpreter_is_still_an_interpreter(self):
        it = Interpreter()
        it._enter_threaded_mode()
        self.assertIsInstance(it, Interpreter)
        self.assertEqual(type(it).__name__, "Interpreter")

    def test_subclasses_survive_the_switch(self):
        class Special(Interpreter):
            def hello(self):
                return "special"

        it = Special()
        it._enter_threaded_mode()
        self.assertIsInstance(it, Special)
        self.assertEqual(it.hello(), "special")

    def test_state_belongs_to_the_interpreter_not_the_module(self):
        a, b = Interpreter(), Interpreter()
        a._enter_threaded_mode()
        b._enter_threaded_mode()
        a.env = Environment(parent=a.globals)
        a._call_depth = 5
        self.assertIs(b.env, b.globals)
        self.assertEqual(b._call_depth, 0)

    def test_variables_defined_by_one_thread_are_not_visible_to_another(self):
        it = Interpreter()
        it._enter_threaded_mode()
        it.env = Environment(parent=it.globals)
        it.env.set("mine", 1)

        def probe():
            try:
                it.env.get("mine")
                return "visible"
            except Exception:
                return "not visible"

        self.assertEqual(self._in_thread(probe), "not visible")

    # -- who flips the switch --

    def test_the_first_request_flips_the_switch(self):
        app = _App('''
            route GET "/x":
                return text("ok")
        ''')
        self.assertFalse(app.interp._threaded)
        app.app.test_client().get("/x")
        self.assertTrue(app.interp._threaded)
        wm._server = None

    def test_a_middleware_task_also_runs_in_threaded_mode(self):
        app = _App('''
            task gate(request):
                return respond(401, "no")

            route GET "/x" with gate:
                return text("ok")
        ''')
        app.app.test_client().get("/x")
        self.assertTrue(app.interp._threaded)
        wm._server = None

    def test_autonomous_parallel_flips_the_switch(self):
        it = Interpreter()
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            it.run(_parse("let r = autonomous parallel:\n    let a = 1\n"))
        finally:
            sys.stdout = old
        self.assertTrue(it._threaded)


# ── threads the interpreter starts itself ────────────────────

class TestThreadsTheInterpreterStarts(_WebCase):
    """
    `autonomous parallel:` and generators run NEKOVA code on threads
    the interpreter creates. They must keep behaving exactly as they
    did - these tests passed before the change and must keep passing.
    """

    def test_parallel_workers_see_enclosing_locals(self):
        lines, err = _run('''
            task f():
                let base = 10
                let r = autonomous parallel:
                    let a = base + 1
                    let b = base * 2
                show a
                show b
                show r
            f()
        ''')
        self.assertIsNone(err)
        self.assertEqual(lines, ["11", "20", "[11, 20]"])

    def test_parallel_at_top_level(self):
        lines, err = _run('''
            let base = 10
            let r = autonomous parallel:
                let a = base + 1
                let b = base * 2
            show a
            show b
            show r
        ''')
        self.assertIsNone(err)
        self.assertEqual(lines, ["11", "20", "[11, 20]"])

    def test_parallel_workers_still_report_their_errors(self):
        lines, err = _run('''
            let r = autonomous parallel:
                let a = no_such_name
                let b = 2
            show r
        ''')
        self.assertIsNone(err)
        self.assertTrue(any("parallel error" in l for l in lines), lines)

    def test_parallel_inside_a_route_sees_the_routes_locals(self):
        app = _App('''
            route GET "/p":
                let base = 10
                let r = autonomous parallel:
                    let a = base + 1
                    let b = base * 2
                return json(r)
        ''')
        resp = app.app.test_client().get("/p")
        self.assertEqual(resp.get_json(), [11, 20])

    def test_generators_keep_their_own_scope(self):
        lines, err = _run('''
            task count(n):
                let i = 0
                while i < n:
                    yield i
                    let i = i + 1

            let x = 100
            for v in count(3):
                show v
            show x
        ''')
        self.assertIsNone(err)
        self.assertEqual(lines, ["0", "1", "2", "100"])


# ── scope is lexical, not "whatever the main thread is in" ───

class TestScopeIsWhereYouDeclaredIt(_WebCase):
    """
    Routes and `every` loops used to run in whatever scope the main
    thread happened to be in when they fired - so a route declared in a
    task lost that task's variables as soon as the task returned.
    They now run in the scope they were declared in.
    """

    def test_a_route_declared_inside_a_task_keeps_its_closure(self):
        app = _App('''
            task setup(greeting):
                route GET "/g":
                    return text(greeting + "!")

            setup("hello")
        ''')
        self.assertEqual(
            app.app.test_client().get("/g").get_data(as_text=True), "hello!")

    def test_every_runs_in_the_scope_it_was_started_from(self):
        it = Interpreter()
        it.run(_parse('''
            let seen = []
            task start():
                let tag = "local-tag"
                every 20ms:
                    seen.append(tag)
                    if len(seen) >= 3:
                        break
            start()
        '''))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if len(it.globals.get("seen")) >= 3:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(len(it.globals.get("seen")), 3)
        self.assertEqual(set(it.globals.get("seen")), {"local-tag"})


# ── generators: a producer thread per generator ──────────────

def _finishes(fn, seconds=20):
    """
    Run fn() on a daemon thread. Returns (finished, result). A generator
    bug used to show up as a program that never ends; this turns that
    into a failed assertion instead of a hung test run.
    """
    box = {}

    def target():
        box["result"] = fn()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(seconds)
    return (not t.is_alive()), box.get("result")


COUNT_TASK = '''
    task count(n):
        let i = 0
        while i < n:
            yield i
            let i = i + 1
'''


def _gen(src):
    """COUNT_TASK followed by `src`, each dedented on its own."""
    return textwrap.dedent(COUNT_TASK) + textwrap.dedent(src)


class TestGeneratorsAreThreadSafe(_WebCase):
    """
    A generator runs its body on a producer thread, one value ahead of
    the loop that consumes it. That thread used to share the
    interpreter's scope pointer with the consumer and swap
    `_exec_YieldStatement` on the shared instance - so two generators
    alive at once (a generator loop inside a generator loop, or two
    requests each iterating one) stole each other's values and the
    program never finished.
    """

    def test_a_generator_loop_inside_a_generator_loop(self):
        finished, out = _finishes(lambda: _run(_gen('''
            let out = []
            for a in count(4):
                for b in count(3):
                    out.append(a * 10 + b)
            show out
        ''')))
        self.assertTrue(finished, "two live generators deadlocked")
        lines, err = out
        self.assertIsNone(err)
        self.assertEqual(lines, ["[0, 1, 2, 10, 11, 12, 20, 21, 22, 30, 31, 32]"])

    def test_generators_one_after_another(self):
        # The dispatch cache used to keep the FIRST generator's patched
        # yield handler for the life of the interpreter, so the second
        # generator in a program delivered its values to a dead queue
        # and the loop waited forever.
        finished, out = _finishes(lambda: _run(_gen('''
            let a = []
            for v in count(3):
                a.append(v)
            let b = []
            for v in count(4):
                b.append(v)
            show a
            show b
        ''')))
        self.assertTrue(finished, "the second generator never finished")
        lines, err = out
        self.assertIsNone(err)
        self.assertEqual(lines, ["[0, 1, 2]", "[0, 1, 2, 3]"])

    def test_a_generator_that_consumes_another_generator(self):
        finished, out = _finishes(lambda: _run(_gen('''
            task doubled(n):
                for v in count(n):
                    yield v * 2

            let out = []
            for d in doubled(5):
                out.append(d)
            show out
        ''')))
        self.assertTrue(finished, "a generator feeding a generator deadlocked")
        lines, err = out
        self.assertIsNone(err)
        self.assertEqual(lines, ["[0, 2, 4, 6, 8]"])

    def test_yield_is_never_patched_onto_the_interpreter(self):
        it = Interpreter()
        seen = []
        it.globals.set("probe", lambda: seen.append(
            "_exec_YieldStatement" in it.__dict__))
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            it.run(_parse(_gen('''
                for v in count(4):
                    probe()
            ''')))
        finally:
            sys.stdout = old
        self.assertEqual(seen, [False] * 4,
                         "the interpreter instance was patched while a "
                         "generator was producing")
        self.assertNotIn("_exec_YieldStatement", it.__dict__)

    def test_a_generator_puts_the_interpreter_in_threaded_mode(self):
        it = Interpreter()
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            it.run(_parse(_gen("for v in count(2):\n    let x = v\n")))
        finally:
            sys.stdout = old
        self.assertTrue(it._threaded)

    def test_generator_locals_stay_out_of_the_consumers_scope(self):
        lines, err = _run(_gen('''
            let total = 0
            for v in count(60):
                let mine = v
                let total = total + v
            show total
            show mine
            task probe():
                return secret
            let secret = "consumer"
            show probe()
        '''))
        self.assertIsNone(err)
        self.assertEqual(lines, ["1770", "59", "consumer"])

    def test_a_generator_reads_the_scope_it_was_defined_in(self):
        lines, err = _run('''
            let step = 5
            task walk(n):
                let i = 0
                while i < n:
                    yield i * step
                    let i = i + 1

            let out = []
            for v in walk(4):
                out.append(v)
            show out
        ''')
        self.assertIsNone(err)
        self.assertEqual(lines, ["[0, 5, 10, 15]"])

    def test_the_global_scope_is_never_left_pointing_at_a_generator(self):
        it = Interpreter()
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            it.run(_parse(_gen("for v in count(5):\n    let x = v\n")))
        finally:
            sys.stdout = old
        self.assertIs(it.env, it.globals)

    def test_concurrent_requests_each_iterate_their_own_generator(self):
        app = _App(_gen('''
            task numbers(base, n):
                for v in count(n):
                    yield base + v

            route GET "/seq":
                let base = int(request.get_header("x-base"))
                let out = ""
                for v in numbers(base, 6):
                    let out = out + str(v) + ","
                return text(out)
        '''))

        def expect(base):
            want = "".join("%d," % (base + i) for i in range(6))
            return lambda body: body == want

        jobs = [("/seq", {"X-Base": str(b)}, expect(b))
                for b in (100, 200, 300, 400, 500, 600, 700, 800)]
        finished, out = _finishes(lambda: app.hammer(jobs, 15), seconds=60)
        self.assertTrue(finished,
                        "concurrent generators deadlocked the server")
        total, bad = out
        self.assertEqual(total, 120)
        self.assertEqual(bad, [], "%d of %d responses contained another "
                         "request's generator values" % (len(bad), total))
        self.assertIs(app.interp.env, app.interp.globals)


# ── shared containers and the usage counter ──────────────────

RACE = "dictionary changed size during iteration"


class _FlakyDict(dict):
    """A dict that fails the way a live dict does when another thread
    inserts into it mid-iteration: the first `fail_times` times it is
    walked it raises, then it behaves."""

    def __init__(self, data, fail_times):
        super().__init__(data)
        self.fail_times = fail_times
        self.walks = 0

    def items(self):
        self.walks += 1
        if self.walks <= self.fail_times:
            raise RuntimeError(RACE)
        return super().items()

    def __deepcopy__(self, memo):
        self.walks += 1
        if self.walks <= self.fail_times:
            raise RuntimeError(RACE)
        return _FlakyDict(dict(self), 0)


class TestSharedContainersSurviveConcurrentWrites(_WebCase):
    """
    `let c = cache` deep-copies, and json(cache) walks the dict, while
    other requests insert into `cache`. Python raises "dictionary
    changed size during iteration" if the dict changes mid-walk, which
    used to surface as a 500 on a perfectly healthy request.
    """

    def test_a_copy_retries_when_the_value_changes_underneath_it(self):
        from nekova.interpreter.shared_state import copy_shared
        d = _FlakyDict({"a": 1, "b": [1, 2]}, fail_times=3)
        out = copy_shared(d)
        self.assertEqual(dict(out), {"a": 1, "b": [1, 2]})
        self.assertEqual(d.walks, 4)

    def test_only_the_mutation_race_is_retried(self):
        from nekova.interpreter.shared_state import retry_on_race
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("something else entirely")

        with self.assertRaises(RuntimeError):
            retry_on_race(boom)
        self.assertEqual(len(calls), 1)

    def test_a_value_that_never_settles_gives_a_clear_error(self):
        from nekova.interpreter.shared_state import copy_shared
        from nekova.interpreter.exceptions import NEKOVARuntimeError
        d = _FlakyDict({"a": 1}, fail_times=10 ** 6)
        with self.assertRaises(NEKOVARuntimeError) as cm:
            copy_shared(d)
        self.assertIn("kept changing", str(cm.exception))

    def test_json_response_retries_a_dict_that_changes_mid_walk(self):
        import json
        from nekova.web.response import json_response
        d = _FlakyDict({"a": 1, "b": 2}, fail_times=2)
        resp = json_response(d)
        self.assertEqual(json.loads(resp.body), {"a": 1, "b": 2})

    def test_assignment_copies_a_dict_that_changes_mid_copy(self):
        it = Interpreter()
        it.globals.set("shared", _FlakyDict({"x": 1}, fail_times=2))
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            it.run(_parse("let c = shared\nshow c"))
        finally:
            sys.stdout = old
        self.assertIn("x", buf.getvalue())

    def test_requests_copy_and_serve_a_dict_other_requests_write_to(self):
        app = _App('''
            let cache = {}
            let seq = 0
            route GET "/write":
                seq = seq + 1
                cache["k" + str(seq)] = seq
                return text("ok")
            route GET "/copy":
                let c = cache
                return text("ok")
            route GET "/json":
                return json(cache)
        ''')
        warm = app.app.test_client()
        for _ in range(400):
            warm.get("/write")
        ok = lambda body: body == "ok"
        healthy = lambda body: '"error"' not in body
        jobs = ([("/write", {}, ok)] * 4 + [("/copy", {}, ok)] * 3
                + [("/json", {}, healthy)] * 3)
        finished, out = _finishes(lambda: app.hammer(jobs, 80), seconds=90)
        self.assertTrue(finished)
        total, bad = out
        self.assertEqual(total, 800)
        self.assertEqual(bad, [], "requests failed while others wrote to "
                         "the same dict: %r" % (bad[:1],))


class TestUsageCounterIsLocked(_WebCase):
    """ai_usage() reports calls and tokens together; they are updated
    one after the other, so a reader in between saw a torn pair."""

    def test_a_reader_never_sees_calls_and_tokens_out_of_step(self):
        import time
        it = Interpreter()

        class Slow(dict):          # opens a window between the two updates
            def __setitem__(self, k, v):
                super().__setitem__(k, v)
                time.sleep(0)

        it._ai_usage = Slow(calls=0, tokens=0)
        per_call = it._estimate_tokens("x" * 40) + it._estimate_tokens("y" * 40)
        torn, crashed, stop = [], [], threading.Event()
        ai_usage = it.globals.get("ai_usage")   # the language-level reader

        def reader():
            try:
                while not stop.is_set():
                    s = ai_usage()
                    if s["tokens"] != s["calls"] * per_call:
                        torn.append(s)
            except Exception as e:           # never let a thread die silently
                crashed.append(repr(e))

        def writer():
            for _ in range(300):
                it._track_ai_usage("x" * 40, "y" * 40)

        old = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            r = threading.Thread(target=reader)
            ws = [threading.Thread(target=writer) for _ in range(4)]
            r.start()
            for w in ws:
                w.start()
            for w in ws:
                w.join()
            stop.set()
            r.join()
        finally:
            sys.setswitchinterval(old)
        self.assertEqual(crashed, [])
        self.assertEqual(torn[:1], [], "a reader saw a half-updated total")
        self.assertEqual(it._ai_usage["calls"], 1200)
        self.assertEqual(it._ai_usage["tokens"], 1200 * per_call)

    def test_ai_usage_builtin_returns_a_consistent_copy(self):
        lines, err = _run('''
            let r = think "hello"
            let u = ai_usage()
            show u["calls"]
        ''')
        self.assertIsNone(err)
        self.assertEqual(lines[-1], "1")


if __name__ == "__main__":
    unittest.main()