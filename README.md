# proactive vs reactive bitrate adaptation

Sender/receiver over RTP/UDP in two network namespaces, with tc (HTB + NetEm) on the sender side.
It compares three controllers: fixed, reactive and proactive.

This README is the full procedure to reproduce the paper's results: build, network setup,
the two experiment matrices (E4 and F4), validation, analysis, and the reference numbers to
compare against.

## requirements

Tested on:

| | version |
|---|---|
| OS | Ubuntu 24.04.3 LTS, Linux kernel 7.0 |
| compiler | g++ 13.3.0, CMake 3.28.3 |
| GStreamer | 1.24.2 (system packages) |
| Python | system Python 3.12 for the experiment scripts (standard library only); any Python 3 with pandas + matplotlib for analysis (tested with pandas 2.3.3, matplotlib 3.11.0) |

You need root (`sudo`) for the network namespaces and `tc`. Everything runs on one host:
sender and receiver share the host's monotonic clock, which is what makes one-way packet
latency measurable without clock synchronization.

The x264 encoder comes from `gstreamer1.0-plugins-ugly`. If you use conda, its GStreamer
can shadow the system one in your shell. The binaries link the system libraries and the
experiments run under `sudo` (no conda on root's PATH), so this only matters if you run
`gst-inspect-1.0` yourself.

## 1. install and build

```bash
sudo apt install -y build-essential cmake pkg-config iproute2 \
  gstreamer1.0-tools gstreamer1.0-plugins-{base,good,bad,ugly} gstreamer1.0-libav \
  libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev
pip install pandas matplotlib          # analysis only

cmake -S . -B build && cmake --build build   # binaries end up in bin/
```

If you move or rename this folder, delete `build/` and run the two `cmake` commands again
(CMake stores absolute paths in `build/`).

## 2. create the network path

```bash
sudo ./scripts/netns_path.sh --apply
sudo ip netns exec pac-sender ping -c 3 10.77.0.2     # should get 3 replies
```

This creates `pac-sender` (10.77.0.1) and `pac-receiver` (10.77.0.2) joined by a veth pair.
`--apply` refuses to run if those namespaces already exist; run `--cleanup` first in that case.
Run `./scripts/netns_path.sh` with no arguments to print the commands without running them.

## 3. run the experiments

Both matrices use the settings from the paper. The seed fixes the shuffled (counterbalanced)
run order.

**E4: 5 scenarios x 3 controllers x 3 repeats = 45 runs, 12 s of media each (about 15 min)**

```bash
sudo python3 scripts/run_matrix.py --config experiments/default.json \
  --repeats 3 --seed 1401 --phase evaluation --priority-profile htb
```

**F4: gradual_ramp x 3 controllers x {1000, 250} ms feedback x 3 repeats = 18 runs, 18 s of media each (about 8 min)**

```bash
sudo python3 scripts/run_matrix.py --config experiments/default.json \
  --scenarios gradual_ramp --feedback-intervals-ms 1000 250 --duration-s 18 \
  --repeats 3 --seed 1402 --phase followup --priority-profile htb
```

F4 is the paper's main result (proactive vs reactive on a slow capacity ramp), so run both.

Each run gets its own folder in `runs/`, and each matrix writes a manifest
`runs/matrix-<timestamp>-<seed>.json` listing its runs. Add `--dry-run` to see the job order
without running anything. Results are never overwritten: rerunning creates new run folders
and a new manifest.

When you are done:

```bash
sudo ./scripts/netns_path.sh --cleanup
```

## 4. validate the runs

Every run must report `"status": "valid"` before you analyze it:

```bash
for d in runs/2*/; do python3 scripts/validate_run.py "$d"; done
```

## 5. analyze

Replace `<E4 manifest>` and `<F4 manifest>` with the paths from step 3
(`ls runs/matrix-*-1401.json runs/matrix-*-1402.json`).

```bash
python3 scripts/analyze_runs.py --manifest <E4 manifest> \
  --output analysis/e4 --scenarios scenarios/network_scenarios.json \
  --title "E4: final evaluation, primary scenarios"

python3 scripts/analyze_runs.py --manifest <F4 manifest> \
  --output analysis/f4 --scenarios scenarios/network_scenarios.json \
  --phase followup --min-lead-s 0.5 \
  --title "F4: final evaluation, capacity ramp"
```

`--min-lead-s 0.5` is what the paper used for F4: proactive only gets credit (a
helped/hurt/mixed verdict in `report.md`) if its first quality reduction comes at least
0.5 s before reactive's. The default is 1.0 s.

Each output folder gets `summary.csv` (one row per run), `aggregate.csv` (mean/median/std per
scenario x controller, and per feedback interval for F4), plots and `report.md`.

## 6. compare with the paper

Reference values are the means over 3 repeats from the paper's runs (the `_mean` columns of
`video_latency_p95_ms`, `audio_latency_p95_ms`, `video_stall_duration_s`,
`video_packet_loss_rate` and `quality_reduction_fraction` in `aggregate.csv`). Latency is
one-way network-path packet latency (handoff to the sender socket → arrival at the receiver),
not capture-to-render latency. Stall time is a decoded-buffer proxy, not a measured
playback freeze.

