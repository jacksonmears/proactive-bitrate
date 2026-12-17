#!/usr/bin/env python3
"""runs ONE experiment (needs sudo) and dumps everything into its own run dir"""

import argparse
import csv
import datetime
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid


CONTROLLERS = {"fixed", "reactive", "proactive"}


def command_output(command):
    try:
        return subprocess.run(command, check=False, capture_output=True,
                              text=True).stdout.strip()
    except OSError as error:
        return f"unavailable: {error}"


def terminate(process, timeout=3):
    if process is None or process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def clear_qdisc():
    subprocess.run(
        ["ip", "netns", "exec", "pac-sender", "tc", "qdisc", "del",
         "dev", "pac-s-veth", "root"],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def annotate_csv(path, run_id):
    source = Path(path)
    if not source.is_file():
        return
    with source.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return
        rows = list(reader)
    if reader.fieldnames[:2] == ["run_id", "clock_basis"]:
        return
    fields = ["run_id", "clock_basis"] + reader.fieldnames
    temporary = source.with_suffix(source.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "run_id": run_id,
                "clock_basis": "linux_monotonic_ns_same_host",
                **row,
            })
    os.replace(temporary, source)


def annotate_scenario(path, run_id):
    source = Path(path)
    if not source.is_file():
        return
    temporary = source.with_suffix(source.suffix + ".tmp")
    with source.open(encoding="utf-8") as input_file, temporary.open(
            "w", encoding="utf-8") as output_file:
        for line in input_file:
            event = json.loads(line)
            event["run_id"] = run_id
            event["clock_basis"] = "python_monotonic_relative_to_scenario_start"
            output_file.write(json.dumps(event, sort_keys=True) + "\n")
    os.replace(temporary, source)


# keep the last tc stage up a bit after the timeline so queued pkts drain instead of getting dropped
DRAIN_HOLD_S = 5.0


def wait_for_event(path, event_name, process, timeout_s):
    # wait for event_name to show up in the jsonl log (bail if the proc dies)
    deadline = time.monotonic() + timeout_s
    path = Path(path)
    while time.monotonic() < deadline:
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    if json.loads(line).get("event") == event_name:
                        return
                except json.JSONDecodeError:
                    continue  # half-written line, skip
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"scenario exited {process.returncode} before {event_name}")
        time.sleep(0.01)
    raise RuntimeError(f"timed out after {timeout_s}s waiting for {event_name}")


