#!/usr/bin/env python3
"""plays a scenario timeline (tc htb + netem) on the sender veth"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


# audio class guarantee in kbit/s. audio is ~118 kbit/s on the wire w/ headers,
# capped at C/2 so video still gets something on tiny links (C/4 was too low)
AUDIO_GUARANTEE_KBIT = 150


def audio_class_rate_kbit(capacity_kbit):
    return min(AUDIO_GUARANTEE_KBIT, max(1, capacity_kbit // 2))


def tc_commands(namespace, interface, stage, priority_profile, initialize):
    if priority_profile == "none":
        return [[
            "ip", "netns", "exec", namespace, "tc", "qdisc", "replace",
            "dev", interface, "root", "netem", "rate",
            f"{stage['rate_kbit']}kbit", "delay", f"{stage['delay_ms']}ms",
            "loss", f"{stage['loss_percent']}%", "limit",
            str(stage["limit_packets"]),
        ]]
    if priority_profile != "htb":
        raise ValueError(f"unsupported priority profile: {priority_profile}")
    audio_rate = audio_class_rate_kbit(stage["rate_kbit"])
    video_rate = stage["rate_kbit"] - audio_rate
    root = ["ip", "netns", "exec", namespace, "tc"]
    commands = []
    if initialize:
        commands.append(
            root + ["qdisc", "replace", "dev", interface, "root",
                    "handle", "1:", "htb", "default", "20"])
    commands.extend([
        root + ["class", "replace", "dev", interface, "parent", "1:",
                "classid", "1:1", "htb", "rate", f"{stage['rate_kbit']}kbit"],
        root + ["class", "replace", "dev", interface, "parent", "1:1",
                "classid", "1:10", "htb", "rate", f"{audio_rate}kbit",
                "ceil", f"{stage['rate_kbit']}kbit", "prio", "0"],
        root + ["class", "replace", "dev", interface, "parent", "1:1",
                "classid", "1:20", "htb", "rate", f"{video_rate}kbit",
                "ceil", f"{stage['rate_kbit']}kbit", "prio", "1"],
        root + ["qdisc", "replace", "dev", interface, "parent", "1:10",
                "handle", "110:", "netem", "delay", f"{stage['delay_ms']}ms",
                "loss", f"{stage['loss_percent']}%", "limit",
                str(stage["limit_packets"])],
        root + ["qdisc", "replace", "dev", interface, "parent", "1:20",
                "handle", "120:", "netem", "delay", f"{stage['delay_ms']}ms",
                "loss", f"{stage['loss_percent']}%", "limit",
                str(stage["limit_packets"])],
    ])
    if initialize:
        commands.extend([
            root + ["filter", "replace", "dev", interface, "protocol", "ip",
                    "parent", "1:", "prio", "10", "flower", "ip_proto",
                    "udp", "dst_port", "5002", "flowid", "1:10"],
            root + ["filter", "replace", "dev", interface, "protocol", "ip",
                    "parent", "1:", "prio", "20", "flower", "ip_proto",
                    "udp", "dst_port", "5000", "flowid", "1:20"],
        ])
    return commands


def clear_command(namespace, interface):
    return ["ip", "netns", "exec", namespace, "tc", "qdisc", "del", "dev", interface, "root"]


def format_command(command):
    return " ".join(command)


def log_event(log_file, event):
    if log_file is not None:
        log_file.write(json.dumps(event, sort_keys=True) + "\n")
        log_file.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("scenarios/network_scenarios.json"))
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--log", type=Path)
    parser.add_argument("--priority-profile", choices=("none", "htb"),
                        default="none")
    parser.add_argument("--hold-s", type=float, default=0.0,
                        help="keep the final stage this long after the timeline ends so "
                             "queued packets drain before the qdisc is deleted (D4)")
    args = parser.parse_args()

    if args.dry_run == args.apply:
        parser.error("choose exactly one of --dry-run or --apply")
    if args.apply and os.geteuid() != 0:
        parser.error("--apply requires root; run through sudo after reviewing the command")

    with args.config.open() as config_file:
        config = json.load(config_file)
    if config.get("schema_version") != 1:
        parser.error("unsupported scenario schema version")
    if args.scenario not in config.get("scenarios", {}):
        parser.error(f"unknown scenario: {args.scenario}")

    namespace = config["namespace"]
    interface = config["interface"]
    stages = config["scenarios"][args.scenario]["stages"]
    if not stages or stages[0]["at_s"] != 0:
        parser.error("scenario must start at at_s=0")
    if args.hold_s < 0:
        parser.error("--hold-s must be non-negative")

    previous_end = 0
    for stage in stages:
        if stage["at_s"] < previous_end or stage["duration_s"] <= 0:
            parser.error("scenario stages must be contiguous and have positive duration")
        previous_end = stage["at_s"] + stage["duration_s"]

    log_file = args.log.open("w") if args.log else None
    started = time.monotonic()
    try:
        for stage_index, stage in enumerate(stages):
            target_time = started + stage["at_s"]
            if args.apply:
                time.sleep(max(0, target_time - time.monotonic()))
            commands = tc_commands(namespace, interface, stage,
                                   args.priority_profile, stage_index == 0)
            event = {
                "event": "stage_start",
                "scenario": args.scenario,
                "configured_at_s": stage["at_s"],
                "observed_at_s": time.monotonic() - started,
                "stage": stage,
                "priority_profile": args.priority_profile,
                "commands": [format_command(command) for command in commands],
            }
            log_event(log_file, event)
            print(json.dumps(event, sort_keys=True))
            if args.apply:
                for command in commands:
                    subprocess.run(command, check=True)
                log_event(log_file, {
                    "event": "stage_applied",
                    "scenario": args.scenario,
                    "configured_at_s": stage["at_s"],
                    "observed_at_s": time.monotonic() - started,
                })
        if args.apply:
            time.sleep(max(0, started + previous_end - time.monotonic()))
        if args.hold_s > 0:
            event = {
                "event": "hold_start",
                "scenario": args.scenario,
                "configured_at_s": previous_end,
                "observed_at_s": time.monotonic() - started,
                "hold_s": args.hold_s,
            }
            log_event(log_file, event)
            print(json.dumps(event, sort_keys=True))
            if args.apply:
                time.sleep(max(0, started + previous_end + args.hold_s - time.monotonic()))
    except (OSError, subprocess.CalledProcessError) as error:
        failure = {
            "event": "scenario_error",
            "scenario": args.scenario,
            "observed_at_s": time.monotonic() - started,
            "error": str(error),
        }
        log_event(log_file, failure)
        print(json.dumps(failure, sort_keys=True), file=sys.stderr)
        return 1
    finally:
        if args.apply:
            clear = clear_command(namespace, interface)
            try:
                subprocess.run(clear, check=True)
                log_event(log_file, {
                    "event": "qdisc_cleared",
                    "observed_at_s": time.monotonic() - started,
                    "command": format_command(clear),
                })
            except subprocess.CalledProcessError as error:
                print(f"failed to clear qdisc: {error}", file=sys.stderr)
        if log_file is not None:
            log_file.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
