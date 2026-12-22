import json
import tempfile
import unittest
from pathlib import Path

from helpers import write_config  # noqa: F401

from runtime_verify.config import ConfigError, _parse_invariants
from runtime_verify.invariants import evaluate, get_path, json_diff


class InvariantTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _eval(self, specs, logs=None, exit_codes=None):
        invs = _parse_invariants({"invariants": specs}, "t")
        return evaluate(invs, logs=logs or {}, exit_codes=exit_codes or {}, base_dir=self.dir)

    def _snapshot(self, name, data):
        (self.dir / name).write_text(json.dumps(data), encoding="utf-8")

    def test_log_contains_and_absent(self):
        logs = {"boot": ["ready", "WARNING something"]}
        r = self._eval(
            [
                {"name": "ready", "type": "log_contains", "pattern": "^ready$"},
                {"name": "missing", "type": "log_contains", "pattern": "never"},
                {"name": "no_exc", "type": "log_absent", "pattern": "Exception"},
                {"name": "no_warn", "type": "log_absent", "pattern": "WARNING"},
            ],
            logs,
        )
        self.assertEqual([x.result for x in r], ["pass", "fail", "pass", "fail"])

    def test_log_count(self):
        logs = {"boot": ["save", "save", "other"]}
        r = self._eval(
            [
                {"name": "two", "type": "log_count", "pattern": "save", "equals": 2},
                {"name": "too_many", "type": "log_count", "pattern": "save", "max": 1},
            ],
            logs,
        )
        self.assertEqual([x.result for x in r], ["pass", "fail"])

    def test_log_order(self):
        logs = {"boot": ["load", "register", "ready"]}
        r = self._eval(
            [
                {"name": "ordered", "type": "log_order", "patterns": ["load", "register", "ready"]},
                {"name": "reversed", "type": "log_order", "patterns": ["ready", "load"]},
            ],
            logs,
        )
        self.assertEqual([x.result for x in r], ["pass", "fail"])
        self.assertEqual(r[1].first_divergence, {"event_index": 1, "invariant": "reversed"})

    def test_exit_code(self):
        r = self._eval(
            [
                {"name": "build_ok", "type": "exit_code", "stage": "build", "equals": 0},
                {"name": "boot_ok", "type": "exit_code", "stage": "boot", "equals": 0},
            ],
            exit_codes={"build": 0, "boot": 1},
        )
        self.assertEqual([x.result for x in r], ["pass", "fail"])

    def test_state_equals(self):
        self._snapshot("server.json", {"players": {"a": {"coins": 5}}, "list": [{"x": 1}]})
        r = self._eval(
            [
                {"name": "ok", "type": "state_equals", "file": "server.json", "expected": {"players.a.coins": 5, "list[0].x": 1}},
                {"name": "bad", "type": "state_equals", "file": "server.json", "expected": {"players.a.coins": 6, "players.b": 1}},
                {"name": "missing_file", "type": "state_equals", "file": "nope.json", "expected": {"a": 1}},
            ]
        )
        self.assertEqual([x.result for x in r], ["pass", "fail", "fail"])
        self.assertEqual(r[1].diffs[1]["actual"], "<missing>")

    def test_state_sync_detects_first_divergent_tick(self):
        server = {"players": {"a": {"coins": 15}}, "ticks": [{"tick": t, "coins": t // 20} for t in range(1, 301)]}
        client_ticks = [{"tick": t, "coins": (t // 20 if t < 240 else 11)} for t in range(1, 301)]
        client = {"players": {"a": {"coins": 11}}, "ticks": client_ticks}
        self._snapshot("s.json", server)
        self._snapshot("c.json", client)
        r = self._eval([{"name": "sync", "type": "state_sync", "server": "s.json", "client": "c.json", "paths": ["players"]}])
        self.assertEqual(r[0].result, "fail")
        self.assertEqual(r[0].diffs, [{"path": "players.a.coins", "server": 15, "client": 11}])
        self.assertEqual(r[0].first_divergence["tick"], 240)

    def test_state_sync_passes_when_equal(self):
        self._snapshot("s.json", {"a": [1, 2]})
        self._snapshot("c.json", {"a": [1, 2]})
        r = self._eval([{"name": "sync", "type": "state_sync", "server": "s.json", "client": "c.json"}])
        self.assertEqual(r[0].result, "pass")

    def test_paths_and_diff_helpers(self):
        self.assertEqual(get_path({"a": [{"b": 2}]}, "a[0].b"), 2)
        self.assertEqual(json_diff({"a": 1}, {"a": 1}), [])

    def test_invalid_invariant_config_rejected(self):
        with self.assertRaises(ConfigError):
            _parse_invariants({"invariants": [{"name": "x", "type": "unknown"}]}, "t")
        with self.assertRaises(ConfigError):
            _parse_invariants({"invariants": [{"name": "x", "type": "log_contains", "pattern": "("}]}, "t")
        with self.assertRaises(ConfigError):
            _parse_invariants(
                {"invariants": [{"name": "x", "type": "log_absent", "pattern": "a"}, {"name": "x", "type": "log_absent", "pattern": "b"}]},
                "t",
            )


if __name__ == "__main__":
    unittest.main()
