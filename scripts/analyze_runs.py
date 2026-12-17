#!/usr/bin/env python3
"""crunches finished runs into summary/aggregate csvs + plots. no rerunning anything"""

import argparse
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

from packet_latency import delivery_stats, match_packets


CONTROLLERS = ("fixed", "reactive", "proactive")
GROUP_KEYS = ["scenario", "feedback_interval_ms", "controller", "policy_variant"]


def group_keys(summary):
    # only group by feedback interval if the matrix actually varies it
    if summary["feedback_interval_ms"].nunique() > 1:
        return list(GROUP_KEYS)
    return [key for key in GROUP_KEYS if key != "feedback_interval_ms"]
METRICS = (
    "audio_interruption_count",
    "audio_interruption_duration_s",
    "video_stall_count",
    "video_stall_duration_s",
    "video_packet_loss_rate",
    "audio_packet_loss_rate",
    "video_bitrate_median_bps",
    "video_bitrate_p95_bps",
    "switch_count",
    "feedback_delay_median_ms",
    "feedback_delay_p95_ms",
    "feedback_gap_count",
    "quality_reduction_duration_s",
    "quality_reduction_fraction",
    "first_reduction_time_s",
    "recovery_time_s",
    "warning_lead_time_s",
    "false_alarm",
    "unnecessary_quality_reduction",
    "forecast_fired",
    "forecast_false_alarm",
)

# latency cols, only exist if the run had the sender pkt log on
LATENCY_METRICS = (
    "audio_latency_median_ms",
    "audio_latency_p95_ms",
    "audio_latency_max_ms",
    "video_latency_median_ms",
    "video_latency_p95_ms",
    "video_latency_max_ms",
    "latency_matched_fraction",
    "audio_latency_min_ms",
    "video_latency_min_ms",
    "latency_floor_ms",
    "latency_floor_ok",
    "audio_latency_bound_ms",
    "audio_latency_bound_ok",
    "audio_delivery_loss_rate",
    "video_delivery_loss_rate",
    "tail_delivered_ok",
)

# audio p95 can be at most this much over the max netem delay if audio priority is working
AUDIO_LATENCY_MARGIN_MS = 10.0


def scenario_delay_floor_ms(scenarios_path, scenario):
    # min netem delay = nothing can show up faster than this
    data = json.loads(Path(scenarios_path).read_text(encoding="utf-8"))["scenarios"][scenario]
    return min(float(stage["delay_ms"]) for stage in data["stages"])


def scenario_delay_ceiling_ms(scenarios_path, scenario):
    data = json.loads(Path(scenarios_path).read_text(encoding="utf-8"))["scenarios"][scenario]
    return max(float(stage["delay_ms"]) for stage in data["stages"])


def latency_metrics(run_dir, config, scenarios_path=None):
    if not config.get("instrumentation", {}).get("sender_packet_log", False):
        return {}
    matches, stats = match_packets(run_dir / "sender-packets.csv",
                                   run_dir / "receiver-packets.csv")
    frame = pd.DataFrame(matches)
    result = {}
    for stream in ("audio", "video"):
        values = frame.loc[frame["stream"] == stream, "latency_ns"] / 1e6 if not frame.empty else pd.Series(dtype=float)
        result[f"{stream}_latency_median_ms"] = percentile(values, 0.50)
        result[f"{stream}_latency_p95_ms"] = percentile(values, 0.95)
        result[f"{stream}_latency_max_ms"] = float(values.max()) if not values.empty else math.nan
        result[f"{stream}_latency_min_ms"] = float(values.min()) if not values.empty else math.nan
    fractions = [
        stats[stream]["matched"] / stats[stream]["received"]
        for stream in ("audio", "video")
        if stats.get(stream, {}).get("received")
    ]
    result["latency_matched_fraction"] = min(fractions) if fractions else math.nan
    delivery = delivery_stats(run_dir / "sender-packets.csv", run_dir / "receiver-packets.csv")
    for stream in ("audio", "video"):
        counts = delivery.get(stream)
        result[f"{stream}_delivery_loss_rate"] = (
            1 - counts["delivered"] / counts["sent"] if counts and counts["sent"] else math.nan)
    result["tail_delivered_ok"] = int(all(
        delivery.get(stream, {}).get("tail_delivered", 0) > 0 for stream in ("audio", "video")))
    if scenarios_path is not None:
        floor = scenario_delay_floor_ms(scenarios_path, config["network"]["scenario"])
        result["latency_floor_ms"] = floor
        result["latency_floor_ok"] = int(
            result["audio_latency_min_ms"] >= floor and result["video_latency_min_ms"] >= floor)
        bound = scenario_delay_ceiling_ms(scenarios_path, config["network"]["scenario"]) + AUDIO_LATENCY_MARGIN_MS
        result["audio_latency_bound_ms"] = bound
        result["audio_latency_bound_ok"] = int(result["audio_latency_p95_ms"] <= bound)
    else:
        result["latency_floor_ms"] = math.nan
        result["latency_floor_ok"] = math.nan
        result["audio_latency_bound_ms"] = math.nan
        result["audio_latency_bound_ok"] = math.nan
    return result


