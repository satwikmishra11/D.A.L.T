#!/usr/bin/env python3
"""E4: Load profile fidelity (Ramp-up, Spike, Burst)."""

from __future__ import annotations

import math
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (
    DaltClient,
    TARGET_HOST_URL,
    TARGET_INTERNAL_URL,
    agg_stat,
    analyze_steady_state,
    collect_environment,
    compose_cmd,
    get_results_dir,
    write_csv,
    write_json,
)
import requests

DURATION_S = 60
REPEATS = 3


def planned_rps_at(profile: dict, sec: int, duration: int) -> float:
    ptype = profile["type"]
    init_rps = profile["initialRps"]
    targ_rps = profile.get("targetRps", 0)
    ramp_s = profile.get("rampUpSeconds", 0)
    if ptype == "CONSTANT":
        return float(targ_rps if targ_rps > 0 else init_rps)
    if ptype in ("RAMP", "RAMP_UP"):
        if ramp_s <= 0 or sec >= ramp_s:
            return float(targ_rps)
        return float(int(init_rps + (targ_rps - init_rps) * (sec / float(ramp_s))))
    if ptype == "SPIKE":
        mid = duration // 2
        if sec <= mid:
            return float(int(init_rps + (targ_rps - init_rps) * (sec / float(mid))))
        return float(int(targ_rps - (targ_rps - init_rps) * ((sec - mid) / float(duration - mid))))
    if ptype == "BURST":
        for b in profile.get("bursts") or []:
            if b["startSecond"] <= sec < b["startSecond"] + b["durationSeconds"]:
                return float(b["rps"])
        return float(init_rps)
    return float(init_rps)


def main() -> None:
    out_dir = get_results_dir()
    requests.post(f"{TARGET_HOST_URL}/_config", json={"fixed_latency_ms": 0.0, "error_rate": 0.0}, timeout=5)
    compose_cmd(["up", "-d", "--scale", "worker=1", "--no-recreate", "worker"])

    client = DaltClient()
    client.login()
    client.wait_for_idle_workers(1)
    env = collect_environment()

    profiles = {
        "ramp_up": {
            "type": "RAMP",
            "initialRps": 200,
            "targetRps": 2000,
            "rampUpSeconds": 40,
        },
        "spike": {
            "type": "SPIKE",
            "initialRps": 200,
            "targetRps": 2000,
            "rampUpSeconds": 0,
        },
        "burst": {
            "type": "BURST",
            "initialRps": 200,
            "targetRps": 200,
            "rampUpSeconds": 0,
            "bursts": [
                {"startSecond": 10, "durationSeconds": 10, "rps": 2000},
                {"startSecond": 35, "durationSeconds": 10, "rps": 2500},
            ],
        },
    }

    summary_rows = []
    timeseries_rows = []
    all_runs = {}

    for pname, prof in profiles.items():
        prof_runs = []
        per_sec_actuals: dict[int, list[float]] = {s: [] for s in range(DURATION_S)}

        for run_idx in range(1, REPEATS + 1):
            res = client.run_scenario_and_collect(
                name=f"E4-{pname}-r{run_idx}",
                target_url=TARGET_INTERNAL_URL,
                duration_seconds=DURATION_S,
                num_workers=1,
                load_profile=prof,
                sample_docker=False,
            )
            steady_all = analyze_steady_state(res["export"], warmup_s=0.0)
            actual_map = {b["second"]: float(b["requests"]) for b in steady_all["per_second"]}

            apes_full = []
            apes_post10 = []
            for s in range(DURATION_S):
                planned = planned_rps_at(prof, s, DURATION_S)
                actual = actual_map.get(s, 0.0)
                per_sec_actuals[s].append(actual)
                if planned > 0:
                    ape = abs(actual - planned) / planned * 100.0
                    apes_full.append(ape)
                    if s >= 10:
                        apes_post10.append(ape)

            mape_full = sum(apes_full) / len(apes_full) if apes_full else 0.0
            mape_post10 = sum(apes_post10) / len(apes_post10) if apes_post10 else 0.0
            prof_runs.append({
                "profile": pname,
                "run": run_idx,
                "mape_full_0_59_pct": mape_full,
                "mape_steady_10_59_pct": mape_post10,
                "raw_total_requests": steady_all["raw_total_requests"],
            })
            print(f"[E4] {pname} run={run_idx}: MAPE(0..59s)={mape_full:.2f}%, MAPE(10..59s)={mape_post10:.2f}%, total={steady_all['raw_total_requests']}")

        all_runs[pname] = prof_runs
        m_full = agg_stat([r["mape_full_0_59_pct"] for r in prof_runs])
        m_post = agg_stat([r["mape_steady_10_59_pct"] for r in prof_runs])
        summary_rows.append({
            "profile": pname,
            "mape_0_59_median_pct": m_full["median"],
            "mape_0_59_min_pct": m_full["min"],
            "mape_0_59_max_pct": m_full["max"],
            "mape_10_59_median_pct": m_post["median"],
            "mape_10_59_min_pct": m_post["min"],
            "mape_10_59_max_pct": m_post["max"],
        })

        for s in range(DURATION_S):
            planned = planned_rps_at(prof, s, DURATION_S)
            vals = per_sec_actuals[s]
            timeseries_rows.append({
                "profile": pname,
                "second": s,
                "planned_rps": planned,
                "actual_rps_median": statistics.median(vals),
                "actual_rps_min": min(vals),
                "actual_rps_max": max(vals),
                "ape_median_pct": abs(statistics.median(vals) - planned) / planned * 100.0 if planned > 0 else 0.0,
            })

    write_json(out_dir / "e4_profiles.json", {
        "environment": env,
        "profiles": profiles,
        "summary": summary_rows,
        "runs": all_runs,
        "timeseries": timeseries_rows,
    })
    write_csv(out_dir / "e4_profiles.csv", summary_rows)
    write_csv(out_dir / "e4_profiles_timeseries.csv", timeseries_rows)
    print("[E4] Done.")


if __name__ == "__main__":
    main()
