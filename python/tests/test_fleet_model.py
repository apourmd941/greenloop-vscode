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


if __name__ == "__main__":
    unittest.main()
