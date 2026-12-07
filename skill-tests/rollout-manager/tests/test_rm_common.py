import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import fakes
import rm_common


class RmCommonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)

    def test_write_json_atomic_retries_permission_error(self):
        path = self.dir / "s.json"
        path.write_text('{"old": 1}', encoding="utf-8")
        real_replace = os.replace
        failures = [PermissionError("locked"), PermissionError("locked")]

        def flaky(src, dst):
            if failures:
                raise failures.pop(0)
            real_replace(src, dst)

        sleeps = []
        with mock.patch.object(rm_common.os, "replace", side_effect=flaky):
            rm_common.write_json_atomic(path, {"new": 2}, sleep=sleeps.append)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"new": 2})
        self.assertEqual(len(sleeps), 2)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["s.json"])

    def test_write_json_atomic_gives_up_and_keeps_old_file(self):
        path = self.dir / "s.json"
        path.write_text('{"old": 1}', encoding="utf-8")
        with mock.patch.object(rm_common.os, "replace", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                rm_common.write_json_atomic(path, {"new": 2}, sleep=lambda s: None)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"old": 1})
        self.assertEqual([p.name for p in self.dir.iterdir()], ["s.json"])

    def test_load_doc_rejects_unknown_schema(self):
        path = self.dir / "config.json"
        path.write_text('{"schema_version": 2}', encoding="utf-8")
        with self.assertRaises(rm_common.UsageError):
            rm_common.load_doc(path, "config")
        path.write_text('{"schema_version": 1, "a": 1}', encoding="utf-8")
        self.assertEqual(rm_common.load_doc(path, "config")["a"], 1)

    def test_load_doc_missing_file_is_usage_error(self):
        with self.assertRaises(rm_common.UsageError):
            rm_common.load_doc(self.dir / "nope.json", "state")

    def test_parse_window(self):
        self.assertEqual(rm_common.parse_window("04:00-06:00"), (240, 360))
        with self.assertRaises(rm_common.UsageError):
            rm_common.parse_window("23:00-01:00")
        with self.assertRaises(rm_common.UsageError):
            rm_common.parse_window("4am-6am")

    def test_cadence_hours_bands(self):
        config = fakes.example_config()
        self.assertEqual([rm_common.cadence_hours(config, p) for p in (0, 1, 10, 50, 100)],
                         [1, 1, 2, 6, 24])

    def test_current_step(self):
        state = fakes.empty_state()
        self.assertIsNone(rm_common.current_step(state))
        state["steps"] = [{"to": 1}, {"to": 10}]
        self.assertEqual(rm_common.current_step(state), 10)

    def test_run_json_errors(self):
        with self.assertRaises(rm_common.CliError):
            rm_common.run_json(["x"], run=lambda a, **k: fakes.done("{}", 1, "bad"))
        with self.assertRaises(rm_common.CliError):
            rm_common.run_json(["x"], run=lambda a, **k: fakes.done("oops"))

        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        with self.assertRaises(rm_common.Unavailable):
            rm_common.run_json(["x"], run=missing)

        def slow(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 1)

        with self.assertRaises(rm_common.Unavailable):
            rm_common.run_json(["x"], run=slow)

    def test_run_json_passes_utf8_and_no_stdin(self):
        seen = {}

        def run(argv, **kwargs):
            seen.update(kwargs)
            return fakes.done('{"ok": true}')

        self.assertEqual(rm_common.run_json(["x"], run=run), {"ok": True})
        self.assertEqual(seen["encoding"], "utf-8")
        self.assertIs(seen["stdin"], subprocess.DEVNULL)

    def test_weekday_and_iso(self):
        self.assertEqual(rm_common.weekday(1765152000000), "Mon")
        self.assertEqual(rm_common.iso_z(1765152000000), "2025-12-08T00:00:00Z")

    def test_find_cli(self):
        self.assertEqual(rm_common.find_cli("ldcli", which=lambda n: "/bin/ldcli"), "/bin/ldcli")
        with self.assertRaises(rm_common.Unavailable):
            rm_common.find_cli("ldcli", which=lambda n: None)

    def test_find_cli_refuses_cmd_and_bat_shims(self):
        for shim in ("C:/npm/ldcli.cmd", "C:/npm/ldcli.BAT"):
            with self.assertRaises(rm_common.Unavailable):
                rm_common.find_cli("ldcli", which=lambda n, shim=shim: shim)
        self.assertEqual(rm_common.find_cli("ldcli", which=lambda n: "C:/bin/ldcli.EXE"), "C:/bin/ldcli.EXE")

    def test_cadence_hours_refuses_non_positive_hours(self):
        for bad in (0, -1, None, "2", True):
            config = fakes.example_config()
            config["cadence"][0]["hours"] = bad
            with self.assertRaises(rm_common.UsageError):
                rm_common.cadence_hours(config, 0)
            with self.assertRaises(rm_common.UsageError):
                rm_common.cadence_ms(config, 0)

    def test_state_lock_treats_permission_error_on_create_as_held(self):
        state = self.dir / "state.json"
        real_open = os.open
        failures = [PermissionError("delete pending")]

        def flaky(path, flags, *args):
            if failures:
                raise failures.pop(0)
            return real_open(path, flags, *args)

        with mock.patch.object(rm_common.os, "open", side_effect=flaky):
            with rm_common.state_lock(state):
                self.assertTrue((self.dir / "state.json.lock").exists())
        self.assertEqual(failures, [])

    def test_state_lock_ignores_unlock_failure_after_body(self):
        state = self.dir / "state.json"
        with mock.patch.object(rm_common, "_os_unlock", side_effect=OSError("gone")):
            with rm_common.state_lock(state):
                pass

    def test_state_lock_does_not_evict_a_live_holder_however_old_the_lock_file(self):
        state = self.dir / "state.json"
        lock = self.dir / "state.json.lock"
        with rm_common.state_lock(state):
            os.utime(lock, (1, 1))
            with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0):
                with self.assertRaises(rm_common.Locked):
                    with rm_common.state_lock(state):
                        pass
            self.assertTrue(lock.exists())

    def test_state_lock_keeps_lock_file_and_can_be_retaken_after_release(self):
        state = self.dir / "state.json"
        with rm_common.state_lock(state):
            pass
        self.assertTrue((self.dir / "state.json.lock").exists())
        with rm_common.state_lock(state):
            pass

    def test_state_lock_is_taken_over_when_the_holder_leaves_a_lock_file_behind(self):
        state = self.dir / "state.json"
        (self.dir / "state.json.lock").write_text("12345", encoding="utf-8")
        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0):
            with rm_common.state_lock(state):
                pass

    def test_state_lock_raises_locked_when_create_is_denied_and_no_lock_file(self):
        state = self.dir / "state.json"
        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0):
            with mock.patch.object(rm_common.os, "open", side_effect=PermissionError("denied")):
                with self.assertRaises(rm_common.Locked):
                    with rm_common.state_lock(state):
                        pass

    def test_exit_for(self):
        self.assertEqual(rm_common.exit_for(rm_common.UsageError("x")), 64)
        self.assertEqual(rm_common.exit_for(rm_common.Unavailable("x")), 66)

    def test_folder_paths(self):
        paths = rm_common.folder_paths(self.dir)
        self.assertEqual(paths["state"], self.dir / "state.json")
        self.assertEqual(paths["snapshots"], self.dir / "ld-snapshots")


if __name__ == "__main__":
    unittest.main()
