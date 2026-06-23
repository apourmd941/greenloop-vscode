"""Tests for fleet_model graph logic — especially cycle detection (must not hang).

Run: python3 -m unittest discover -s python/tests -p 'test_*.py'
Stdlib only (no third-party deps), matching the rest of the fleet scripts.
"""
import os
import signal
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fleet_model as fm  # noqa: E402


class _Timeout(Exception):
    pass


def _with_timeout(seconds, fn, *args, **kwargs):
    """Run fn under a SIGALRM hard cap so a regression-to-hang fails loudly
    instead of wedging the test run. POSIX only (CI + dev are macOS/Linux)."""
    def _handler(signum, frame):
        raise _Timeout(f"call did not return within {seconds}s")
    old = signal.signal(signal.SIGALRM, _handler)
    signal.alarm(seconds)
    try:
        return fn(*args, **kwargs)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def _apps(*specs):
    return fm.normalize_all([dict(s) for s in specs])


class FindCyclesTest(unittest.TestCase):
    def test_two_node_cycle_is_detected_and_terminates(self):
        apps = _apps(
            {"id": "a", "repo_path": "/a", "consumes": [{"id": "b"}]},
            {"id": "b", "repo_path": "/b", "consumes": [{"id": "a"}]},
        )
        _order, cycles = _with_timeout(5, fm.toposort, apps)
        self.assertTrue(cycles, "a 2-app cycle must be reported, not silently dropped")
        self.assertIn({"a", "b"}, [set(c) for c in cycles])

    def test_three_node_cycle_is_detected(self):
        apps = _apps(
            {"id": "a", "repo_path": "/a", "consumes": [{"id": "b"}]},
            {"id": "b", "repo_path": "/b", "consumes": [{"id": "c"}]},
            {"id": "c", "repo_path": "/c", "consumes": [{"id": "a"}]},
        )
        _order, cycles = _with_timeout(5, fm.toposort, apps)
        self.assertIn({"a", "b", "c"}, [set(c) for c in cycles])

    def test_acyclic_graph_has_no_cycles_and_orders_producers_first(self):
        apps = _apps(
            {"id": "web", "repo_path": "/web", "consumes": [{"id": "api"}]},
            {"id": "api", "repo_path": "/api"},
        )
        order, cycles = _with_timeout(5, fm.toposort, apps)
        self.assertEqual(cycles, [])
        self.assertLess(order.index("api"), order.index("web"))  # producer before consumer

    def test_cycle_plus_acyclic_tail_terminates(self):
        # a<->b cycle, plus c->a (c depends on the cycle but isn't in it)
        apps = _apps(
            {"id": "a", "repo_path": "/a", "consumes": [{"id": "b"}]},
            {"id": "b", "repo_path": "/b", "consumes": [{"id": "a"}]},
            {"id": "c", "repo_path": "/c", "consumes": [{"id": "a"}]},
        )
        _order, cycles = _with_timeout(5, fm.toposort, apps)
        self.assertIn({"a", "b"}, [set(c) for c in cycles])


class VersionSatisfiesTest(unittest.TestCase):
    def sat(self, v, r):
        return fm.version_satisfies(v, r)

    def test_caret_full(self):
        self.assertTrue(self.sat("1.5.0", "^1.2.3"))
        self.assertTrue(self.sat("1.2.3", "^1.2.3"))
        self.assertFalse(self.sat("2.0.0", "^1.2.3"))
        self.assertFalse(self.sat("1.2.2", "^1.2.3"))

    def test_caret_omitted_minor_zero_major(self):
        # ^0 means 0.x.x (<1.0.0) — the old code only matched 0.0.0
        self.assertTrue(self.sat("0.5.0", "^0"))
        self.assertFalse(self.sat("1.0.0", "^0"))
        # ^0.2 means >=0.2.0 <0.3.0
        self.assertTrue(self.sat("0.2.9", "^0.2"))
        self.assertFalse(self.sat("0.3.0", "^0.2"))
        # ^0.0.3 means exactly 0.0.3
        self.assertTrue(self.sat("0.0.3", "^0.0.3"))
        self.assertFalse(self.sat("0.0.4", "^0.0.3"))

    def test_caret_omitted_minor_nonzero_major(self):
        # ^1 means 1.x.x (<2.0.0) — the old code collapsed to 1.0.0
        self.assertTrue(self.sat("1.9.9", "^1"))
        self.assertFalse(self.sat("2.0.0", "^1"))
        # ^1.2 means >=1.2.0 <2.0.0
        self.assertTrue(self.sat("1.9.0", "^1.2"))
        self.assertFalse(self.sat("2.0.0", "^1.2"))

    def test_tilde_omitted_components(self):
        # ~1 means 1.x.x (<2.0.0) — the old code required minor==0
        self.assertTrue(self.sat("1.5.0", "~1"))
        self.assertFalse(self.sat("2.0.0", "~1"))
        # ~0 means 0.x.x (<1.0.0)
        self.assertTrue(self.sat("0.7.0", "~0"))
        self.assertFalse(self.sat("1.0.0", "~0"))

    def test_tilde_full(self):
        # ~1.2.3 means >=1.2.3 <1.3.0
        self.assertTrue(self.sat("1.2.9", "~1.2.3"))
        self.assertFalse(self.sat("1.3.0", "~1.2.3"))
        self.assertFalse(self.sat("1.2.2", "~1.2.3"))

    def test_equality_double_equals(self):
        # '==' must not be mis-parsed as '=' + a leading-'=' version (which → None)
        self.assertTrue(self.sat("1.2.3", "==1.2.3"))
        self.assertFalse(self.sat("1.2.4", "==1.2.3"))
        self.assertTrue(self.sat("1.2.3", "=1.2.3"))

    def test_comparator_conjunction_and_wildcards(self):
        self.assertTrue(self.sat("1.5.0", ">=1.0.0 <2.0.0"))
        self.assertFalse(self.sat("2.0.0", ">=1.0.0 <2.0.0"))
        self.assertTrue(self.sat("1.4.2", "1.x"))
        self.assertFalse(self.sat("2.0.0", "1.x"))

    def test_unparseable_is_none_not_false(self):
        self.assertIsNone(self.sat(None, "^1.0.0"))
        self.assertIsNone(self.sat("main-abc123", "^1.0.0"))
        self.assertTrue(self.sat("1.0.0", "*"))


if __name__ == "__main__":
    unittest.main()
