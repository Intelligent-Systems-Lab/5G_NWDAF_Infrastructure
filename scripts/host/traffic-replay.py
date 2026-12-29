#!/usr/bin/env python3
"""Write the traffic that each UPF replays for the UEs of its tracking areas.

Every UE is on calls until its area changes; from then on the area watches a live
stream or broadcasts one. Runs in the PyMTLF project environment, which has numpy.
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
from pathlib import Path

import numpy as np

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]

# Tracking areas 000001 to 000004, two per UPF.
AREAS = ("A1", "A2", "B1", "B2")
UES_PER_AREA = 3
UPF_AREAS = {"upf-a": ("A1", "A2"), "upf-b": ("B1", "B2")}
UPF_SUBNETS = {"upf-a": "10.60.0.", "upf-b": "10.61.0."}
AREA_SCALE = {"A1": 1.0, "A2": 0.95, "B1": 1.05, "B2": 0.97}
LIVE_ACTIVITY = {"A1": "watching", "A2": "broadcasting", "B1": "broadcasting", "B2": "watching"}
# The UEs of one area change one after another.
UE_STAGGER_SECONDS = 15

# Bytes per second of one UE.
CALL_UPLINK = 60000
CALL_DOWNLINK = 80000
CALL_SWING = 0.15
CALL_PERIOD_SECONDS = 120
NOISE = 0.08
# A live stream swells and ebbs once a cycle above its trough.
STREAM_TROUGH = 60000
STREAM_PEAK = 600000
STREAM_PEAK_NOISE = 0.10
STREAM_CYCLE_SECONDS = 60
STREAM_CYCLE_JITTER_SECONDS = 0.5
# The other direction of a stream: acknowledgements plus a floor.
STREAM_REVERSE_RATIO = 0.04
STREAM_REVERSE_FLOOR = 10000


def _noise(rng: np.random.Generator, sigma: float, size: int) -> np.ndarray:
    return rng.lognormal(-sigma * sigma / 2, sigma, size)


def _call(rng: np.random.Generator, seconds: int, scale: float, phase: float) -> np.ndarray:
    """(seconds, [uplink, downlink]) of one UE on a call."""
    swing = 1 + CALL_SWING * np.sin(2 * np.pi * np.arange(seconds) / CALL_PERIOD_SECONDS + phase)
    rates = (CALL_UPLINK, CALL_DOWNLINK)
    return np.column_stack([rate * scale * swing * _noise(rng, NOISE, seconds) for rate in rates])


def _stream_cycles(rng: np.random.Generator, seconds: int) -> np.ndarray:
    """The start of every cycle; the UEs of an area follow the same stream."""
    starts, now = [], float(rng.uniform(0, STREAM_CYCLE_SECONDS))
    while now < seconds:
        starts.append(now)
        now += rng.normal(STREAM_CYCLE_SECONDS, STREAM_CYCLE_JITTER_SECONDS)
    return np.asarray(starts)


def _watching(
    rng: np.random.Generator, seconds: int, scale: float, starts: np.ndarray
) -> np.ndarray:
    """(seconds, [uplink, downlink]) of one UE watching a live stream."""
    downlink = np.full(seconds, float(STREAM_TROUGH))
    times = np.arange(seconds)
    stops = np.append(starts[1:], starts[-1] + STREAM_CYCLE_SECONDS)
    for start, stop in zip(starts, stops, strict=True):
        t = times[(times >= start) & (times < stop)]
        peak = STREAM_PEAK * _noise(rng, STREAM_PEAK_NOISE, 1)
        downlink[t] += peak * 0.5 * (1 - np.cos(2 * np.pi * (t - start) / (stop - start)))
    downlink *= scale * _noise(rng, NOISE, seconds)
    uplink = (downlink * STREAM_REVERSE_RATIO + STREAM_REVERSE_FLOOR) * _noise(rng, NOISE, seconds)
    return np.column_stack([uplink, downlink])


def area_traffic(seed: int, area: str, seconds: int, switch_at: int | None = None) -> np.ndarray:
    """Bytes per second of one area as (UEs, seconds, [uplink, downlink]).

    The first UE changes from calls to the area's live activity at switch_at and each
    further UE 15 seconds after the one before; None keeps them all on calls.
    """
    rng = np.random.default_rng([seed, AREAS.index(area)])
    phase = rng.uniform(0, 2 * np.pi)
    starts = _stream_cycles(rng, seconds)
    ues = []
    for index in range(UES_PER_AREA):
        scale = AREA_SCALE[area] * rng.uniform(0.9, 1.1)
        traffic = _call(rng, seconds, scale, phase + rng.normal(0, 0.2))
        if switch_at is not None:
            stream = _watching(rng, seconds, scale, starts)
            if LIVE_ACTIVITY[area] == "broadcasting":
                stream = stream[:, ::-1]
            cut = switch_at + index * UE_STAGGER_SECONDS
            traffic = np.where((np.arange(seconds) < cut)[:, None], traffic, stream)
        ues.append(traffic)
    return np.stack(ues)


def replay_rows(
    seed: int,
    upf: str,
    *,
    history_seconds: int,
    switch_seconds: dict[str, int],
    live_seconds: int,
) -> list[tuple[float, str, int, str]]:
    """(ts, direction, len, ue_ip) rows of the UEs behind one UPF.

    switch_seconds holds each area's change in seconds of live time. The UPF counts
    a row at exactly the breaking time as history, so every second after the first is
    written half a second late and no sample is split at that boundary.
    """
    seconds = history_seconds + live_seconds
    ues = np.concatenate(
        [
            area_traffic(seed, area, seconds, history_seconds + switch_seconds[area])
            for area in UPF_AREAS[upf]
        ]
    )
    volumes = np.rint(ues).astype(np.int64).tolist()
    rows = []
    for second in range(seconds):
        timestamp = second + 0.5 if second else 0.0
        for index, series in enumerate(volumes):
            address = f"{UPF_SUBNETS[upf]}{index + 1}"
            uplink, downlink = series[second]
            rows.append((timestamp, "0", uplink, address))
            rows.append((timestamp, "1", downlink, address))
    return rows


def write_dataset(
    directory: Path, rows: list[tuple[float, str, int, str]], *, history_seconds: int
) -> None:
    """The traffic.parquet and file.json that one UPF replays."""
    directory.mkdir(parents=True, exist_ok=True)
    table = directory.resolve() / "traffic.csv"
    with table.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(rows)
    subprocess.run(
        (
            "go",
            "run",
            str(SCRIPTS / "write_parquet.go"),
            str(table),
            str(table.with_suffix(".parquet")),
        ),
        cwd=ROOT / "NFs" / "upf",
        check=True,
    )
    table.unlink()
    (directory / "file.json").write_text(
        json.dumps({"breaking time": history_seconds}) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--history-seconds", required=True, type=int)
    parser.add_argument("--live-seconds", required=True, type=int)
    parser.add_argument("--change-a-seconds", required=True, type=int)
    parser.add_argument("--change-b-seconds", required=True, type=int)
    args = parser.parse_args()
    changes = {"A": args.change_a_seconds, "B": args.change_b_seconds}
    for upf in UPF_AREAS:
        rows = replay_rows(
            args.seed,
            upf,
            history_seconds=args.history_seconds,
            switch_seconds={area: changes[area[0]] for area in AREAS},
            live_seconds=args.live_seconds,
        )
        write_dataset(args.output / upf, rows, history_seconds=args.history_seconds)


if __name__ == "__main__":
    main()
