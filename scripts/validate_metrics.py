#!/usr/bin/env python3
"""sanity checks the csv columns + that timestamps are in a sane order"""

import argparse
import csv
import sys


PACKET_COLUMNS = [
    "arrival_monotonic_ns", "stream", "sequence_number", "rtp_timestamp",
    "ssrc", "payload_type", "packet_bytes", "interarrival_ns", "jitter_ns",
    "sequence_gap", "reordered",
]
FEEDBACK_COLUMNS = [
    "feedback_sequence", "feedback_arrival_monotonic_ns", "measurement_monotonic_ns",
    "decision_monotonic_ns", "feedback_delay_ns", "video_packets", "audio_packets", "video_bytes",
    "audio_bytes", "video_sequence_gaps", "audio_sequence_gaps",
    "video_jitter_ns", "audio_jitter_ns", "payload",
]
EVENT_COLUMNS = [
    "stream", "event", "arrival_monotonic_ns", "observed_gap_ns", "buffer_pts_ns",
]


def validate(path, columns, feedback=False):
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        annotated = ["run_id", "clock_basis"] + columns
        if reader.fieldnames not in (columns, annotated):
            raise ValueError(f"{path}: expected columns {columns} or {annotated}, got {reader.fieldnames}")
        rows = list(reader)
    if not rows:
        raise ValueError(f"{path}: no data rows")

    previous = {}
    for index, row in enumerate(rows, start=2):
        if "run_id" in row and (not row["run_id"] or not row["clock_basis"]):
            raise ValueError(f"{path}:{index}: missing run provenance")
        for column in columns[:-1] if feedback else columns:
            if column == "stream":
                if row[column] not in ("video", "audio"):
                    raise ValueError(f"{path}:{index}: invalid stream")
                continue
            try:
                value = int(row[column])
            except ValueError as error:
                raise ValueError(f"{path}:{index}: {column} is not an integer") from error
            if value < 0:
                raise ValueError(f"{path}:{index}: {column} is negative")
        timestamp = int(row["feedback_arrival_monotonic_ns" if feedback
                            else "arrival_monotonic_ns"])
        stream = row.get("stream", "feedback")
        if stream in previous and timestamp < previous[stream]:
            raise ValueError(f"{path}:{index}: {stream} timestamps are not monotonic")
        previous[stream] = timestamp
        if feedback and int(row["feedback_arrival_monotonic_ns"]) < int(
                row["measurement_monotonic_ns"]):
            raise ValueError(f"{path}:{index}: feedback arrived before measurement")
    return len(rows)


def validate_events(path):
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        annotated = ["run_id", "clock_basis"] + EVENT_COLUMNS
        if reader.fieldnames not in (EVENT_COLUMNS, annotated):
            raise ValueError(f"{path}: expected columns {EVENT_COLUMNS} or {annotated}, got {reader.fieldnames}")
        rows = list(reader)
    for index, row in enumerate(rows, start=2):
        if "run_id" in row and (not row["run_id"] or not row["clock_basis"]):
            raise ValueError(f"{path}:{index}: missing run provenance")
        if row["stream"] not in ("video", "audio"):
            raise ValueError(f"{path}:{index}: invalid stream")
        if row["event"] not in ("video_stall_proxy", "audio_interruption_proxy"):
            raise ValueError(f"{path}:{index}: invalid event")
        for column in EVENT_COLUMNS[2:]:
            try:
                if int(row[column]) < 0:
                    raise ValueError(f"{path}:{index}: {column} is negative")
            except ValueError as error:
                raise ValueError(f"{path}:{index}: {column} is not an integer") from error
    return len(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--packets")
    parser.add_argument("--feedback")
    parser.add_argument("--events")
    args = parser.parse_args()
    if not args.packets and not args.feedback and not args.events:
        parser.error("provide --packets, --feedback, and/or --events")
    try:
        if args.packets:
            print(f"{args.packets}: {validate(args.packets, PACKET_COLUMNS)} rows")
        if args.feedback:
            print(f"{args.feedback}: {validate(args.feedback, FEEDBACK_COLUMNS, True)} rows")
        if args.events:
            print(f"{args.events}: {validate_events(args.events)} rows")
    except (OSError, ValueError) as error:
        print(f"metrics validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
