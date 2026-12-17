#!/usr/bin/env python3
"""checks one finished run, marks it invalid if anything is off"""

import argparse
import csv
import datetime
import json
from pathlib import Path
import sys

from packet_latency import match_packets


# at least this much of received pkts need a matching send record
MIN_MATCHED_FRACTION = 0.99

REQUIRED = (
    "config.json", "meta.json", "sender.log", "receiver.log", "scenario.jsonl",
    "receiver-packets.csv", "receiver-events.csv", "sender-feedback.csv",
    "controller-decisions.csv", "validation.log",
)


def fail(message):
    raise ValueError(message)


def write_status(run_dir, status, message=None):
    payload = {"status": status}
    if message:
        payload["reason"] = message
    try:
        (run_dir / "run-validation.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    try:
        for name in REQUIRED:
            path = run_dir / name
            if not path.is_file() or path.stat().st_size == 0:
                fail(f"missing or empty artifact: {name}")
        config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
        sender_packet_log = bool(
            config.get("instrumentation", {}).get("sender_packet_log", False))
        if sender_packet_log:
            path = run_dir / "sender-packets.csv"
            if not path.is_file() or path.stat().st_size == 0:
                fail("missing or empty artifact: sender-packets.csv")
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        if meta.get("status") != "complete":
            fail(f"run status is {meta.get('status')}")
        run_id = meta.get("run_id")
        if not run_id:
            fail("meta.json has no run_id")
        for name in ("receiver-packets.csv", "receiver-events.csv",
                     "sender-feedback.csv",
                     "controller-decisions.csv", "sender-packets.csv"):
            path = run_dir / name
            if not path.is_file():
                continue
            with path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                if reader.fieldnames and "run_id" in reader.fieldnames:
                    for row_number, row in enumerate(reader, start=2):
                        if row["run_id"] != run_id:
                            fail(f"{name}:{row_number}: run_id mismatch")
                        if not row.get("clock_basis"):
                            fail(f"{name}:{row_number}: missing clock_basis")
        packets = list(csv.DictReader(
            (run_dir / "receiver-packets.csv").open(newline="", encoding="utf-8")))
        streams = {row.get("stream") for row in packets}
        if not {"video", "audio"}.issubset(streams):
            fail(f"missing media stream(s): {sorted(streams)}")
        scenario_events = [
            json.loads(line) for line in
            (run_dir / "scenario.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        expected_scenario = config["network"]["scenario"]
        stage_events = [event for event in scenario_events
                        if event.get("event") == "stage_start"]
        if not stage_events or any(
                event.get("scenario") != expected_scenario for event in stage_events):
            fail("scenario provenance does not match config")
        started = meta.get("started_at_utc")
        finished = meta.get("finished_at_utc")
        if not started or not finished:
            fail("missing run timing")
        elapsed_s = (datetime.datetime.fromisoformat(finished) -
                     datetime.datetime.fromisoformat(started)).total_seconds()
        expected_s = float(config["media"]["duration_s"])
        if elapsed_s < expected_s - 1.0:
            fail(f"run ended early: {elapsed_s:.3f}s for {expected_s:.3f}s target")
        result = {"run_id": run_id, "status": "valid",
                  "packet_rows": len(packets)}
        if sender_packet_log:
            matches, match_stats = match_packets(
                run_dir / "sender-packets.csv", run_dir / "receiver-packets.csv")
            if match_stats["duplicate_send_keys"]:
                fail(f"sender-packets.csv has {match_stats['duplicate_send_keys']} duplicate packet keys")
            for stream in ("video", "audio"):
                counts = match_stats.get(stream, {"received": 0, "matched": 0})
                fraction = counts["matched"] / counts["received"] if counts["received"] else 0.0
                if fraction < MIN_MATCHED_FRACTION:
                    fail(f"{stream}: only {fraction:.4f} of received packets match a send record")
            negative = sum(1 for match in matches if match["latency_ns"] < 0)
            if negative:
                fail(f"{negative} packets have negative one-way latency (clock-domain error)")
            result["latency_matched_packets"] = len(matches)
        result["validation_status_written"] = write_status(run_dir, "valid")
        print(json.dumps(result))
        return 0
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        write_status(run_dir, "invalid", str(error))
        print(f"run validation failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
