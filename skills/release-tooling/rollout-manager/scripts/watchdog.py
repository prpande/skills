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

HOUR = 3_600_000
DEFAULT_TASK = "rollout-manager-watchdog"
STATE_FILE = "watchdog-state.json"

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


def _status(entry, now_ms):
    folder = rm_common.folder_paths(entry["path"])
    try:
        state = rm_common.load_doc(folder["state"], "state")
        config = rm_common.load_doc(folder["config"], "config")
        if state.get("done"):
            return None, ""
        limit = 2 * rm_common.cadence_hours(config, rm_common.current_step(state)) * HOUR
        age = rollout_state.lease_age_ms(state, now_ms)
        last = state["checks"][-1] if state.get("checks") else None
        verdict = (last.get("session_verdict") or last["verdict"]) if last else "none"
    except (OSError, ValueError, KeyError, TypeError, rm_common.UsageError):
        return "stale", "state unreadable"
    if age is None:
        return "stale", f"no session holds the lease; last check: {verdict}"
    if age > limit:
        return "stale", f"heartbeat {age / HOUR:.1f} h old (limit {limit / HOUR:g} h); last check: {verdict}"
    return "ok", f"heartbeat {age / HOUR:.1f} h old; last check: {verdict}"


def check(registry, now_ms, notify):
    registry = pathlib.Path(registry)
    try:
        rollouts = rm_common.read_json(registry / "active.json").get("rollouts", [])
    except FileNotFoundError:
        rollouts = []
    try:
        memory = rm_common.read_json(registry / STATE_FILE)
    except (FileNotFoundError, ValueError):
        memory = {}
    alerts, seen = [], {}
    for entry in rollouts:
        status, detail = _status(entry, now_ms)
        if status is None:
            continue
        before = memory.get(entry["path"], {}).get("status", "ok")
        if status == "stale" and before != "stale":
            notify(f"Rollout unwatched: {entry['flag']}", detail)
            alerts.append({"path": entry["path"], "flag": entry["flag"], "detail": detail})
        elif status == "ok" and before == "stale":
            notify(f"Rollout watched again: {entry['flag']}", detail)
        seen[entry["path"]] = {"status": status}
    if seen != memory and (seen or memory):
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
    except Exception as error:  # noqa: BLE001 - a broken notifier must not stop the watchdog
        print(f"notification failed: {error}", file=sys.stderr)


def install(*, platform=sys.platform, run=subprocess.run, python_exe=sys.executable,
            script_path=__file__, task_name=DEFAULT_TASK):
    if platform != "win32":
        print(f"Add this line with `crontab -e`:\n*/15 * * * * {python_exe} {script_path} check")
        return 0
    pythonw = pathlib.PureWindowsPath(python_exe).with_name("pythonw.exe")
    proc = run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "15", "/TN", task_name,
                "/TR", f'"{pythonw}" "{script_path}" check'], capture_output=True, text=True)
    return 0 if proc.returncode == 0 else 1


def uninstall(*, platform=sys.platform, run=subprocess.run, task_name=DEFAULT_TASK):
    if platform != "win32":
        print("Remove the rollout-manager watchdog line with `crontab -e`.")
        return 0
    proc = run(["schtasks", "/Delete", "/F", "/TN", task_name], capture_output=True, text=True)
    return 0 if proc.returncode == 0 else 1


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