def percentile(series, q):
    values = pd.to_numeric(series, errors="coerce").dropna()
    return float(values.quantile(q)) if not values.empty else math.nan


def load_run(run_dir, expected_run_id, expected_phase="evaluation"):
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    if meta.get("status") != "complete" or meta.get("run_id") != expected_run_id:
        raise ValueError(f"{run_dir}: metadata is not a complete matching run")
    if config.get("phase") != expected_phase:
        raise ValueError(f"{run_dir}: expected {expected_phase} phase, found {config.get('phase')}")
    validation = json.loads((run_dir / "run-validation.json").read_text(encoding="utf-8"))
    if validation.get("status") != "valid":
        raise ValueError(f"{run_dir}: run validation is not valid")
    return config


def read_csv(run_dir, name):
    path = run_dir / name
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"{run_dir}: missing or empty {name}")
    return pd.read_csv(path)


def scenario_onset(scenario_path, scenario):
    data = json.loads(scenario_path.read_text(encoding="utf-8"))["scenarios"][scenario]
    severe = [
        float(stage["at_s"])
        for stage in data["stages"]
        if float(stage["rate_kbit"]) <= 500
    ]
    return min(severe) if severe else math.nan


def analyze_one(run_dir, result, scenarios_path, expected_phase="evaluation"):
    run_id = result["run_path"].rstrip("/").split("/")[-1]
    config = load_run(run_dir, run_id, expected_phase)
    controller = config["controller"]
    scenario = config["network"]["scenario"]
    packets = read_csv(run_dir, "receiver-packets.csv")
    events = read_csv(run_dir, "receiver-events.csv")
    feedback = read_csv(run_dir, "sender-feedback.csv")
    decisions = read_csv(run_dir, "controller-decisions.csv")

    packets["packet_bytes"] = pd.to_numeric(packets["packet_bytes"], errors="coerce")
    packets["sequence_gap"] = pd.to_numeric(packets["sequence_gap"], errors="coerce")
    packets["reordered"] = pd.to_numeric(packets["reordered"], errors="coerce")
    packet_counts = packets.groupby("stream").size()
    gap_counts = packets.groupby("stream")["sequence_gap"].sum()
    loss_denominator = packet_counts + gap_counts

    audio_events = events[events["event"] == "audio_interruption_proxy"]
    video_events = events[events["event"] == "video_stall_proxy"]
    audio_duration = pd.to_numeric(
        audio_events.get("observed_gap_ns", pd.Series(dtype=float)), errors="coerce"
    ).sum() / 1e9
    video_duration = pd.to_numeric(
        video_events.get("observed_gap_ns", pd.Series(dtype=float)), errors="coerce"
    ).sum() / 1e9

    feedback = feedback.sort_values("measurement_monotonic_ns").copy()
    feedback["measurement_monotonic_ns"] = pd.to_numeric(
        feedback["measurement_monotonic_ns"], errors="coerce"
    )
    feedback["feedback_delay_ns"] = pd.to_numeric(feedback["feedback_delay_ns"], errors="coerce")
    feedback["video_bytes"] = pd.to_numeric(feedback["video_bytes"], errors="coerce")
    feedback["video_bps"] = (
        feedback["video_bytes"].diff() * 8
        / (feedback["measurement_monotonic_ns"].diff() / 1e9)
    )
    feedback = feedback[feedback["video_bps"].notna() & (feedback["video_bps"] >= 0)]
    feedback_gap_count = max(
        0,
        int(pd.to_numeric(read_csv(run_dir, "sender-feedback.csv")["feedback_sequence"]).diff().fillna(1).sub(1).clip(lower=0).sum()),
    )

    decisions = decisions.sort_values("decision_monotonic_ns").copy()
    decisions["decision_monotonic_ns"] = pd.to_numeric(decisions["decision_monotonic_ns"], errors="coerce")
    decisions["changed"] = pd.to_numeric(decisions["changed"], errors="coerce").fillna(0)
    first_measurement = pd.to_numeric(
        read_csv(run_dir, "sender-feedback.csv")["measurement_monotonic_ns"], errors="coerce"
    ).min()
    decision_time_s = (decisions["decision_monotonic_ns"] - first_measurement) / 1e9
    changed = decisions[decisions["changed"] > 0].copy()
    changed_time_s = decision_time_s.loc[changed.index]
    reductions = changed[changed["quality"].isin(["medium", "low"])]
    reduction_time_s = decision_time_s.loc[reductions.index]
    duration_s = float(config["media"]["duration_s"])
    reduction_duration_s = 0.0
    if not decisions.empty:
        for index, row in decisions.iterrows():
            if row["quality"] not in ("medium", "low"):
                continue
            start = max(0.0, float(decision_time_s.loc[index]))
            later = decision_time_s[decision_time_s > decision_time_s.loc[index]]
            end = min(duration_s, float(later.iloc[0]) if not later.empty else duration_s)
            reduction_duration_s += max(0.0, end - start)
    onset = scenario_onset(scenarios_path, scenario)
    first_reduction = float(reduction_time_s.min()) if not reduction_time_s.empty else math.nan
    first_reduction_reason = (
        str(reductions.loc[reduction_time_s.idxmin(), "reason"])
        if not reduction_time_s.empty else ""
    )
    lead = onset - first_reduction if not math.isnan(onset) and not math.isnan(first_reduction) else math.nan
    recovered = decisions[
        (decision_time_s > first_reduction)
        & (decisions["quality"].isin(["high"]))
        & (decisions["changed"] > 0)
    ] if not math.isnan(first_reduction) else decisions.iloc[0:0]
    recovery_time = (
        float(decision_time_s.loc[recovered.index].min() - first_reduction)
        if not recovered.empty else math.nan
    )
    false_alarm_window_s = 6.0
    severe_within_window = (
        not math.isnan(onset)
        and not math.isnan(first_reduction)
        and onset >= first_reduction
        and onset - first_reduction <= false_alarm_window_s
    )
    before_severe = math.isnan(onset) or first_reduction < onset
    false_alarm = int(
        controller == "proactive"
        and not math.isnan(first_reduction)
        and before_severe
        and not severe_within_window
    )
    unnecessary = int(
        controller == "proactive"
        and not math.isnan(first_reduction)
        and before_severe
        and not severe_within_window
    )

    return {
        "run_id": run_id,
        "matrix_id": config.get("matrix_id", ""),
        "repeat": config.get("repeat", ""),
        "controller": controller,
        "policy_variant": config.get("policy_variant", "primary"),
        "feedback_interval_ms": int(config.get("feedback_interval_ms", 1000)),
        "phase": config.get("phase", ""),
        "scenario": scenario,
        "priority_profile": config["network"].get("priority_profile", ""),
        "duration_s": duration_s,
        "audio_interruption_count": int(len(audio_events)),
        "audio_interruption_duration_s": float(audio_duration),
        "video_stall_count": int(len(video_events)),
        "video_stall_duration_s": float(video_duration),
        "video_packet_loss_rate": float(gap_counts.get("video", 0) / loss_denominator.get("video", math.nan)),
        "audio_packet_loss_rate": float(gap_counts.get("audio", 0) / loss_denominator.get("audio", math.nan)),
        "video_bitrate_median_bps": percentile(feedback["video_bps"], 0.50),
        "video_bitrate_p95_bps": percentile(feedback["video_bps"], 0.95),
        "switch_count": int(len(changed)),
        "feedback_delay_median_ms": percentile(feedback["feedback_delay_ns"], 0.50) / 1e6,
        "feedback_delay_p95_ms": percentile(feedback["feedback_delay_ns"], 0.95) / 1e6,
        "feedback_gap_count": feedback_gap_count,
        "quality_reduction_duration_s": reduction_duration_s,
        "quality_reduction_fraction": reduction_duration_s / duration_s,
        "first_reduction_time_s": first_reduction,
        "first_reduction_reason": first_reduction_reason,
        "forecast_fired": int(first_reduction_reason == "forecast_decline"),
        # strict version: only forecast_decline cuts count. false_alarm is the looser one
        "forecast_false_alarm": int(false_alarm and first_reduction_reason == "forecast_decline"),
        "recovery_time_s": recovery_time,
        "warning_lead_time_s": lead,
        "false_alarm": false_alarm,
        "unnecessary_quality_reduction": unnecessary,
        **latency_metrics(run_dir, config, scenarios_path),
    }


