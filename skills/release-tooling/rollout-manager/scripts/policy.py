"""May the skill step a rollout automatically now? Prints every condition and its value.

Usage: policy.py --folder <dir> --now <ms> --live-version <v>
Exit 0 allowed, 1 not allowed, 64 config or usage error.
"""
import argparse
import sys

import rm_common
import rollout_state

HARD_AUTO_CEILING = 50
CONDITIONS = ["approved_and_unchanged", "calibrated", "version_matches", "within_auto_ceiling",
              "not_after_trip", "not_after_off", "no_open_trip", "dwell_passed", "coverage_complete",
              "last_check_clean", "last_check_fresh", "in_step_window", "pooled_evidence"]
PASSING = ("clean", "short")


def next_step(config, state):
    current = rm_common.current_step(state)
    current = -1 if current is None else current
    return next((s for s in config["ladder"]["steps"] if s > current), None)


def in_step_window(config, now_ms):
    start, end = rm_common.parse_window(config["ladder"]["step_window_utc"])
    return (rm_common.weekday(now_ms) in config["ladder"]["step_days"]
            and start <= rm_common.minute_of_day(now_ms) < end)


def _dwell_hours(config, pct):
    return config["ladder"]["dwell_hours"].get(f"{pct:g}", 24)


def _pooled_evidence(state, since_flip, flip, watched_from, latest):
    if not any(rm_common.effective_verdict(c) in ("short", "empty") for c in since_flip):
        return True, "every check since the flip had min_n"
    pooled = [p for p in state.get("pooled", []) if flip <= p["start"] <= watched_from]
    if not pooled:
        return False, "short or empty checks since the flip and no pooled check over the step"
    newest = pooled[-1]
    span = f"pooled check {rm_common.iso_z(newest['start'])} to {rm_common.iso_z(newest['end'])}: {newest['verdict']}"
    if latest is None or newest["end"] < latest["end"]:
        return False, f"{span}, older than the last check"
    return newest["verdict"] == "clean", span


def decide(folder, *, now_ms, live_version):
    paths = rm_common.folder_paths(folder)
    config = rm_common.load_doc(paths["config"], "config")
    state = rm_common.load_doc(paths["state"], "state")
    current = rm_common.current_step(state)
    flip = rollout_state.flip_time(state)
    nxt = next_step(config, state)
    cadence = rm_common.cadence_ms(config, current)
    plan = state.get("plan") or {}
    ceiling = min(config["ladder"].get("auto_ceiling", HARD_AUTO_CEILING), HARD_AUTO_CEILING)
    newest = list({(c["start"], c["end"]): c for c in state["checks"]}.values())
    since_flip = [c for c in newest if flip is not None and c["start"] >= flip]
    full = [c for c in since_flip if c["end"] - c["start"] >= cadence]
    recorded = {id(c): i for i, c in enumerate(state["checks"])}

    def newest_end(check):
        return check["end"], recorded[id(check)]

    last = max(full, key=newest_end) if full else None
    latest = max(since_flip, key=newest_end) if since_flip else None
    if last is None:
        clean = (False, "no full-interval check since the flip")
    elif rm_common.effective_verdict(last) not in PASSING:
        clean = (False, f"last full-interval check: {rm_common.effective_verdict(last)}")
    elif rm_common.effective_verdict(latest) not in PASSING:
        clean = (False, f"latest check {rm_common.iso_z(latest['start'])} to {rm_common.iso_z(latest['end'])}: "
                        f"{rm_common.effective_verdict(latest)}")
    else:
        clean = (True, f"last full-interval check: {rm_common.effective_verdict(last)}")
    watched_from = rollout_state.watched_from(state)
    measured = {"checks": [c for c in newest if rm_common.effective_verdict(c) != "thin"]}
    pending = rollout_state.due_windows(state, config, now_ms)
    pending = pending["expired"] + pending["due"]
    covered_until = max(state["last_end"], pending[-1][1]) if state.get("last_end") and pending else state.get("last_end")
    gaps = (rollout_state.gaps(measured, watched_from, covered_until)
            if watched_from is not None and covered_until else None)
    dwell_since = watched_from

    checks = {
        "approved_and_unchanged": (bool(plan) and plan.get("plan_sha") == rm_common.file_sha(paths["plan"])
                                   and plan.get("config_sha") == rm_common.file_sha(paths["config"]),
                                   "plan and config match the approved hashes" if plan else "not approved"),
        "calibrated": (state.get("calibrated") is not None, state.get("calibrated") or "not calibrated"),
        "version_matches": (live_version == state.get("flag_version"),
                            f"live {live_version}, last verified {state.get('flag_version')}"),
        "within_auto_ceiling": (nxt is not None and nxt <= ceiling, f"next {nxt}, ceiling {ceiling}"),
        "not_after_trip": (flip is not None and not [t for t in state["trips"] if t["opened_at"] >= flip],
                           "no trip opened since this step's flip"),
        "no_open_trip": (not rollout_state.open_trips(state),
                         [t["id"] for t in rollout_state.open_trips(state)]),
        "not_after_off": (flip is not None and state["steps"][-1]["how"] != "off",
                          "the last step was not a flag-off" if flip is not None else "no step yet"),
        "dwell_passed": (dwell_since is not None and current is not None
                         and now_ms - dwell_since >= _dwell_hours(config, current) * rm_common.HOUR,
                         f"{(now_ms - dwell_since) / rm_common.HOUR:.1f} h of {_dwell_hours(config, current) if current is not None else '?'} h"
                         if dwell_since is not None else "no step yet"),
        "coverage_complete": (gaps == [], "no checks since the flip" if gaps is None else f"unchecked: {gaps or 'none'}"),
        "last_check_clean": clean,
        "last_check_fresh": (last is not None and now_ms - last["end"] <= 2 * cadence,
                             f"ended {(now_ms - last['end']) / rm_common.HOUR:.1f} h ago" if last else "no check"),
        "pooled_evidence": _pooled_evidence(state, since_flip, flip, watched_from, latest),
        "in_step_window": (in_step_window(config, now_ms),
                           f"{rm_common.weekday(now_ms)} {rm_common.iso_z(now_ms)[11:16]}Z vs "
                           f"{config['ladder']['step_days']} {config['ladder']['step_window_utc']}"),
    }
    conditions = [{"name": name, "ok": bool(checks[name][0]), "detail": checks[name][1]} for name in CONDITIONS]
    return {"allowed": all(c["ok"] for c in conditions), "current": current, "next": nxt,
            "conditions": conditions}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Decide whether an automatic step is allowed now.")
    parser.add_argument("--folder", required=True)
    parser.add_argument("--now", type=int, required=True)
    parser.add_argument("--live-version", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        decision = decide(args.folder, now_ms=args.now, live_version=args.live_version)
    except rm_common.UsageError as error:
        print(str(error), file=sys.stderr)
        return 64
    failed = [c["name"] for c in decision["conditions"] if not c["ok"]]
    rm_common.emit(decision, "automatic step allowed" if decision["allowed"] else f"no automatic step; failing: {failed}")
    return 0 if decision["allowed"] else 1


if __name__ == "__main__":
    sys.exit(main())
