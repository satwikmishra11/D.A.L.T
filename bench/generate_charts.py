#!/usr/bin/env python3
"""Generates publication-ready PNG charts from saved bench/results/<ts>/ JSON/CSV outputs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import get_results_dir

plt.rcParams.update({
    "figure.dpi": 150,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "font.size": 9,
})


def chart_e1(out_dir: Path, charts_dir: Path) -> None:
    p = out_dir / "e1_single_worker.json"
    if not p.exists():
        return
    data = json.loads(p.read_text())
    rows = data["summary"]
    xs = [r["target_rps"] for r in rows]
    med = [r["achieved_rps_median"] for r in rows]
    yerr_lo = [max(0.0, r["achieved_rps_median"] - r["achieved_rps_min"]) for r in rows]
    yerr_hi = [max(0.0, r["achieved_rps_max"] - r["achieved_rps_median"]) for r in rows]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.2))
    ax1.plot(xs, xs, "--", color="gray", label="Target (100%)")
    ax1.plot(xs, [x * 0.95 for x in xs], ":", color="#ef4444", label="95% threshold")
    ax1.errorbar(xs, med, yerr=[yerr_lo, yerr_hi], fmt="o-", color="#2563eb", capsize=4, label="Achieved median (min/max)")
    ax1.set_title("E1: Single-Worker Throughput Ceiling (1 vCPU)")
    ax1.set_xlabel("Target RPS")
    ax1.set_ylabel("Achieved RPS (steady-state 10-60s)")
    ax1.legend()

    ax2.plot(xs, [r["p50_ms_median"] for r in rows], "o-", label="p50")
    ax2.plot(xs, [r["p95_ms_median"] for r in rows], "s-", label="p95")
    ax2.plot(xs, [r["p99_ms_median"] for r in rows], "^-", label="p99")
    ax2.plot(xs, [r["p999_ms_median"] for r in rows], "d-", label="p99.9")
    ax2.set_title("E1: Tail Latency vs Target RPS (CO-Corrected)")
    ax2.set_xlabel("Target RPS")
    ax2.set_ylabel("Latency (ms)")
    ax2.set_yscale("log")
    ax2.legend()

    fig.tight_layout()
    fig.savefig(charts_dir / "e1_single_worker.png")
    plt.close(fig)


def chart_e2(out_dir: Path, charts_dir: Path) -> None:
    p = out_dir / "e2_scaling.json"
    if not p.exists():
        return
    data = json.loads(p.read_text())
    rows = data["summary"]
    ceiling = data["single_worker_ceiling_rps"]
    ws = [r["workers"] for r in rows]
    med = [r["achieved_rps_median"] for r in rows]
    yerr_lo = [max(0.0, r["achieved_rps_median"] - r["achieved_rps_min"]) for r in rows]
    yerr_hi = [max(0.0, r["achieved_rps_max"] - r["achieved_rps_median"]) for r in rows]
    ideal = [w * ceiling for w in ws]
    eff = [r["scaling_efficiency_pct_median"] for r in rows]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.2))
    ax1.plot(ws, ideal, "--", color="gray", label="Ideal linear (N x ceiling)")
    ax1.errorbar(ws, med, yerr=[yerr_lo, yerr_hi], fmt="o-", color="#16a34a", capsize=4, label="Achieved median (min/max)")
    ax1.set_title("E2: Horizontal Scaling Throughput")
    ax1.set_xlabel("Workers")
    ax1.set_ylabel("Total Achieved RPS")
    ax1.set_xticks(ws)
    ax1.legend()

    ax2.bar([str(w) for w in ws], eff, color="#0284c7", alpha=0.85)
    ax2.axhline(90, linestyle="--", color="gray", alpha=0.6)
    ax2.set_title("E2: Scaling Efficiency (%)")
    ax2.set_xlabel("Workers")
    ax2.set_ylabel("Efficiency (%)")
    ax2.set_ylim(0, 115)

    fig.tight_layout()
    fig.savefig(charts_dir / "e2_scaling.png")
    plt.close(fig)


def chart_e3(out_dir: Path, charts_dir: Path) -> None:
    p = out_dir / "e3_accuracy.json"
    if not p.exists():
        return
    data = json.loads(p.read_text())
    comp = {r["metric"]: r for r in data["comparison"]}
    keys = ["p50_ms", "p90_ms", "p95_ms", "p99_ms", "p999_ms"]
    labels = ["p50", "p90", "p95", "p99", "p99.9"]
    dvals = [comp[k]["dalt_median"] for k in keys]
    ovals = [comp[k]["oha_median"] for k in keys]

    x = list(range(len(keys)))
    w = 0.36
    fig, ax = plt.subplots(figsize=(8, 4.2))
    ax.bar([i - w / 2 for i in x], dvals, width=w, label="D.A.L.T", color="#2563eb")
    ax.bar([i + w / 2 for i in x], ovals, width=w, label="oha (--latency-correction)", color="#f97316")
    ax.axhline(data["injected_latency_ms"], linestyle="--", color="gray", label="Injected target delay (50 ms)")
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_ylabel("Latency (ms)")
    ax.set_title(f"E3: Accuracy Cross-Check @ {data['target_rps']} RPS, 50 ms Injected Latency")
    ax.legend()

    fig.tight_layout()
    fig.savefig(charts_dir / "e3_accuracy.png")
    plt.close(fig)


def chart_e4(out_dir: Path, charts_dir: Path) -> None:
    p = out_dir / "e4_profiles.json"
    if not p.exists():
        return
    data = json.loads(p.read_text())
    summary = {r["profile"]: r for r in data["summary"]}
    ts_rows = data["timeseries"]

    fig, axes = plt.subplots(1, 3, figsize=(13.5, 4.0), sharey=False)
    for ax, pname, title in zip(axes, ["ramp_up", "spike", "burst"], ["Ramp-Up", "Spike", "Burst"]):
        prows = sorted([r for r in ts_rows if r["profile"] == pname], key=lambda r: r["second"])
        secs = [r["second"] for r in prows]
        planned = [r["planned_rps"] for r in prows]
        actual = [r["actual_rps_median"] for r in prows]
        amin = [r["actual_rps_min"] for r in prows]
        amax = [r["actual_rps_max"] for r in prows]
        mape = summary[pname]["mape_0_59_median_pct"]

        ax.plot(secs, planned, "--", color="#111827", linewidth=1.5, label="Planned RPS")
        ax.plot(secs, actual, "-", color="#2563eb", linewidth=1.5, label="Actual median RPS")
        ax.fill_between(secs, amin, amax, color="#2563eb", alpha=0.18, label="Min/Max")
        ax.set_title(f"{title} (MAPE={mape:.2f}%)")
        ax.set_xlabel("Elapsed Second")
        ax.set_ylabel("RPS")
        ax.legend(fontsize=7.5)

    fig.suptitle("E4: Dynamic Load Profile Fidelity (Planned vs Actual RPS)")
    fig.tight_layout()
    fig.savefig(charts_dir / "e4_profiles.png")
    plt.close(fig)


def chart_e5(out_dir: Path, charts_dir: Path) -> None:
    p = out_dir / "e5_control_plane.json"
    if not p.exists():
        return
    data = json.loads(p.read_text())
    rows = data["summary"]
    labels = [f"{int(r['ws_clients'])} WS" for r in rows]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.0))
    ax1.bar(labels, [r["ctrl_cpu_pct_median"] for r in rows], color="#7c3aed", alpha=0.85)
    ax1.set_title("E5: Controller CPU% vs WebSocket Fanout")
    ax1.set_ylabel("Controller CPU (%)")

    ax2.plot(labels, [r["e2e_raw_delay_p50_ms_median"] for r in rows], "o-", label="WorkerResult p50 (ms)")
    ax2.plot(labels, [r["e2e_raw_delay_p99_ms_median"] for r in rows], "^-", label="WorkerResult p99 (ms)")
    ax2.plot(labels, [r["e2e_stats_delay_p50_ms_median"] for r in rows], "s--", label="ScenarioStats p50 (ms)")
    ax2.set_title("E5: End-to-End Metric Delay (Emit -> WS Receipt)")
    ax2.set_ylabel("Delay (ms)")
    ax2.legend(fontsize=8)

    fig.tight_layout()
    fig.savefig(charts_dir / "e5_control_plane.png")
    plt.close(fig)


def chart_e6(out_dir: Path, charts_dir: Path) -> None:
    p = out_dir / "e6_admission.json"
    if not p.exists():
        return
    data = json.loads(p.read_text())
    trials = data["leader_election"]["trials"]
    ks = [t["kill_index"] for t in trials]
    fs = [t["failover_seconds"] for t in trials]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.0))
    grows = data["grpc"]["summary"]
    ax1.bar([f"c={r['concurrency']}" for r in grows], [r["rps_median"] for r in grows], color="#0d9488")
    ax1.set_title("E6: Go Admission gRPC Throughput (ghz)")
    ax1.set_ylabel("gRPC RPS")

    ax2.bar([str(k) for k in ks], fs, color="#dc2626", alpha=0.85)
    ax2.axhline(data["leader_election"]["failover_seconds_median"], linestyle="--", color="black",
                label=f"Median={data['leader_election']['failover_seconds_median']:.2f}s")
    ax2.set_title("E6: Leader Election Failover Time (10 Kills)")
    ax2.set_xlabel("Kill #")
    ax2.set_ylabel("Time to New Leader (s)")
    ax2.legend()

    fig.tight_layout()
    fig.savefig(charts_dir / "e6_admission.png")
    plt.close(fig)


def chart_e8(out_dir: Path, charts_dir: Path) -> None:
    p = out_dir / "e8_soak.json"
    if not p.exists():
        return
    data = json.loads(p.read_text())
    mins = data["minutes"]
    if not mins:
        return
    ms = [r["minute"] for r in mins]

    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(10, 8.2), sharex=True)
    ax1.plot(ms, [r["achieved_rps"] for r in mins], "o-", markersize=3, color="#2563eb", label="Achieved RPS")
    ax1.axhline(data["summary"]["target_rps"], linestyle="--", color="gray", label="Target RPS (70% ceiling)")
    ax1.set_ylabel("RPS")
    ax1.set_title("E8: 30-Minute Soak at 70% Measured Ceiling")
    ax1.legend()

    ax2.plot(ms, [r["p50_ms"] for r in mins], label="p50")
    ax2.plot(ms, [r["p95_ms"] for r in mins], label="p95")
    ax2.plot(ms, [r["p99_ms"] for r in mins], label="p99")
    ax2.plot(ms, [r["p999_ms"] for r in mins], label="p99.9")
    ax2.set_ylabel("Latency (ms)")
    ax2.legend()

    ax3.plot(ms, [r["controller_mem_mib_mean"] for r in mins], "s-", markersize=3, color="#7c3aed", label="Controller Mem (MiB)")
    ax3.plot(ms, [r["worker_mem_mib_mean"] for r in mins], "o-", markersize=3, color="#16a34a", label="Avg Worker Mem (MiB)")
    ax3.set_xlabel("Minute")
    ax3.set_ylabel("Memory (MiB)")
    ax3.legend()

    fig.tight_layout()
    fig.savefig(charts_dir / "e8_soak.png")
    plt.close(fig)


def main() -> None:
    out_dir = get_results_dir()
    charts_dir = out_dir / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    chart_e1(out_dir, charts_dir)
    chart_e2(out_dir, charts_dir)
    chart_e3(out_dir, charts_dir)
    chart_e4(out_dir, charts_dir)
    chart_e5(out_dir, charts_dir)
    chart_e6(out_dir, charts_dir)
    chart_e8(out_dir, charts_dir)
    print(f"[Charts] Generated PNGs in {charts_dir}")


if __name__ == "__main__":
    main()
