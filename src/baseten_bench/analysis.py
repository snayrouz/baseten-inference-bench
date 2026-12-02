"""Turn stored request records into per-level metrics and cost figures.

Definitions (all from raw ``type: request`` records with ``phase: measure``):

- **TTFT**: ``first_token_s``, the first streamed token of any kind (reasoning
  or content), measured from the moment the request is sent. Includes
  connection setup; see NOTES.md.
- **TPOT / inter-token latency**: per request,
  ``(last_token_time - first_token_time) / (output_tokens - 1)``, using the
  server's usage count. Chunk gaps are also reported, because a server may
  pack several tokens per chunk.
- **Per-request decode rate**: ``(output_tokens - 1) / (last - first)``.
- **Aggregate throughput**: total output tokens of successful requests divided
  by the measurement window (first request start to last request end).
- **Goodput**: successful requests per second that met *both* the TTFT target
  and the end-to-end target, if one is set.
- **Cost per 1M output tokens**: GPU-hour targets use
  ``price_per_hour / (3600 * aggregate_tokens_per_s) * 1e6``; per-token targets
  use the billed input and output tokens divided by output tokens, so the
  figure includes prompt cost.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from .common.cost import cost_per_million_tokens, token_cost
from .common.metrics import error_rate, percentile, summarize, throughput


@dataclass
class SLO:
    ttft_s: float = 1.0
    e2e_s: float | None = None


def _tpot(r: dict) -> float | None:
    tt, n = r.get("token_times") or [], r.get("output_tokens")
    if len(tt) < 2 or not n or n < 2:
        return None
    return (tt[-1] - tt[0]) / (n - 1)


def _gaps(r: dict) -> list[float]:
    tt = r.get("token_times") or []
    return [b - a for a, b in zip(tt, tt[1:])]


def level_metrics(recs: list[dict], pricing: dict[str, Any], slo: SLO) -> dict[str, Any]:
    ok = [r for r in recs if r.get("ok")]
    window = (max(r["t_start"] + r["end_s"] for r in recs) - min(r["t_start"] for r in recs)) if recs else 0.0
    out_tokens = sum(r.get("output_tokens") or 0 for r in ok)
    in_tokens = sum(r.get("input_tokens") or 0 for r in ok)
    agg_tps = throughput(out_tokens, window)
    ttft = summarize(r["first_token_s"] for r in ok)
    tpot = summarize(_tpot(r) for r in ok)
    gaps = [g for r in ok for g in _gaps(r)]
    decode = [1 / t for t in (_tpot(r) for r in ok) if t]
    good = sum(1 for r in ok if r["first_token_s"] is not None and r["first_token_s"] <= slo.ttft_s
               and (slo.e2e_s is None or r["end_s"] <= slo.e2e_s))
    mode = pricing.get("mode")
    if mode == "gpu_hour":
        hourly = pricing.get("price_per_hour", 0) * pricing.get("replicas", 1)
        cpm = cost_per_million_tokens(hourly, agg_tps)
    elif mode == "per_token" and out_tokens:
        cpm = token_cost(in_tokens, out_tokens, pricing["input_per_m"], pricing["output_per_m"]) / out_tokens * 1e6
    else:
        cpm = None
    return {
        "requests": len(recs), "ok": len(ok), "error_rate": error_rate(len(recs) - len(ok), len(recs)),
        "rate_limited": sum(1 for r in recs if r.get("rate_limited")),
        "content_tokens_seen": sum(1 for r in ok if r.get("first_content_s") is not None),
        "usage_missing": sum(1 for r in ok if r.get("usage_missing")),
        "ttft_p50": ttft["p50"], "ttft_p95": ttft["p95"], "ttft_p99": ttft["p99"],
        "tpot_p50": tpot["p50"], "tpot_p95": tpot["p95"], "tpot_p99": tpot["p99"],
        "chunk_gap_p50": percentile(gaps, 50), "chunk_gap_p99": percentile(gaps, 99),
        "decode_tps_p50": percentile(decode, 50),
        "e2e_p50": percentile((r["end_s"] for r in ok), 50),
        "e2e_p95": percentile((r["end_s"] for r in ok), 95),
        "agg_output_tps": agg_tps, "rps": throughput(len(ok), window),
        "goodput_rps": throughput(good, window), "goodput_frac": (good / len(recs)) if recs else None,
        "window_s": window, "output_tokens": out_tokens, "input_tokens": in_tokens,
        "cost_per_m_output": cpm,
    }


def aggregate(records: Iterable[dict], slo: SLO | None = None) -> list[dict[str, Any]]:
    """One row per (target, prompt_set, mode, level) with metrics and saturation flags."""
    slo = slo or SLO()
    reqs: dict[tuple, list[dict]] = defaultdict(list)
    levels: dict[tuple, dict] = {}
    cold: dict[str, list[float]] = defaultdict(list)
    for r in records:
        key = (r.get("target"), r.get("prompt_set"), r.get("mode"), r.get("level"))
        if r.get("type") == "level":
            levels[key] = r
        elif r.get("type") == "request" and r.get("phase") == "measure":
            reqs[key].append(r)
        elif r.get("type") == "request" and r.get("phase") == "cold" and r.get("ok"):
            cold[r["target"]].append(r["first_token_s"])
    rows = []
    for key in sorted(reqs, key=lambda k: tuple(str(x) for x in k[:3]) + (float(k[3]),)):
        lv = levels.get(key, {})
        m = level_metrics(reqs[key], lv.get("pricing") or {}, slo)
        rows.append({"target": key[0], "prompt_set": key[1], "mode": key[2], "level": key[3], **m,
                     "client_saturated": bool(lv.get("saturation")),
                     "saturation": ",".join(lv.get("saturation") or []),
                     "cold_ttft": max(cold[key[0]]) if cold.get(key[0]) else None,
                     "spend_usd": lv.get("spend_usd")})
    return rows


def cheapest_by_level(rows: list[dict]) -> list[dict[str, Any]]:
    """For each (prompt_set, mode, level): the cheapest target per 1M output tokens."""
    best: dict[tuple, dict] = {}
    for r in rows:
        if r["cost_per_m_output"] is None or r["ok"] == 0:
            continue
        k = (r["prompt_set"], r["mode"], r["level"])
        if k not in best or r["cost_per_m_output"] < best[k]["cost_per_m_output"]:
            best[k] = r
    return [{"prompt_set": k[0], "mode": k[1], "level": k[2], "cheapest": v["target"],
             "cost_per_m_output": v["cost_per_m_output"]} for k, v in sorted(best.items(), key=lambda kv: (kv[0][0], kv[0][1], float(kv[0][2])))]


def crossovers(rows: list[dict]) -> list[dict[str, Any]]:
    """Where the cheapest target changes between adjacent load levels.

    The crossover load is estimated by intersecting the two cost curves in
    log-log space between the bracketing levels, because GPU-hour cost falls
    roughly as 1/throughput and the sweep is geometric. The bracketing levels
    are the measured evidence; the interpolated value is approximate.
    """
    import math
    out = []
    by_shape: dict[tuple, dict[float, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    for r in rows:
        if r["cost_per_m_output"] is not None and r["ok"]:
            by_shape[(r["prompt_set"], r["mode"])][float(r["level"])][r["target"]] = r["cost_per_m_output"]
    for (ps, mode), lv in by_shape.items():
        levels = sorted(lv)
        for a, b in zip(levels, levels[1:]):
            common = set(lv[a]) & set(lv[b])
            if len(common) < 2:
                continue
            win_a = min(common, key=lambda t: lv[a][t])
            win_b = min(common, key=lambda t: lv[b][t])
            if win_a == win_b:
                continue
            # difference of log-costs is linear in log(level) under the log-log model
            da = math.log(lv[a][win_a]) - math.log(lv[a][win_b])
            db = math.log(lv[b][win_a]) - math.log(lv[b][win_b])
            la, lb = math.log(a), math.log(b)
            x = math.exp(la + (lb - la) * (da / (da - db))) if da != db else math.sqrt(a * b)
            out.append({"prompt_set": ps, "mode": mode, "from": win_a, "to": win_b,
                        "between": f"{a:g}–{b:g}", "approx_level": x})
    return out


def break_even_tps(gpu_price_per_hour: float, token_price_per_m: float) -> float:
    """Aggregate output tok/s at which a GPU-hour deployment matches a per-token
    price: solve price_h / (3600 * tps) * 1e6 = p  ->  tps = price_h * 1e6 / (3600 * p)."""
    if token_price_per_m <= 0:
        return float("inf")
    return gpu_price_per_hour * 1e6 / (3600 * token_price_per_m)
