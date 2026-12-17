#!/usr/bin/env python3
"""runs the whole controller x scenario x repeat grid, shuffled w/ a fixed seed"""

import argparse
import datetime
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile


CONTROLLERS = ("fixed", "reactive", "proactive")
SCENARIOS = ("stable", "gradual_decline", "abrupt_drop", "loss", "fluctuating")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("experiments/default.json"))
    parser.add_argument("--output-root", type=Path, default=Path("runs"))
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--seed", type=int, default=554)
    parser.add_argument("--pilot-only", action="store_true")
    parser.add_argument("--priority-profile", choices=("none", "htb"),
                        default="none")
    parser.add_argument("--proactive-variants", nargs="+",
                        choices=("conservative", "baseline", "aggressive"))
    parser.add_argument("--scenarios", nargs="+",
                        help="scenario names from scenarios/network_scenarios.json "
                             "(default: the five primary scenarios)")
    parser.add_argument("--feedback-intervals-ms", nargs="+", type=int,
                        help="feedback cadences to cross with every job "
                             "(default: the config's feedback_interval_ms)")
    parser.add_argument("--duration-s", type=float,
                        help="override media.duration_s for every run")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the shuffled job list and exit without writing a manifest")
    parser.add_argument("--phase", choices=("pilot", "evaluation", "followup"),
                        help="phase label (default: pilot with --pilot-only, else evaluation)")
    args = parser.parse_args()
    if args.repeats <= 0:
        parser.error("--repeats must be positive")
    root = Path(__file__).resolve().parents[1]
    with (root / args.config).open(encoding="utf-8") as handle:
        base = json.load(handle)
    with (root / "scenarios/network_scenarios.json").open(encoding="utf-8") as handle:
        known_scenarios = json.load(handle)["scenarios"]
    if args.scenarios and args.pilot_only:
        parser.error("--scenarios and --pilot-only are mutually exclusive")
    scenarios = tuple(args.scenarios) if args.scenarios else (
        SCENARIOS[:3] if args.pilot_only else SCENARIOS)
    unknown = [name for name in scenarios if name not in known_scenarios]
    if unknown:
        parser.error(f"unknown scenario(s): {unknown}")
    intervals = tuple(args.feedback_intervals_ms or (base["feedback_interval_ms"],))
    if any(interval <= 0 for interval in intervals):
        parser.error("--feedback-intervals-ms values must be positive")
    if args.duration_s is not None and args.duration_s <= 0:
        parser.error("--duration-s must be positive")
    duration_s = args.duration_s if args.duration_s is not None else base["media"]["duration_s"]
    for name in scenarios:
        stages = known_scenarios[name]["stages"]
        scenario_end = stages[-1]["at_s"] + stages[-1]["duration_s"]
        if duration_s < scenario_end:
            parser.error(f"duration {duration_s}s is shorter than scenario {name} ({scenario_end}s)")
    phase = args.phase or ("pilot" if args.pilot_only else "evaluation")
    variants = args.proactive_variants or ("primary",)
    # interval loop innermost so the job order matches older matrices
    jobs = [
        (controller, scenario, repeat, variant, interval)
        for repeat in range(1, args.repeats + 1)
        for scenario in scenarios
        for controller in CONTROLLERS
        for variant in variants
        if not args.proactive_variants or controller == "proactive"
        for interval in intervals
    ]
    random.Random(args.seed).shuffle(jobs)
    if args.dry_run:
        print(json.dumps({"phase": phase, "duration_s": duration_s, "jobs": len(jobs),
                          "order": [list(job) for job in jobs]}, indent=1))
        return 0
    matrix_id = datetime.datetime.now(datetime.timezone.utc).strftime(
        "matrix-%Y%m%dT%H%M%SZ") + f"-{args.seed}"
    output_root = (root / args.output_root).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    manifest = output_root / f"{matrix_id}.json"
    manifest.write_text(json.dumps({
        "matrix_id": matrix_id, "seed": args.seed, "repeats": args.repeats,
        "priority_profile": args.priority_profile,
        "policy_variants": variants,
        "phase": phase, "feedback_intervals_ms": intervals, "duration_s": duration_s,
        "scenarios": scenarios, "controllers": CONTROLLERS,
        "jobs": [{"order": i, "controller": c, "scenario": s, "repeat": r,
                  "policy_variant": v, "feedback_interval_ms": f}
                 for i, (c, s, r, v, f) in enumerate(jobs)],
    }, indent=2) + "\n", encoding="utf-8")
    results = []
    with tempfile.TemporaryDirectory(prefix="pac-matrix-", dir=root) as temp_dir:
        for index, (controller, scenario, repeat, variant, interval) in enumerate(jobs):
            config = dict(base)
            config["phase"] = phase
            config["feedback_interval_ms"] = interval
            config["media"] = dict(base["media"])
            config["media"]["duration_s"] = duration_s
            config["controller"] = controller
            config["policy_variant"] = variant
            config["network"] = dict(base["network"])
            config["network"]["scenario"] = scenario
            config["network"]["priority_profile"] = args.priority_profile
            config["matrix_id"] = matrix_id
            config["repeat"] = repeat
            config_path = Path(temp_dir) / f"{index:03d}.json"
            config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
            run = subprocess.run(
                [sys.executable, str(root / "scripts/run_experiment.py"),
                 "--config", str(config_path), "--output-root", str(output_root)],
                cwd=root, check=False, capture_output=True, text=True,
            )
            run_path = None
            validation_returncode = None
            if run.stdout.strip():
                try:
                    run_path = json.loads(run.stdout.strip().splitlines()[-1])["path"]
                except (KeyError, json.JSONDecodeError):
                    run_path = None
            if run_path is not None:
                validation = subprocess.run(
                    [sys.executable, str(root / "scripts/validate_run.py"), run_path],
                    cwd=root, check=False, capture_output=True, text=True)
                validation_returncode = validation.returncode
            if run.stdout:
                print(run.stdout, end="")
            if run.stderr:
                print(run.stderr, end="", file=sys.stderr)
            results.append({
                "order": index, "controller": controller, "scenario": scenario,
                "repeat": repeat, "policy_variant": variant,
                "feedback_interval_ms": interval,
                "returncode": run.returncode,
                "run_path": run_path,
                "validation_returncode": validation_returncode,
            })
    manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest_data["results"] = results
    manifest.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")
    return 0 if all(
        result["returncode"] == 0 and result["validation_returncode"] == 0
        for result in results
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
