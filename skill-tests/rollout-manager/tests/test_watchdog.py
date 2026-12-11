import contextlib
import io
import json
import pathlib
import subprocess
import tempfile
import unittest

import fakes
import rm_common
import watchdog

H = 3_600_000
T = 1_800_000_000_000


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.registry = self.root / "home"
        self.sent = []
        self.delivers = True

    def notify(self, title, body):
        self.sent.append((title, body))
        return self.delivers

    def rollout(self, name="r", pct=10, heartbeat=T, verdict="clean"):
        state = fakes.empty_state()
        state["steps"] = [{"from": None, "to": pct, "version": 5, "at": T - 10 * H, "how": "go", "quote": "q"}]
        state["lease"] = None if heartbeat is None else {"owner_name": "[S]x", "owner_id": "a", "heartbeat_at": heartbeat}
        state["checks"] = [{"start": T - H, "end": T, "verdict": verdict, "session_verdict": None,
                            "reason": None, "report": "c.md"}]
        folder = fakes.make_folder(self.root / name, state=state)
        path = self.registry / "active.json"
        registry = rm_common.read_json(path) if path.exists() else {"rollouts": []}
        registry["rollouts"].append({"path": str(folder), "flag": "enable-x"})
        rm_common.write_json_atomic(path, registry)
        return folder

    def heartbeat(self, folder, at):
        state = rm_common.read_json(folder / "state.json")
        state["lease"]["heartbeat_at"] = at
        rm_common.write_json_atomic(folder / "state.json", state)

    def check(self, now):
        return watchdog.check(self.registry, now, self.notify)

    def test_alerts_once_per_stale_episode_and_on_recovery(self):
        folder = self.rollout(pct=10, heartbeat=T)
        self.assertEqual(self.check(T + 3 * H), [])
        for hours in (5, 6, 7):
            self.check(T + hours * H)
        self.assertEqual(len(self.sent), 1)
        title, body = self.sent[0]
        self.assertIn("enable-x", title)
        self.assertIn("5.0 h", body)
        self.assertIn("clean", body)
        self.heartbeat(folder, T + 7 * H)
        self.check(T + 7 * H + 60_000)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("watched again", self.sent[1][0])
        self.check(T + 8 * H)
        self.assertEqual(len(self.sent), 2)

    def test_cadence_scales_staleness(self):
        self.rollout(name="full", pct=100, heartbeat=T)
        self.assertEqual(self.check(T + 30 * H), [])
        self.rollout(name="one", pct=1, heartbeat=T)
        alerts = self.check(T + 3 * H)
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0]["path"].endswith("one"))

    def test_missing_lease_alerts(self):
        self.rollout(heartbeat=None)
        self.assertEqual(len(self.check(T)), 1)

    def test_unreadable_state_alerts(self):
        folder = self.rollout()
        (folder / "state.json").write_text("{not json", encoding="utf-8")
        alerts = self.check(T)
        self.assertEqual(len(alerts), 1)
        self.assertIn("state unreadable", self.sent[0][1])

    def test_done_rollout_is_ignored(self):
        folder = self.rollout(heartbeat=None)
        state = rm_common.read_json(folder / "state.json")
        state["done"] = True
        rm_common.write_json_atomic(folder / "state.json", state)
        self.assertEqual(self.check(T), [])

    def test_never_writes_rollout_folder(self):
        folder = self.rollout(heartbeat=T)

        def snapshot():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file()}

        before = snapshot()
        self.check(T + 9 * H)
        self.check(T + 10 * H)
        self.assertEqual(snapshot(), before)
        self.assertTrue((self.registry / "watchdog-state.json").exists())

    def test_empty_registry(self):
        self.assertEqual(self.check(T), [])

    def test_failed_alert_is_retried_next_run(self):
        self.rollout(heartbeat=T)
        self.delivers = False
        self.check(T + 5 * H)
        self.assertEqual(len(self.sent), 1)
        self.delivers = True
        self.assertEqual(len(self.check(T + 5 * H + 60_000)), 1)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.check(T + 6 * H), [])
        self.assertEqual(len(self.sent), 2)

    def test_failed_recovery_notice_is_retried(self):
        folder = self.rollout(heartbeat=T)
        self.check(T + 5 * H)
        self.heartbeat(folder, T + 7 * H)
        self.delivers = False
        self.check(T + 7 * H + 60_000)
        self.delivers = True
        self.check(T + 7 * H + 120_000)
        self.assertEqual(len(self.sent), 3)
        self.assertIn("watched again", self.sent[2][0])

    def test_unreadable_registry_alerts_once(self):
        self.registry.mkdir()
        for bad in ("{not json", "﻿{}"):
            (self.registry / "active.json").write_text(bad, encoding="utf-8")
            self.sent.clear()
            (self.registry / "watchdog-state.json").unlink(missing_ok=True)
            self.assertEqual(len(self.check(T)), 1)
            self.assertIn("registry", self.sent[0][0])
            self.assertEqual(self.check(T + H), [])
            self.assertEqual(len(self.sent), 1)

    def test_registry_entry_without_path_is_skipped(self):
        self.rollout(heartbeat=T)
        path = self.registry / "active.json"
        registry = rm_common.read_json(path)
        registry["rollouts"].insert(0, {"flag": "enable-y"})
        rm_common.write_json_atomic(path, registry)
        self.assertEqual(len(self.check(T + 5 * H)), 1)


