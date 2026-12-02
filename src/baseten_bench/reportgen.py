"""Regenerate the benchmark report from stored JSONL only.

    python -m baseten_bench.cli report --in 'results/raw/*.jsonl' --out results/published

Writes ``report.md``, ``summary.csv`` and PNG charts. Every row carries the
run IDs it was computed from, and the report lists each input file with its
SHA-256, so any number can be traced back to raw records.
"""
from __future__ import annotations

import csv
import hashlib
import time
from collections import defaultdict
from pathlib import Path

from .analysis import SLO, aggregate, cheapest_by_level, crossovers
from .common.report import fmt, line_chart, markdown_table
from .common.store import _expand, read_jsonl

COLS = ["target", "level", "ok", "error_rate", "rate_limited", "ttft_p50", "ttft_p95", "ttft_p99", "tpot_p50",
        "tpot_p95", "agg_output_tps", "goodput_rps", "cost_per_m_output", "client_saturated"]
HEAD = {"level": "load", "ok": "ok reqs", "error_rate": "err", "rate_limited": "429s", "ttft_p50": "TTFT p50 s",
        "ttft_p95": "TTFT p95 s", "ttft_p99": "TTFT p99 s", "tpot_p50": "ITL p50 s",
        "tpot_p95": "ITL p95 s", "agg_output_tps": "agg tok/s", "goodput_rps": "goodput rps",
        "cost_per_m_output": "$ / 1M out", "client_saturated": "client sat."}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _recommend(rows: list[dict], ps: str, mode: str, slo: SLO) -> str:
    rs = [r for r in rows if r["prompt_set"] == ps and r["mode"] == mode and r["ok"]]
    if not rs:
        return "No successful measurements."
    lo = min(float(r["level"]) for r in rs)
    hi = max(float(r["level"]) for r in rs)
    low = [r for r in rs if float(r["level"]) == lo]
    fastest = min(low, key=lambda r: r["ttft_p95"] or float("inf"))
    priced = [r for r in rs if float(r["level"]) == hi and r["cost_per_m_output"] is not None]
    parts = [f"At the lightest load ({lo:g}), **{fastest['target']}** had the lowest p95 TTFT "
             f"({fmt(fastest['ttft_p95'])} s)."]
    if priced:
        cheap = min(priced, key=lambda r: r["cost_per_m_output"])
        parts.append(f"At the heaviest load measured ({hi:g}), **{cheap['target']}** was cheapest at "
                     f"${fmt(cheap['cost_per_m_output'])} per 1M output tokens.")
    meeting = [r for r in rs if r["ttft_p95"] is not None and r["ttft_p95"] <= slo.ttft_s]
    if meeting:
        top = max(meeting, key=lambda r: float(r["level"]))
        parts.append(f"The highest load that kept p95 TTFT within {slo.ttft_s:g} s was {top['level']:g} "
                     f"on {top['target']}.")
    if any(r["client_saturated"] for r in rs):
        parts.append("Some levels flagged a saturated load generator; treat those rows as lower bounds.")
    return " ".join(parts)


def generate(inputs: str | list[str], out_dir: str | Path, slo: SLO | None = None,
             title: str = "Inference benchmark") -> Path:
    slo = slo or SLO()
    files = _expand(inputs)
    if not files:
        raise SystemExit(f"no input files match {inputs!r}")
    records = list(read_jsonl(files))
    rows = aggregate(records, slo)
    run_ids: dict[tuple, set] = defaultdict(set)
    for r in records:
        if r.get("type") == "request" and r.get("phase") == "measure":
            run_ids[(r["target"], r["prompt_set"], r["mode"], r["level"])].add(r["run_id"])
    for row in rows:
        row["run_ids"] = ",".join(sorted(run_ids[(row["target"], row["prompt_set"], row["mode"], row["level"])]))

    out = Path(out_dir)
    (out / "charts").mkdir(parents=True, exist_ok=True)
    with open(out / "summary.csv", "w", newline="") as fh:
        if rows:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    targets = sorted({r["target"] for r in rows})
    models = sorted({str(r.get("model")) for r in records if r.get("type") == "level"})
    dates = sorted({time.strftime("%Y-%m-%d", time.gmtime(r["ts"])) for r in records if "ts" in r})
    lines = [f"# {title}", "",
             f"Generated {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} from stored records only. "
             "These are measurements of one setup on the dates shown, not general claims about any product.", "",
             "## Setup", "",
             f"- Run dates (UTC): {', '.join(dates)}",
             f"- Targets: {', '.join(targets)}",
             f"- Models: {', '.join(models)}",
             f"- Client: {', '.join(sorted({str(r.get('client')) for r in records if r.get('type') == 'level'}))}"
             " (connection setup included in TTFT)",
             f"- SLO used for goodput: TTFT ≤ {slo.ttft_s:g} s" + (f", end-to-end ≤ {slo.e2e_s:g} s" if slo.e2e_s else ""),
             "- Region: Model API region is not pinned; dedicated region as listed in each target file", "",
             "Load is concurrency (closed loop) or arrival rate in requests/s (open loop).", ""]

    for ps in sorted({r["prompt_set"] for r in rows}):
        for mode in sorted({r["mode"] for r in rows if r["prompt_set"] == ps}):
            sub = [r for r in rows if r["prompt_set"] == ps and r["mode"] == mode]
            xl = "concurrency" if mode == "closed" else "arrival rate (req/s)"
            lines += [f"## {ps} — {mode} loop", "", _recommend(rows, ps, mode, slo), "",
                      markdown_table(sub, COLS, HEAD)]
            for metric, label, fname, logy in [("ttft_p95", "p95 TTFT (s)", "latency", False),
                                               ("agg_output_tps", "aggregate output tok/s", "throughput", False),
                                               ("cost_per_m_output", "$ per 1M output tokens", "cost", True)]:
                series = {t: [(float(r["level"]), r[metric]) for r in sub if r["target"] == t] for t in targets}
                series = {k: v for k, v in series.items() if v}
                png = line_chart(series, out / "charts" / f"{ps}-{mode}-{fname}.png",
                                 f"{ps}: {label} vs {xl}", xl, label, logx=True, logy=logy)
                if png:
                    lines.append(f"![{label}](charts/{png.name})")
            lines.append("")

    cheap = cheapest_by_level(rows)
    lines += ["## Cheapest target at each load", "",
              markdown_table(cheap, ["prompt_set", "mode", "level", "cheapest", "cost_per_m_output"]) if cheap else "_no priced rows_\n"]
    xs = crossovers(rows)
    lines += ["## Cost crossovers", "",
              markdown_table(xs) if xs else "No crossover between adjacent load levels in these runs.\n"]
    cold = sorted({(r["target"], r["cold_ttft"]) for r in rows if r.get("cold_ttft") is not None})
    if cold:
        lines += ["## First request of each run (cold or idle path)", "",
                  markdown_table([{"target": t, "ttft_s": v} for t, v in cold]), ""]
    lines += ["## Provenance", "", "Inputs:", ""]
    lines += [f"- `{f.name}` sha256:{_sha(f)}" for f in files]
    lines += ["", "Per-row run IDs are in `summary.csv` (`run_ids` column)."]
    report = out / "report.md"
    report.write_text("\n".join(lines) + "\n")
    return report