**F4, gradual_ramp (main result)**

| feedback | controller | video p95 latency (ms) | audio p95 latency (ms) | video stall (s) | video loss | time at reduced quality |
|---|---|---|---|---|---|---|
| 1000 ms | fixed | 2128 | 22.6 | 10.33 | 0.114 | 0.00 |
| 1000 ms | reactive | 1561 | 23.6 | 7.23 | 0.064 | 0.50 |
| 1000 ms | proactive | 1280 | 23.0 | 6.40 | 0.054 | 0.55 |
| 250 ms | fixed | 2099 | 22.5 | 10.95 | 0.116 | 0.00 |
| 250 ms | reactive | 1389 | 23.0 | 5.87 | 0.058 | 0.49 |
| 250 ms | proactive | 1235 | 22.7 | 5.14 | 0.048 | 0.53 |

**E4, primary scenarios**

| scenario | controller | video p95 latency (ms) | audio p95 latency (ms) | video stall (s) | video loss | time at reduced quality |
|---|---|---|---|---|---|---|
| stable | fixed | 27.3 | 7.3 | 0.00 | 0.000 | 0.00 |
| stable | reactive | 27.8 | 7.0 | 0.00 | 0.000 | 0.00 |
| stable | proactive | 27.4 | 7.1 | 0.00 | 0.000 | 0.00 |
| gradual_decline | fixed | 1611 | 101.4 | 5.10 | 0.052 | 0.00 |
| gradual_decline | reactive | 1421 | 101.4 | 4.18 | 0.028 | 0.32 |
| gradual_decline | proactive | 1431 | 101.2 | 4.05 | 0.029 | 0.32 |
| abrupt_drop | fixed | 1943 | 101.5 | 5.26 | 0.082 | 0.00 |
| abrupt_drop | reactive | 1563 | 101.6 | 4.21 | 0.035 | 0.49 |
| abrupt_drop | proactive | 1547 | 101.4 | 4.22 | 0.036 | 0.49 |
| loss | fixed | 41.9 | 22.9 | 0.59 | 0.029 | 0.00 |
| loss | reactive | 25.2 | 23.0 | 0.00 | 0.031 | 0.92 |
| loss | proactive | 25.9 | 22.4 | 0.12 | 0.032 | 0.89 |
| fluctuating | fixed | 1320 | 101.0 | 2.97 | 0.035 | 0.00 |
| fluctuating | reactive | 266 | 100.9 | 0.33 | 0.006 | 0.63 |
| fluctuating | proactive | 205 | 101.0 | 0.49 | 0.005 | 0.69 |

What to expect when you rerun: run IDs, timestamps and exact values will differ (real
network emulation, real encoder, shared CPU). The controller ordering within each scenario
and the audio latencies should reproduce. Single numbers can move by a few percent;
`fluctuating` varies the most from run to run (paper std about 125 ms on video p95).
With n = 3 per cell, single comparisons are weak evidence, so compare the pattern rather
than individual cells.

## provenance

Each run folder has `meta.json` with the full effective config, tool versions, start/end
times and the Git commit (`git rev-parse HEAD`). Commit before running so that field
names a real commit.

## what's where

- `src/`: sender (decode -> x264 -> RTP, plus the controllers), receiver (logs every packet and sends feedback)
- `scripts/`: netns setup, tc timeline, single run, matrix, validation, analysis
- `experiments/`: run config + frozen controller policy
- `scenarios/`: the network timelines
- `media_samples/`: the 720p clip every run uses
