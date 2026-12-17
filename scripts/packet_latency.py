#!/usr/bin/env python3
"""one-way latency per rtp pkt = receiver arrival - sender send.
works bc both namespaces share one host's monotonic clock.
match on (stream, ssrc, seq, rtp ts). lost pkts just don't get a latency"""

import csv
from pathlib import Path

KEY_FIELDS = ("stream", "ssrc", "sequence_number", "rtp_timestamp")


def _key(row):
    return tuple(row[field] for field in KEY_FIELDS)


def match_packets(sender_csv, receiver_csv):
    # returns (matches, stats) - matches = one dict per matched pkt
    sent = {}
    duplicate_send_keys = 0
    with Path(sender_csv).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            key = _key(row)
            if key in sent:
                duplicate_send_keys += 1
                continue
            sent[key] = int(row["send_monotonic_ns"])
    matches = []
    stats = {"duplicate_send_keys": duplicate_send_keys}
    with Path(receiver_csv).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            stream = row["stream"]
            counts = stats.setdefault(stream, {"received": 0, "matched": 0})
            counts["received"] += 1
            send_ns = sent.get(_key(row))
            if send_ns is None:
                continue
            arrival_ns = int(row["arrival_monotonic_ns"])
            counts["matched"] += 1
            matches.append({
                "stream": stream,
                "arrival_ns": arrival_ns,
                "send_ns": send_ns,
                "latency_ns": arrival_ns - send_ns,
            })
    return matches, stats


def delivery_stats(sender_csv, receiver_csv, tail_s=0.5):
    # sent vs delivered per stream. "tail" = last tail_s sec of sending
    received = set()
    with Path(receiver_csv).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            received.add(_key(row))
    sent = []
    with Path(sender_csv).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            sent.append((row["stream"], int(row["send_monotonic_ns"]), _key(row) in received))
    stats = {}
    if not sent:
        return stats
    tail_start = max(send_ns for _, send_ns, _ in sent) - int(tail_s * 1e9)
    for stream, send_ns, delivered in sent:
        counts = stats.setdefault(stream, {"sent": 0, "delivered": 0,
                                           "tail_sent": 0, "tail_delivered": 0})
        counts["sent"] += 1
        counts["delivered"] += int(delivered)
        if send_ns >= tail_start:
            counts["tail_sent"] += 1
            counts["tail_delivered"] += int(delivered)
    return stats