class NotifyAndInstallTests(unittest.TestCase):
    def test_notify_windows_passes_text_through_env(self):
        seen = {}

        def run(argv, **kwargs):
            seen["argv"], seen["env"] = argv, kwargs.get("env", {})
            return fakes.done()

        watchdog.notify_os("Rollout unwatched: x", "body 'quoted'", platform="win32", run=run)
        self.assertEqual(seen["argv"][0], "powershell")
        self.assertNotIn("body 'quoted'", " ".join(seen["argv"]))
        self.assertEqual(seen["env"]["RM_BODY"], "body 'quoted'")

    def test_notifier_failure_does_not_raise(self):
        def run(argv, **kwargs):
            raise FileNotFoundError("powershell")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            watchdog.notify_os("t", "b", platform="linux", run=run)
        self.assertIn("notification failed", err.getvalue())

    def test_notify_reports_delivery(self):
        self.assertTrue(watchdog.notify_os("t", "b", platform="linux", run=lambda a, **k: fakes.done()))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(watchdog.notify_os("t", "b", platform="linux", run=lambda a, **k: fakes.done(code=1)))

    def test_install_failure_prints_reason_and_never_reads_stdin(self):
        seen = {}

        def run(argv, **kwargs):
            seen.update(kwargs)
            return fakes.done(code=1, stderr="ERROR: Access is denied.\r\n")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = watchdog.install(platform="win32", run=run, python_exe=r"C:\Py\python.exe",
                                    script_path=r"C:\s\watchdog.py", task_name="rm")
        self.assertEqual(code, 1)
        self.assertIn("Access is denied", err.getvalue())
        self.assertIs(seen["stdin"], subprocess.DEVNULL)
        self.assertEqual(seen["errors"], "replace")

    def test_uninstall_failure_prints_reason(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = watchdog.uninstall(platform="win32", run=lambda a, **k: fakes.done(code=1, stderr="no such task"),
                                      task_name="rm")
        self.assertEqual(code, 1)
        self.assertIn("no such task", err.getvalue())

    def test_install_windows_command(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return fakes.done()

        code = watchdog.install(platform="win32", run=run, python_exe=r"C:\Py\python.exe",
                                script_path=r"C:\skills\watchdog.py", task_name="rm-test")
        self.assertEqual(code, 0)
        argv = calls[0]
        self.assertEqual(argv[:2], ["schtasks", "/Create"])
        self.assertIn("pythonw.exe", argv[argv.index("/TR") + 1])
        self.assertIn('"C:\\skills\\watchdog.py" check', argv[argv.index("/TR") + 1])
        self.assertEqual(argv[argv.index("/SC") + 1:argv.index("/SC") + 4], ["MINUTE", "/MO", "15"])
        self.assertEqual(argv[argv.index("/TN") + 1], "rm-test")

    def test_install_windows_allows_battery(self):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return fakes.done()

        code = watchdog.install(platform="win32", run=run, python_exe=r"C:\Py\python.exe",
                                script_path=r"C:\skills\watchdog.py", task_name="rm-test")
        self.assertEqual(code, 0)
        argv, kwargs = calls[1]
        self.assertEqual(argv[0], "powershell")
        self.assertIn("-AllowStartIfOnBatteries", argv[-1])
        self.assertIn("-DontStopIfGoingOnBatteries", argv[-1])
        self.assertEqual(kwargs["env"]["RM_TASK"], "rm-test")

    def test_install_windows_battery_failure_exits_one(self):
        results = iter([fakes.done(), fakes.done(code=1)])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = watchdog.install(platform="win32", run=lambda a, **k: next(results),
                                    python_exe=r"C:\Py\python.exe", script_path="w.py", task_name="rm")
        self.assertEqual(code, 1)
        self.assertIn("rm was created but without battery settings", err.getvalue())

    def test_install_posix_prints_cron_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = watchdog.install(platform="linux", run=None, python_exe="/usr/bin/python3",
                                    script_path="/s/watchdog.py", task_name="rm")
        self.assertEqual(code, 0)
        self.assertIn("*/15 * * * * /usr/bin/python3 /s/watchdog.py check", out.getvalue())

    def test_uninstall_windows(self):
        calls = []
        code = watchdog.uninstall(platform="win32", run=lambda a, **k: calls.append(a) or fakes.done(),
                                  task_name="rm-test")
        self.assertEqual(code, 0)
        self.assertEqual(calls[0], ["schtasks", "/Delete", "/F", "/TN", "rm-test"])

    def test_main_check_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = pathlib.Path(tmp)
            folder = fakes.make_folder(registry / "r")
            rm_common.write_json_atomic(registry / "active.json",
                                        {"rollouts": [{"path": str(folder), "flag": "enable-x"}]})
            sent = []
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = watchdog.main(["check", "--registry", str(registry), "--now", str(T)],
                                     notify=lambda t, b: sent.append(t) or True)
                self.assertEqual(code, 1)
                code = watchdog.main(["check", "--registry", str(registry), "--now", str(T)],
                                     notify=lambda t, b: sent.append(t) or True)
                self.assertEqual(code, 0)
            self.assertEqual(len(sent), 1)
            self.assertEqual(json.loads((registry / "watchdog-state.json").read_text(encoding="utf-8")),
                             {str(folder): {"status": "stale"}})

    def test_registry_that_is_not_a_directory_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry_file = pathlib.Path(tmp) / "active.json"
            rm_common.write_json_atomic(registry_file, {"rollouts": []})
            for bad in (registry_file, pathlib.Path(tmp) / "missing"):
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    code = watchdog.main(["check", "--registry", str(bad), "--now", str(T)],
                                         notify=lambda t, b: None)
                self.assertEqual(code, 64, bad)
                self.assertIn("registry", err.getvalue())


if __name__ == "__main__":
    unittest.main()