def namespace_command(namespace, command):
    return ["ip", "netns", "exec", namespace, *command]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("experiments/default.json"))
    parser.add_argument("--output-root", type=Path, default=Path("runs"))
    parser.add_argument("--run-id")
    args = parser.parse_args()

    if os.geteuid() != 0:
        parser.error("run_experiment.py requires root; run through sudo after reviewing the config")
    root = Path(__file__).resolve().parents[1]
    config_path = (root / args.config).resolve() if not args.config.is_absolute() else args.config
    with config_path.open(encoding="utf-8") as handle:
        config = json.load(handle)
    if config.get("schema_version") != 1:
        parser.error("unsupported experiment schema version")
    controller = config.get("controller")
    if controller not in CONTROLLERS:
        parser.error("controller must be fixed, reactive, or proactive")
    media_input = (root / config["media"]["input"]).resolve()
    if not media_input.is_file() or root not in media_input.parents:
        parser.error("media input must be an existing repository-relative file")
    policy_path = (root / config["controller_policy"]).resolve()
    if not policy_path.is_file() or root not in policy_path.parents:
        parser.error("controller_policy must be an existing repository-relative file")
    with policy_path.open(encoding="utf-8") as policy_file:
        policy = json.load(policy_file)
    if (policy.get("schema_version") != 1 or
            not policy.get("frozen_for_primary_evaluation") or
            not policy.get("policy_id")):
        parser.error("controller_policy is not a frozen schema-version-1 policy")
    policy_variant = config.get("policy_variant", "primary")
    if policy_variant == "primary":
        proactive_policy = policy["proactive"]
    else:
        if controller != "proactive":
            parser.error("policy_variant is only supported for proactive sensitivity runs")
        proactive_policy = policy.get("sensitivity_variants", {}).get(policy_variant)
        if proactive_policy is None:
            parser.error(f"unknown policy_variant: {policy_variant}")
    scenario = config["network"]["scenario"]
    priority = config["network"].get("priority_profile", "none")
    if priority not in {"none", "htb"}:
        parser.error("priority_profile must be none or htb")
    duration = float(config["media"]["duration_s"])
    if duration <= 0:
        parser.error("duration_s must be positive")

    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = args.run_id or f"{timestamp}-{controller}-{uuid.uuid4().hex[:8]}"
    if Path(run_id).name != run_id or not run_id.replace("-", "").replace("_", "").isalnum():
        parser.error("run-id contains unsupported characters")
    output_root = (root / args.output_root).resolve() if not args.output_root.is_absolute() else args.output_root
    output_root.mkdir(parents=True, exist_ok=True)
    run_dir = output_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)

    def artifact(name):
        return str((run_dir / name).resolve())

    meta = {
        "run_id": run_id,
        "status": "running",
        "started_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "config": config,
        "config_path": str(config_path),
        "git_commit": command_output(["git", "-C", str(root), "rev-parse", "HEAD"]),
        "tool_versions": {
            "cmake": command_output(["cmake", "--version"]).splitlines()[0],
            "gstreamer": command_output(["gst-launch-1.0", "--version"]),
            "python": sys.version.splitlines()[0],
        },
    }
    # stash this in config so validate_run knows to expect sender-packets.csv
    config["instrumentation"] = {"sender_packet_log": True, "drain_hold_s": DRAIN_HOLD_S}
    (run_dir / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    sender_log = open(artifact("sender.log"), "w", encoding="utf-8")
    receiver_log = open(artifact("receiver.log"), "w", encoding="utf-8")
    scenario_log = artifact("scenario.jsonl")
    receiver = scenario_process = sender = None
    error = None
    try:
        receiver = subprocess.Popen(
            namespace_command("pac-receiver", [
                str(root / "bin/media_receiver"), "--headless", "--stats",
                artifact("receiver-packets.csv"), "--events", artifact("receiver-events.csv"),
                "--feedback-host", "10.77.0.1", "--feedback-port",
                str(config["ports"]["feedback"]),
                "--feedback-interval-ms", str(config["feedback_interval_ms"]),
            ]),
            cwd=root, stdout=receiver_log, stderr=subprocess.STDOUT,
        )
        time.sleep(1)
        scenario_process = subprocess.Popen(
            [sys.executable, str(root / "scripts/run_netem_scenario.py"),
             "--scenario", scenario, "--apply", "--log", scenario_log,
             "--priority-profile", priority, "--hold-s", str(DRAIN_HOLD_S)],
            cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        sender_command = [
                str(root / "bin/media_sender"), "--host", "10.77.0.2",
                "--input", str(media_input), "--controller", controller,
                "--controller-stats", artifact("controller-decisions.csv"),
                "--feedback-port", str(config["ports"]["feedback"]),
                "--feedback-stats", artifact("sender-feedback.csv"),
                "--packet-stats", artifact("sender-packets.csv"),
        ]
        if controller == "proactive":
            sender_command.extend([
                "--proactive-forecast-bps", str(proactive_policy["forecast_video_bps"]),
                "--proactive-declining-observations",
                str(proactive_policy["declining_observations"]),
            ])
        # don't start sending until tc is actually up, otherwise early pkts go out unshaped
        wait_for_event(scenario_log, "stage_applied", scenario_process, 10)
        sender = subprocess.Popen(
            namespace_command("pac-sender", sender_command),
            cwd=root, stdin=subprocess.PIPE, stdout=sender_log,
            stderr=subprocess.STDOUT, text=True,
        )
        time.sleep(duration)
        if sender.poll() is None:
            sender.stdin.write("quit\n")
            sender.stdin.flush()
        sender.wait(timeout=10)
        scenario_process.wait(timeout=20 + DRAIN_HOLD_S)
        if scenario_process.returncode != 0:
            raise RuntimeError(f"scenario exited {scenario_process.returncode}")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as caught:
        error = str(caught)
    finally:
        terminate(sender)
        terminate(scenario_process)
        terminate(receiver)
        clear_qdisc()
        sender_log.close()
        receiver_log.close()

    validation = []
    for filename in (
            "receiver-packets.csv", "receiver-events.csv", "sender-feedback.csv",
            "controller-decisions.csv", "sender-packets.csv"):
        annotate_csv(run_dir / filename, run_id)
    annotate_scenario(scenario_log, run_id)
    packet = artifact("receiver-packets.csv")
    feedback = artifact("sender-feedback.csv")
    events = artifact("receiver-events.csv")
    validate_command = [
        sys.executable, str(root / "scripts/validate_metrics.py"),
        "--packets", packet, "--feedback", feedback, "--events", events,
    ]
    result = subprocess.run(validate_command, capture_output=True, text=True)
    (run_dir / "validation.log").write_text(
        result.stdout + result.stderr, encoding="utf-8")
    validation.append({"command": validate_command, "returncode": result.returncode})
    if result.returncode != 0 and error is None:
        error = "metric validation failed"
    meta["validation"] = validation
    meta["finished_at_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    meta["status"] = "complete" if error is None else "invalid"
    if error is not None:
        meta["error"] = error
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"run_id": run_id, "status": meta["status"], "path": str(run_dir)}))
    return 0 if error is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
