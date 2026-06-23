"""Tests for fleet_contracts static cross-seam checks.

Covers the audit findings: API drift must be method-aware; event-version gaps
must not silently pass; manifest-missing must be emitted for git-only repos.

Run: python3 -m unittest discover -s python/tests -p 'test_*.py'  (stdlib only)
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fleet_model as fm  # noqa: E402
import fleet_contracts as fc  # noqa: E402


def _check(*specs):
    return fc.check(fm.normalize_all([dict(s) for s in specs]))


def _kinds(findings):
    return [f["kind"] for f in findings]


class ApiMethodDriftTest(unittest.TestCase):
    PRODUCER = {"id": "api", "repo_path": "/api",
                "provides": {"version": "1.0.0", "routes": [{"method": "GET", "path": "/items"}]}}

    def test_wrong_method_same_path_is_drift(self):
        findings = _check(
            self.PRODUCER,
            {"id": "web", "repo_path": "/web",
             "consumes": [{"id": "api", "kind": "api", "surface": "POST /items"}]},
        )
        self.assertIn("contract-drift", _kinds(findings),
                      "POST /items against a GET-only producer must be flagged")

    def test_matching_method_is_clean(self):
        findings = _check(
            self.PRODUCER,
            {"id": "web", "repo_path": "/web",
             "consumes": [{"id": "api", "kind": "api", "surface": "GET /items"}]},
        )
        self.assertNotIn("contract-drift", _kinds(findings))

    def test_methodless_surface_still_matches_any_method(self):
        # backward compatibility: a consumer that declares only a path must keep matching
        findings = _check(
            self.PRODUCER,
            {"id": "web", "repo_path": "/web",
             "consumes": [{"id": "api", "kind": "api", "surface": "/items"}]},
        )
        self.assertNotIn("contract-drift", _kinds(findings))


class EventVersionGapTest(unittest.TestCase):
    def _sub(self):
        return {"id": "sub", "repo_path": "/sub",
                "consumes_events": [{"from": "pub", "topic": "order.created", "range": "^2.0.0"}]}

    def test_publisher_topic_without_version_is_flagged_unverifiable(self):
        # app-level version satisfies the range, so only the event-version gap remains
        findings = _check(
            {"id": "pub", "repo_path": "/pub",
             "provides": {"version": "2.5.0", "events": [{"topic": "order.created"}]}},
            self._sub(),
        )
        self.assertIn("event-version-unverifiable", _kinds(findings),
                      "a subscriber version pin against a versionless topic must not silently pass")

    def test_satisfying_event_version_is_clean(self):
        findings = _check(
            {"id": "pub", "repo_path": "/pub",
             "provides": {"version": "2.5.0", "events": [{"topic": "order.created", "version": "2.1.0"}]}},
            self._sub(),
        )
        self.assertNotIn("event-version-unverifiable", _kinds(findings))
        self.assertNotIn("event-schema", _kinds(findings))

    def test_incompatible_event_version_is_schema_finding(self):
        findings = _check(
            {"id": "pub", "repo_path": "/pub",
             "provides": {"version": "2.5.0", "events": [{"topic": "order.created", "version": "1.0.0"}]}},
            self._sub(),
        )
        self.assertIn("event-schema", _kinds(findings))


class ManifestMissingTest(unittest.TestCase):
    def test_git_only_repo_without_manifest_is_flagged(self):
        with tempfile.TemporaryDirectory() as d:  # exists on disk, but has no selran-app.json
            findings = _check({"id": "ghost", "repo_path": d, "source": "git"})
            self.assertIn("manifest-missing", _kinds(findings))


if __name__ == "__main__":
    unittest.main()
