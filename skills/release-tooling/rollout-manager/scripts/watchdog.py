"""Notify-only watchdog: alert when no session is ticking a rollout. Never checks, never steps.

Usage:
  watchdog.py check [--registry <dir>] [--now <ms>]   exit 0 nothing new, 1 alerted, 64 bad --registry
  watchdog.py install | uninstall                      exit 0 done, 1 scheduler call failed
Run by the OS scheduler every 15 minutes. Reads rollout folders; writes only its own
state file in the registry folder.
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys

import rm_common
import rollout_state

DEFAULT_TASK = "rollout-manager-watchdog"
STATE_FILE = "watchdog-state.json"
REGISTRY_KEY = "<registry>"

WINDOWS_TOAST = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
    "$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
    "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
    "$t = $x.GetElementsByTagName('text');"
    "$t.Item(0).AppendChild($x.CreateTextNode($env:RM_TITLE)) > $null;"
    "$t.Item(1).AppendChild($x.CreateTextNode($env:RM_BODY)) > $null;"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
    "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
    ".Show([Windows.UI.Notifications.ToastNotification]::new($x))"
)

BATTERY_SETTINGS = (
    "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries;"
    "Set-ScheduledTask -TaskName $env:RM_TASK -Settings $s > $null"
)


def _status(entry, now_ms):
    folder = rm_common.folder_paths(entry["path"])
    try:
        state = rm_common.load_doc(folder["state"], "state")
        config = rm_common.load_doc(folder["config"], "config")
        if state.get("done"):
            return None, ""
        limit = 2 * rm_common.cadence_ms(config, rm_common.current_step(state))
        age = rollout_state.lease_age_ms(state, now_ms)
        last = state["checks"][-1] if state.get("checks") else None
        verdict = rm_common.effective_verdict(last) if last else "none"
    except (OSError, ValueError, KeyError, TypeError, rm_common.UsageError):
        return "stale", "state unreadable"
    if age is None:
        return "stale", f"no session holds the lease; last check: {verdict}"
    if age > limit:
        return "stale", f"heartbeat {age / rm_common.HOUR:.1f} h old (limit {limit / rm_common.HOUR:g} h); last check: {verdict}"
    return "ok", f"heartbeat {age / rm_common.HOUR:.1f} h old; last check: {verdict}"


def check(registry, now_ms, notify):
    registry = pathlib.Path(registry)
    try:
        memory = rm_common.read_json(registry / STATE_FILE)
    except (FileNotFoundError, ValueError):
        memory = {}
    alerts, seen = [], {}
    try:
        rollouts = rm_common.read_json(registry / "active.json").get("rollouts", [])
    except FileNotFoundError:
        rollouts = []
    except (ValueError, AttributeError):
        detail = "active.json is unreadable; no rollout is being watched"
        seen = dict(memory)
        if memory.get(REGISTRY_KEY, {}).get("status") != "stale" and notify("Rollout watchdog cannot read its registry", detail):
            seen[REGISTRY_KEY] = {"status": "stale"}
            alerts.append({"path": str(registry / "active.json"), "flag": "", "detail": detail})
        if seen != memory:
            rm_common.write_json_atomic(registry / STATE_FILE, seen)
        return alerts
    for entry in rollouts:
        try:
            path, flag = entry["path"], entry["flag"]
            status, detail = _status(entry, now_ms)
        except (KeyError, TypeError):
            continue
        if status is None:
            continue
        before = memory.get(path, {}).get("status", "ok")
        recorded = status
        if status == "stale" and before != "stale":
            if notify(f"Rollout unwatched: {flag}", detail):
                alerts.append({"path": path, "flag": flag, "detail": detail})
            else:
                recorded = before
        elif status == "ok" and before == "stale":
            if not notify(f"Rollout watched again: {flag}", detail):
                recorded = before
        seen[path] = {"status": recorded}
    if seen != memory:
        rm_common.write_json_atomic(registry / STATE_FILE, seen)
    return alerts


def notify_os(title, body, *, platform=sys.platform, run=subprocess.run):
    env = {**os.environ, "RM_TITLE": title, "RM_BODY": body}
    kwargs = {"env": env, "capture_output": True, "stdin": subprocess.DEVNULL, "timeout": 60}
    if platform == "win32":
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_TOAST]
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    elif platform == "darwin":
        argv = ["osascript", "-e",
                'display notification (system attribute "RM_BODY") with title (system attribute "RM_TITLE")']
    else:
        argv = ["notify-send", title, body]
    try:
        proc = run(argv, **kwargs)
        if proc.returncode != 0:
            print(f"notification failed: exit {proc.returncode}", file=sys.stderr)
            return False
        return True
    except Exception as error:  # noqa: BLE001 - a broken notifier must not stop the watchdog
        print(f"notification failed: {error}", file=sys.stderr)
        return False


_SCHTASKS_KWARGS = {"capture_output": True, "stdin": subprocess.DEVNULL, "text": True, "errors": "replace"}


def _scheduler_result(action, proc):
    if proc.returncode == 0:
        return 0
    output = " ".join(f"{proc.stdout or ''} {proc.stderr or ''}".split())
    print(f"watchdog {action} failed: schtasks exit {proc.returncode}: {output}", file=sys.stderr)
    return 1


def install(*,platform=sys.platform, run=subprocess.run, python_exe=sys.executable,
            script_path=__file__, task_name=DEFAULT_TASK):
    if platform != "win32":
        print(f"Add this line with `crontab -e`:\n*/15 * * * * {python_exe} {script_path} check")
        return 0
    pythonw = pathlib.PureWindowsPath(python_exe).with_name("pythonw.exe")
    proc = run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "15", "/TN", task_name,
                "/TR", f'"{pythonw}" "{script_path}" check'], **_SCHTASKS_KWARGS)
    code = _scheduler_result("install", proc)
    if code != 0:
        return code
    battery = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", BATTERY_SETTINGS],
                  env={**os.environ, "RM_TASK": task_name}, **_SCHTASKS_KWARGS)
    code = _scheduler_result("install (battery settings)", battery)
    if code != 0:
        print(f"task {task_name} was created but without battery settings; rerun install to retry",
              file=sys.stderr)
    return code


def uninstall(*, platform=sys.platform, run=subprocess.run, task_name=DEFAULT_TASK):
    if platform != "win32":
        print("Remove the rollout-manager watchdog line with `crontab -e`.")
        return 0
    proc = run(["schtasks", "/Delete", "/F", "/TN", task_name], **_SCHTASKS_KWARGS)
    return _scheduler_result("uninstall", proc)


def main(argv=None, *, run=subprocess.run, notify=None, now=rm_common.now_ms, env=os.environ):
    parser = argparse.ArgumentParser(description="Notify-only rollout watchdog.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("check")
    p_check.add_argument("--registry")
    p_check.add_argument("--now", type=int)
    sub.add_parser("install")
    sub.add_parser("uninstall")
    args = parser.parse_args(argv)
    task_name = env.get("ROLLOUT_MANAGER_TASK_NAME", DEFAULT_TASK)
    if args.cmd == "install":
        return install(run=run, script_path=str(pathlib.Path(__file__).resolve()), task_name=task_name)
    if args.cmd == "uninstall":
        return uninstall(run=run, task_name=task_name)
    registry = pathlib.Path(args.registry) if args.registry else rollout_state.registry_dir(env)
    if args.registry and not registry.is_dir():
        print(f"--registry must be the registry folder, not {registry}", file=sys.stderr)
        return 64
    alerts = check(registry, args.now if args.now is not None else now(),
                   notify or (lambda title, body: notify_os(title, body, run=run)))
    print(json.dumps({"alerts": alerts}, indent=2))
    return 1 if alerts else 0


if __name__ == "__main__":
    sys.exit(main())
