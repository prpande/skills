"""Shared I/O for the rollout-manager scripts: JSON files, time, CLI calls."""
import contextlib
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

try:
    import msvcrt
    fcntl = None
except ImportError:
    msvcrt = None
    import fcntl

SCHEMA_VERSION = 1
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
REPLACE_RETRIES = 5
REPLACE_SLEEP = 0.2
HOUR = 3_600_000
DAY = 24 * HOUR
FULL = 100000
CLI_SUFFIXES = {"", ".exe"}


class UsageError(Exception):
    """Config or usage error: exit 64."""


class Unavailable(Exception):
    """CLI or account unavailable: exit 66."""


class TimedOut(Unavailable):
    """A CLI call ran past its timeout."""


class CliError(Exception):
    def __init__(self, message, stdout="", stderr=""):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


def exit_for(exc):
    if isinstance(exc, UsageError):
        return 64
    if isinstance(exc, Unavailable):
        return 66
    return 1


def read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def write_json_atomic(path, obj, *, sleep=time.sleep):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(obj, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        for attempt in range(REPLACE_RETRIES + 1):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == REPLACE_RETRIES:
                    raise
                sleep(REPLACE_SLEEP)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


class Locked(Exception):
    """Another process holds the state lock."""


LOCK_TIMEOUT = 10.0


def _try_os_lock(fd):
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock(fd):
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def state_lock(path, *, sleep=time.sleep):
    """Hold an OS advisory lock on `<path>.lock`; the OS frees it if the holder dies.

    The lock file is never deleted, so a waiter cannot evict a live holder.
    """
    lock = pathlib.Path(f"{path}.lock")
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        fd = None
        try:
            fd = os.open(lock, os.O_CREAT | os.O_RDWR)
            _try_os_lock(fd)
            break
        except OSError:
            if fd is not None:
                os.close(fd)
            if time.monotonic() >= deadline:
                raise Locked(f"{path} is locked by another process ({lock})") from None
            sleep(0.05)
    try:
        yield
    finally:
        try:
            _os_unlock(fd)
        except OSError:
            pass
        os.close(fd)


def load_doc(path, kind):
    try:
        doc = read_json(path)
    except FileNotFoundError:
        raise UsageError(f"{kind} file not found: {path}") from None
    except json.JSONDecodeError as error:
        raise UsageError(f"{kind} file is not valid JSON: {path}: {error}") from None
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION:
        raise UsageError(f"{kind} file {path} has schema_version "
                         f"{doc.get('schema_version') if isinstance(doc, dict) else None!r}; "
                         f"this skill reads {SCHEMA_VERSION}")
    return doc


def file_sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def folder_paths(folder):
    folder = pathlib.Path(folder)
    return {"plan": folder / "plan.md", "config": folder / "config.json",
            "state": folder / "state.json", "checks": folder / "checks",
            "snapshots": folder / "ld-snapshots"}


def now_ms():
    return int(time.time() * 1000)


def _utc(ms):
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)


def iso_z(ms):
    return _utc(ms).strftime("%Y-%m-%dT%H:%M:%SZ")


def weekday(ms):
    return WEEKDAYS[_utc(ms).weekday()]


def minute_of_day(ms):
    moment = _utc(ms)
    return moment.hour * 60 + moment.minute


def parse_window(text):
    match = re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", text or "")
    if not match:
        raise UsageError(f"step_window_utc {text!r} is not HH:MM-HH:MM")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if not (0 <= start < end <= 24 * 60) or m1 > 59 or m2 > 59:
        raise UsageError(f"step_window_utc {text!r} must start before it ends, inside one UTC day")
    return start, end


def cadence_hours(config, pct):
    pct = 0 if pct is None else pct
    for band in config["cadence"]:
        if pct <= band["max_pct"]:
            hours = band["hours"]
            if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not hours > 0:
                raise UsageError(f"cadence band up to {band['max_pct']}% needs hours above 0, got {hours!r}")
            return hours
    raise UsageError(f"no cadence band covers {pct}%")


def cadence_ms(config, pct):
    return int(cadence_hours(config, pct) * HOUR)


def effective_verdict(check):
    return check.get("session_verdict") or check["verdict"]


def current_step(state):
    return state["steps"][-1]["to"] if state.get("steps") else None


def find_cli(name, which=shutil.which):
    path = which(name)
    if not path:
        raise Unavailable(f"{name} CLI not found on PATH")
    if pathlib.Path(path).suffix.lower() not in CLI_SUFFIXES:
        raise Unavailable(f"{name} resolves to {path}; .cmd and .bat shims mangle JSON arguments, "
                          "install a native executable")
    return path


def run_json(argv, *, run=subprocess.run, timeout=120):
    kwargs = {"capture_output": True, "text": True, "encoding": "utf-8",
              "stdin": subprocess.DEVNULL, "timeout": timeout}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = run(list(argv), **kwargs)
    except FileNotFoundError as error:
        raise Unavailable(f"{argv[0]} could not start: {error}") from None
    except subprocess.TimeoutExpired:
        raise TimedOut(f"{argv[0]} timed out after {timeout:g}s") from None
    if proc.returncode != 0:
        raise CliError(f"{pathlib.Path(argv[0]).name} exited {proc.returncode}: "
                       f"{(proc.stderr or proc.stdout or '').strip()[:500]}",
                       proc.stdout, proc.stderr)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise CliError(f"{pathlib.Path(argv[0]).name} printed non-JSON output: "
                       f"{(proc.stdout or '').strip()[:200]}", proc.stdout, proc.stderr) from None


def emit(payload, line):
    use_utf8()
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print(line, file=sys.stderr)


def use_utf8():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