def plot_metric(summary, metric, output):
    data = summary.dropna(subset=[metric])
    if data.empty:
        return
    fig, ax = plt.subplots(figsize=(10, 5))
    data.boxplot(column=metric, by=group_keys(summary),
                 ax=ax, grid=False)
    ax.set_title(metric.replace("_", " ").title())
    ax.set_xlabel("Scenario / controller")
    ax.set_ylabel(metric.replace("_", " "))
    fig.suptitle("")
    fig.tight_layout()
    fig.savefig(output, dpi=160)
    plt.close(fig)


def _range(values):
    values = values.dropna()
    return (values.min(), values.max()) if not values.empty else (math.nan, math.nan)


def proactive_vs_reactive(summary, min_lead_s=1.0):
    # proactive vs reactive per scenario. no stats tests (too few repeats) -
    # better/worse only if the ranges don't overlap, and "helped" also needs
    # proactive to cut >= min_lead_s earlier
    if not {"proactive", "reactive"} <= set(summary["controller"]):
        return []
    outcomes = [
        ("audio_interruption_count", "audio interruption proxies"),
        ("video_stall_count", "video stall proxies"),
        ("video_stall_duration_s", "video stall duration (s)"),
        ("video_packet_loss_rate", "video loss rate"),
        ("quality_reduction_fraction", "quality reduction fraction"),
    ]
    lines = [
        "## Proactive versus reactive",
        "",
        "Descriptive, per scenario, using run-level repeats (no pooling across scenarios, no significance test). "
        "For each outcome, lower is better; proactive is called better or worse only when its repeat range does not overlap reactive's. "
        f"A helped/hurt/mixed verdict requires the proactive median first reduction to precede reactive's by at least {min_lead_s:.2f} s; otherwise outcome differences cannot be credited to prediction. "
        "Proactive false alarms count against proactive only when it acted earlier; the false-alarm definition does not apply to reactive. "
        "This comparison rule was added after the primary matrix was collected and is a reporting convention, not a predeclared hypothesis test.",
        "",
        "| Scenario | Repeats (P/R) | Median first reduction P - R (s) | Proactive forecast fired | Proactive false alarms | Separable differences (P vs R) |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    verdicts = {}
    cell_keys = [key for key in group_keys(summary) if key in ("scenario", "feedback_interval_ms")]
    for cell, group in summary.groupby(cell_keys):
        cell = cell if isinstance(cell, tuple) else (cell,)
        scenario = cell[0] if len(cell) == 1 else f"{cell[0]} @ {cell[1]} ms"
        pro = group[group["controller"] == "proactive"]
        rea = group[group["controller"] == "reactive"]
        if pro.empty or rea.empty:
            continue
        lead = pro["first_reduction_time_s"].median() - rea["first_reduction_time_s"].median()
        separable = []
        better = worse = 0
        for column, label in outcomes:
            p_lo, p_hi = _range(pro[column])
            r_lo, r_hi = _range(rea[column])
            if any(math.isnan(v) for v in (p_lo, p_hi, r_lo, r_hi)):
                continue
            if p_hi < r_lo:
                separable.append(f"{label}: better")
                better += label != "quality reduction fraction"
            elif p_lo > r_hi:
                separable.append(f"{label}: worse")
                worse += 1
        false_alarms = int(pro["false_alarm"].sum())
        worse += false_alarms > 0
        acted_earlier = not math.isnan(lead) and lead <= -min_lead_s
        if not acted_earlier:
            # if proactive didn't actually cut earlier, prediction gets no credit
            # false alarms only exist for proactive, so don't call it worse if reactive cut too
            verdicts[scenario] = (
                "no earlier action; proactive reductions are false alarms under the declared rule"
                if false_alarms else "no earlier action (inconclusive)"
            )
        elif better and not worse:
            verdicts[scenario] = "helped"
        elif worse and not better:
            verdicts[scenario] = "hurt"
        elif better and worse:
            verdicts[scenario] = "mixed"
        else:
            verdicts[scenario] = "inconclusive"
        lead_text = "" if math.isnan(lead) else f"{lead:+.3f}"
        lines.append(
            f"| {scenario} | {len(pro)}/{len(rea)} | {lead_text} | "
            f"{int(pro['forecast_fired'].sum())}/{len(pro)} | {false_alarms}/{len(pro)} | "
            f"{'; '.join(separable) if separable else 'none'} |"
        )
    lines.extend(["", "Scenario verdicts under the rule above:", ""])
    lines.extend(f"- {scenario}: **{verdict}**" for scenario, verdict in verdicts.items())
    lines.extend([
        "",
        "A median first-reduction difference near zero means the proactive controller did not act measurably earlier than the reactive controller in that scenario; "
        "in that case any outcome difference cannot be attributed to earlier warning.",
        "",
    ])
    return lines


def latency_lines(summary):
    if not set(LATENCY_METRICS) <= set(summary.columns):
        return []
    keys = group_keys(summary)
    table = summary.groupby(keys, as_index=False)[list(LATENCY_METRICS)].median()
    lines = [
        "## One-way packet latency",
        "",
        "Per-packet latency is receiver udpsrc arrival minus sender udpsink handoff on the shared host monotonic clock (`docs/metrics.md`). Each cell is the median across repeats of the run-level statistic. It is network-path latency including shaping queues, not capture-to-render latency. Lost packets are excluded, not imputed.",
        "",
        "| Scenario | Controller | Policy variant | Audio median ms | Audio p95 ms | Audio max ms | Video median ms | Video p95 ms | Video max ms | Min matched fraction |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in table.itertuples(index=False):
        lines.append(
            f"| {row.scenario}{f' @ {row.feedback_interval_ms} ms' if 'feedback_interval_ms' in keys else ''} | {row.controller} | {row.policy_variant} | "
            f"{row.audio_latency_median_ms:.2f} | {row.audio_latency_p95_ms:.2f} | {row.audio_latency_max_ms:.2f} | "
            f"{row.video_latency_median_ms:.2f} | {row.video_latency_p95_ms:.2f} | {row.video_latency_max_ms:.2f} | "
            f"{row.latency_matched_fraction:.4f} |"
        )
    failed_floor = summary.loc[summary["latency_floor_ok"] != 1, "run_id"].tolist()
    lines.extend([
        "",
        f"Validity check (D2 L0): {len(summary) - len(failed_floor)}/{len(summary)} runs have minimum audio and video latency at or above the scenario's smallest configured NetEm delay."
        + (f" Failing runs: {', '.join(failed_floor)}. Latency comparisons must not be interpreted until this is explained." if failed_floor else ""),
        "",
    ])
    failed_tail = summary.loc[summary["tail_delivered_ok"] != 1, "run_id"].tolist()
    lines.extend([
        f"Tail-delivery check (D4 A0c): {len(summary) - len(failed_tail)}/{len(summary)} runs delivered at least one audio and one video packet sent in the sender's final 0.5 s."
        + (f" Failing runs: {', '.join(failed_tail)}." if failed_tail else ""),
        "",
    ])
    delivery = summary.groupby(keys, as_index=False)[["audio_delivery_loss_rate", "video_delivery_loss_rate"]].median()
    lines.extend([
        "Delivery loss (sent packets never received, from the sender log; median across repeats):",
        "",
        "| Scenario | Controller | Policy variant | Audio delivery loss | Video delivery loss |",
        "| --- | --- | --- | ---: | ---: |",
    ])
    for row in delivery.itertuples(index=False):
        lines.append(
            f"| {row.scenario}{f' @ {row.feedback_interval_ms} ms' if 'feedback_interval_ms' in keys else ''} | {row.controller} | {row.policy_variant} | "
            f"{row.audio_delivery_loss_rate:.4f} | {row.video_delivery_loss_rate:.4f} |")
    lines.append("")
    failed_audio = summary.loc[summary["audio_latency_bound_ok"] != 1, "run_id"].tolist()
    lines.extend([
        f"Audio-protection check (D3 A0): {len(summary) - len(failed_audio)}/{len(summary)} runs have audio p95 latency at most {AUDIO_LATENCY_MARGIN_MS:.0f} ms above the scenario's largest configured NetEm delay."
        + (f" Failing runs: {', '.join(failed_audio)}." if failed_audio else ""),
        "",
    ])
    return lines


def write_report(summary, aggregate, output, manifest, min_lead_s=1.0, title="Milestone 7 analysis"):
    keys = group_keys(summary)
    has_latency = set(LATENCY_METRICS) <= set(summary.columns)
    comparison = (
        summary.groupby(keys, as_index=False)[
            [
                "audio_interruption_count",
                "video_stall_count",
                "video_packet_loss_rate",
                "quality_reduction_fraction",
                "false_alarm",
            ]
        ].mean()
    )
    variants = sorted(summary.loc[summary["controller"] == "proactive", "policy_variant"].unique())
    findings = []
    if len(variants) > 1:
        findings.append(
            "The sweep does not establish one-way latency: feedback delay is the only latency-related quantity available and remains a control-path proxy."
        )
        for scenario, group in comparison[comparison["controller"] == "proactive"].groupby("scenario"):
            stall_min = group["video_stall_count"].min()
            tied = sorted(group.loc[group["video_stall_count"] == stall_min, "policy_variant"])
            findings.append(
                f"{scenario}: fewest mean video-stall proxies ({stall_min:.2f}) for "
                f"{', '.join(tied)}; quality-reduction fraction ranged "
                f"{group['quality_reduction_fraction'].min():.3f}-{group['quality_reduction_fraction'].max():.3f} "
                f"across variants and mean false-alarm rate ranged "
                f"{group['false_alarm'].min():.2f}-{group['false_alarm'].max():.2f}. This is a tradeoff, not a composite QoE result."
            )
    proactive_lines = proactive_vs_reactive(summary, min_lead_s)
    lines = [
        f"# {title}",
        "",
        f"Input manifest: `{manifest}`. Phase: `{summary['phase'].iloc[0]}`. Runs are summarized at run level; packet and feedback rows are not treated as independent replicates.",
        "",
        "## Metric interpretation",
        "",
        "- Audio interruptions and video stalls are conservative decoded-buffer gap proxies, not proof of audible silence or visible freeze.",
        "- Packet loss is cumulative RTP sequence-gap count divided by received packets plus gaps.",
        ("- One-way packet latency is reported (sender udpsink handoff to receiver udpsrc arrival, same-host monotonic clock); capture-to-render latency is not."
         if has_latency else
         "- Latency is not reported: the available artifacts contain arrival timing and feedback delay, not synchronized capture-to-render timestamps."),
        "- Video bitrate is the receiver feedback byte-rate estimate; requested encoder bitrate is not substituted for delivered rate.",
        "- Warning lead time is approximate: controller decision time is measured from the first feedback measurement in a run and compared with the configured severe stage onset.",
        "",
        "## Results",
        "",
        "The generated `summary.csv` is the authoritative run-level table and `aggregate.csv` contains mean, median, standard deviation, and repeat count by scenario/controller/policy variant. Inspect each scenario separately; the matrix is not a license to pool scenarios.",
        "",
        "| Scenario | Controller | Policy variant | Audio interruption proxies | Video stall proxies | Video loss rate | Quality reduction fraction | False-alarm rate |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in comparison.itertuples(index=False):
        lines.append(
            f"| {row.scenario}{f' @ {row.feedback_interval_ms} ms' if 'feedback_interval_ms' in keys else ''} | {row.controller} | {row.policy_variant} | "
            f"{row.audio_interruption_count:.2f} | {row.video_stall_count:.2f} | "
            f"{row.video_packet_loss_rate:.4f} | {row.quality_reduction_fraction:.3f} | "
            f"{row.false_alarm:.2f} |"
        )
    lines.extend([
        "",
        "No composite QoE score is used. Audio continuity, packet loss, video stalls, bitrate, switching, feedback delay, and quality reduction remain separate primary/supporting outcomes.",
        "",
        *latency_lines(summary),
        *proactive_lines,
        *(["### Sensitivity findings", "", *[f"- {finding}" for finding in findings], ""] if findings else []),
        "## Limitations and conclusion",
        "",
        ("This analysis can identify whether proactive runs show fewer continuity proxies or lower loss at the cost of earlier quality reduction. One-way packet latency is measured on the network path; capture-to-render latency is not."
         if has_latency else
         "This analysis can identify whether proactive runs show fewer continuity proxies or lower loss at the cost of earlier quality reduction, but it cannot establish one-way end-to-end latency from these artifacts.") + " A proactive reduction in a scenario without a severe capacity stage (stable, loss-only) counts as a false alarm under the declared definition. Sudden drops also limit what any causal predictor can anticipate.",
        "",
        "Sensitivity variants are exploratory and post-primary: they must not replace the frozen primary comparison. The forecast threshold and observation window are recorded in each run's policy variant.",
        "",
        "Every row in `summary.csv` contains a run ID and can be traced to the manifest and its preserved run directory.",
    ])
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scenarios", type=Path, default=Path("scenarios/network_scenarios.json"))
    parser.add_argument("--min-lead-s", type=float, default=1.0,
                        help="minimum proactive-before-reactive lead for a helped/hurt/mixed verdict")
    parser.add_argument("--title", default="Milestone 7 analysis")
    parser.add_argument("--phase", choices=("evaluation", "followup", "pilot"), default="evaluation",
                        help="every run must have this phase; pilot data is never analyzed by default")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    results = manifest.get("results", [])
    if not results:
        raise SystemExit("manifest has no results")
    invalid = [r for r in results if r.get("returncode") != 0 or r.get("validation_returncode") != 0 or not r.get("run_path")]
    if invalid:
        raise SystemExit(f"refusing to analyze {len(invalid)} incomplete or invalid manifest result(s)")
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    for result in results:
        rows.append(analyze_one(Path(result["run_path"]), result, args.scenarios, args.phase))
    summary = pd.DataFrame(rows).sort_values(["scenario", "feedback_interval_ms", "controller", "repeat"])
    summary.to_csv(output / "summary.csv", index=False, na_rep="")
    metrics = list(METRICS)
    if set(LATENCY_METRICS) <= set(summary.columns):
        metrics.extend(LATENCY_METRICS)
    aggregate = (
        summary.groupby(group_keys(summary), as_index=False)[metrics]
        .agg(["mean", "median", "std", "count"])
    )
    aggregate.columns = [
        *group_keys(summary),
        *[f"{metric}_{stat}" for metric in metrics for stat in ("mean", "median", "std", "count")],
    ]
    aggregate.to_csv(output / "aggregate.csv", index=False, na_rep="")
    for metric in ("audio_interruption_count", "video_stall_count", "video_packet_loss_rate",
                   "video_bitrate_median_bps", "quality_reduction_fraction",
                   "warning_lead_time_s"):
        plot_metric(summary, metric, output / f"{metric}.png")
    if set(LATENCY_METRICS) <= set(summary.columns):
        for metric in ("audio_latency_p95_ms", "video_latency_p95_ms"):
            plot_metric(summary, metric, output / f"{metric}.png")
    write_report(summary, aggregate, output, args.manifest, args.min_lead_s, args.title)
    print(json.dumps({"runs": len(summary), "output": str(output), "status": "complete"}))


if __name__ == "__main__":
    main()
