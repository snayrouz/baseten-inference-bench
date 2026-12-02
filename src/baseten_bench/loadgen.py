"""Async streaming load generator and per-request recorder.

Two load models:

- **closed loop**: ``concurrency`` workers each send the next request as soon
  as their previous one finishes. Measures capacity at a fixed number of
  in-flight requests.
- **open loop**: requests arrive on a seeded Poisson schedule at ``rate``
  requests per second, regardless of how fast the server answers. Measures
  latency under an offered load, including queueing.

Each request appends one ``type: request`` record; each level appends one
``type: level`` record with the client-health signals used to detect a
saturated load generator. All times are seconds from ``time.perf_counter``;
``t_start`` is relative to the run epoch and per-token times are relative to
the request's own start.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from . import prompts as P
from .common.budget import BudgetGuard
from .common.cost import gpu_time_cost, token_cost
from .common.http_stream import request
from .common.metrics import percentile
from .common.store import JsonlStore
from .targets import Target

CLIENT_NAME = "stdlib-http1"


@dataclass
class RunConfig:
    prompt_set: str = "short_chat"
    mode: str = "closed"  # closed | open
    levels: list[float] = field(default_factory=lambda: [1, 2, 4, 8, 16, 32, 64])
    requests_per_level: int = 0      # 0 -> max(min_requests, level * per_worker)
    per_worker: int = 4
    min_requests: int = 16
    warmup: int = 2                  # requests per level excluded from metrics
    cold_start: bool = True          # one lone request first, recorded separately
    open_max_inflight: int = 512     # client-side cap in open-loop mode
    request_timeout_s: float = 300.0
    seed: int = 1234
    temperature: float = 0.0
    abort_error_rate: float = 0.5    # stop the sweep when a level is mostly errors
    gpu_seconds_per_request_guess: float = 5.0  # planning only, gpu_hour targets


# --------------------------------------------------------------------- one request
async def stream_one(target: Target, prompt: P.Prompt, epoch: float, timeout: float,
                     temperature: float = 0.0,
                     request_fn: Callable = request) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": target.model, "messages": prompt.messages(), "stream": True,
        "stream_options": {"include_usage": True}, "max_tokens": prompt.max_tokens,
        "temperature": temperature, **target.extra_body,
    }
    rec: dict[str, Any] = {
        "type": "request", "request_id": uuid.uuid4().hex[:16], "prompt_set": prompt.set_name,
        "prompt_index": prompt.index, "prompt_words": prompt.words, "max_tokens": prompt.max_tokens,
        "status": None, "error": None, "usage": None, "usage_missing": None,
        "finish_reason": None, "incomplete_stream": None, "token_times": [],
        "first_token_s": None, "first_content_s": None, "end_s": None,
        "wall_start": time.time(),
    }
    t0 = time.perf_counter()
    rec["t_start"] = t0 - epoch
    done = False
    try:
        async with asyncio.timeout(timeout):
            async with request_fn("POST", target.chat_url, headers=target.headers(),
                                  json_body=body, read_timeout=timeout) as resp:
                rec["status"] = resp.status
                if resp.status != 200:
                    raw = (await resp.read())[:400]
                    rec["error"] = f"HTTP {resp.status}: {raw.decode('utf-8', 'replace')}"
                    rl = {k: v for k, v in resp.headers.items() if k.startswith("x-ratelimit")}
                    if rl:
                        rec["ratelimit"] = rl
                else:
                    async for line in resp.iter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            done = True
                            break
                        try:
                            obj = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("error"):
                            rec["error"] = f"stream error: {json.dumps(obj['error'])[:300]}"
                            break
                        if obj.get("usage"):
                            rec["usage"] = obj["usage"]
                        now = time.perf_counter() - t0
                        for ch in obj.get("choices") or []:
                            delta = ch.get("delta") or {}
                            content = delta.get("content")
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if content or reasoning or delta.get("tool_calls"):
                                rec["token_times"].append(round(now, 6))
                                if rec["first_token_s"] is None:
                                    rec["first_token_s"] = now
                                if content and rec["first_content_s"] is None:
                                    rec["first_content_s"] = now
                            if ch.get("finish_reason"):
                                rec["finish_reason"] = ch["finish_reason"]
    except TimeoutError:
        rec["error"] = f"timeout after {timeout}s"
    except Exception as exc:  # network errors are data, not crashes
        rec["error"] = f"{type(exc).__name__}: {exc}"[:400]
    rec["end_s"] = time.perf_counter() - t0
    if rec["status"] == 200:
        rec["usage_missing"] = rec["usage"] is None
        rec["incomplete_stream"] = not done and rec["finish_reason"] is None
        if rec["incomplete_stream"] and not rec["error"]:
            rec["error"] = "stream ended without [DONE] or finish_reason"
    rec["rate_limited"] = rec["status"] == 429
    rec["output_tokens"] = (rec["usage"] or {}).get("completion_tokens")
    rec["reasoning_tokens"] = ((rec["usage"] or {}).get("completion_tokens_details") or {}).get("reasoning_tokens")
    rec["input_tokens"] = (rec["usage"] or {}).get("prompt_tokens")
    rec["ok"] = rec["status"] == 200 and not rec["error"]
    return rec


# --------------------------------------------------------------------- client health
class LoopMonitor:
    """Detects a saturated load generator: event-loop lag and process CPU."""

    def __init__(self, interval: float = 0.005) -> None:
        self.interval = interval
        self.lags: list[float] = []
        self._task: asyncio.Task | None = None

    async def _run(self) -> None:
        while True:
            t = time.perf_counter()
            await asyncio.sleep(self.interval)
            self.lags.append(max(0.0, time.perf_counter() - t - self.interval))

    def __enter__(self) -> "LoopMonitor":
        self._wall0, self._cpu0 = time.perf_counter(), time.process_time()
        self._task = asyncio.get_running_loop().create_task(self._run())
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._task:
            self._task.cancel()
        wall = time.perf_counter() - self._wall0
        self.cpu_util = (time.process_time() - self._cpu0) / wall if wall > 0 else 0.0


SATURATION_RULES = {"loop_lag_p95_s": 0.010, "cpu_util": 0.85, "dispatch_lag_p95_s": 0.020}


def saturation_flags(loop_lag_p95: float | None, cpu_util: float,
                     dispatch_lag_p95: float | None, dropped: int) -> list[str]:
    flags = []
    if loop_lag_p95 is not None and loop_lag_p95 > SATURATION_RULES["loop_lag_p95_s"]:
        flags.append("event_loop_lag")
    if cpu_util > SATURATION_RULES["cpu_util"]:
        flags.append("client_cpu")
    if dispatch_lag_p95 is not None and dispatch_lag_p95 > SATURATION_RULES["dispatch_lag_p95_s"]:
        flags.append("open_loop_dispatch_lag")
    if dropped:
        flags.append("client_inflight_cap")
    return flags


# --------------------------------------------------------------------- spend
def estimate_level_cost(target: Target, prompts: list[P.Prompt], cfg: RunConfig, level: float) -> float:
    if target.pricing.mode == "per_token":
        tin, tout = P.estimate_tokens(prompts)
        return token_cost(tin, tout, target.pricing.input_per_m, target.pricing.output_per_m)
    if target.pricing.mode == "gpu_hour":
        conc = level if cfg.mode == "closed" else max(1.0, level * cfg.gpu_seconds_per_request_guess)
        secs = len(prompts) * cfg.gpu_seconds_per_request_guess / max(1.0, conc)
        return gpu_time_cost(target.pricing.hourly, secs)
    return 0.0


def actual_cost(target: Target, recs: list[dict], wall_s: float) -> float:
    if target.pricing.mode == "per_token":
        return sum(token_cost(r.get("input_tokens") or 0, r.get("output_tokens") or 0,
                              target.pricing.input_per_m, target.pricing.output_per_m) for r in recs)
    if target.pricing.mode == "gpu_hour":
        return gpu_time_cost(target.pricing.hourly, wall_s)
    return 0.0


# --------------------------------------------------------------------- runners
def level_requests(cfg: RunConfig, level: float) -> int:
    if cfg.requests_per_level:
        return cfg.requests_per_level
    return max(cfg.min_requests, int(level * cfg.per_worker))


async def _closed(target, prompts, level, cfg, epoch, rf) -> tuple[list[dict], list[float], int]:
    queue = list(enumerate(prompts))
    out: list[dict] = []

    async def worker() -> None:
        while queue:
            _, p = queue.pop(0)
            out.append(await stream_one(target, p, epoch, cfg.request_timeout_s, cfg.temperature, rf))

    await asyncio.gather(*(worker() for _ in range(int(level))))
    return out, [], 0


async def _open(target, prompts, rate, cfg, epoch, rf) -> tuple[list[dict], list[float], int]:
    rng = random.Random(f"arrivals:{cfg.seed}:{rate}")
    out: list[dict] = []
    tasks: list[asyncio.Task] = []
    lags: list[float] = []
    dropped = 0
    inflight = 0
    start = time.perf_counter()
    t_sched = 0.0

    async def fire(p: P.Prompt, lag: float) -> None:
        nonlocal inflight
        rec = await stream_one(target, p, epoch, cfg.request_timeout_s, cfg.temperature, rf)
        rec["dispatch_lag_s"] = lag
        out.append(rec)
        inflight -= 1

    for p in prompts:
        t_sched += rng.expovariate(rate)
        delay = start + t_sched - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        lag = time.perf_counter() - (start + t_sched)
        lags.append(lag)
        if inflight >= cfg.open_max_inflight:
            dropped += 1
            continue
        inflight += 1
        tasks.append(asyncio.create_task(fire(p, lag)))
    await asyncio.gather(*tasks)
    return out, lags, dropped


async def run_target(target: Target, cfg: RunConfig, store: JsonlStore, guard: BudgetGuard,
                     request_fn: Callable = request, log: Callable[[str], None] = print) -> list[dict]:
    """Run the whole sweep for one target. Returns the level summaries."""
    epoch = time.perf_counter()
    common = {"target": target.name, "target_kind": target.kind, "model": target.model,
              "mode": cfg.mode, "client": CLIENT_NAME}
    summaries: list[dict] = []
    seed_offset = 0

    if cfg.cold_start:
        p = P.build(cfg.prompt_set, 1, cfg.seed + 99_999)
        with guard.guard(estimate_level_cost(target, p, cfg, 1), f"{target.name}:cold") as ctx:
            t = time.perf_counter()
            rec = await stream_one(target, p[0], epoch, cfg.request_timeout_s, cfg.temperature, request_fn)
            ctx["actual_usd"] = actual_cost(target, [rec], time.perf_counter() - t)
        store.append({**rec, **common, "level": 0, "phase": "cold"}, target=target.name)
        log(f"  cold start: status={rec['status']} ttft={rec['first_token_s']}")

    for level in cfg.levels:
        n = level_requests(cfg, level)
        prompts = P.build(cfg.prompt_set, cfg.warmup + n, cfg.seed + seed_offset)
        seed_offset += 1
        warm, measured = prompts[:cfg.warmup], prompts[cfg.warmup:]
        est = estimate_level_cost(target, prompts, cfg, level)
        with guard.guard(est, f"{target.name}:{cfg.mode}:{level}") as ctx:
            t_level = time.perf_counter()
            runner = _closed if cfg.mode == "closed" else _open
            if warm:
                wrecs, _, _ = await (_closed(target, warm, min(level, len(warm)), cfg, epoch, request_fn)
                                     if cfg.mode == "closed" else runner(target, warm, level, cfg, epoch, request_fn))
                for r in wrecs:
                    store.append({**r, **common, "level": level, "phase": "warmup"}, target=target.name)
            with LoopMonitor() as mon:
                t_meas = time.perf_counter()
                recs, lags, dropped = await runner(target, measured, level, cfg, epoch, request_fn)
                meas_wall = time.perf_counter() - t_meas
            ctx["actual_usd"] = actual_cost(target, [*recs], time.perf_counter() - t_level)
        for r in recs:
            store.append({**r, **common, "level": level, "phase": "measure"}, target=target.name)
        lag_p95 = percentile(mon.lags, 95)
        disp_p95 = percentile(lags, 95) if lags else None
        errors = sum(1 for r in recs if not r["ok"])
        limited = sum(1 for r in recs if r.get("rate_limited"))
        summary = {"type": "level", **common, "prompt_set": cfg.prompt_set, "level": level,
                   "requests": len(recs), "errors": errors, "rate_limited": limited, "dropped": dropped,
                   "measure_wall_s": meas_wall, "loop_lag_p95_s": lag_p95,
                   "loop_lag_max_s": max(mon.lags) if mon.lags else None,
                   "client_cpu_util": mon.cpu_util, "dispatch_lag_p95_s": disp_p95,
                   "saturation": saturation_flags(lag_p95, mon.cpu_util, disp_p95, dropped),
                   "spend_usd": ctx["actual_usd"], "pricing": target.pricing.__dict__}
        store.append(summary, target=target.name)
        summaries.append(summary)
        log(f"  {cfg.mode} level={level}: {len(recs) - errors}/{len(recs)} ok, "
            f"wall={meas_wall:.1f}s, spend=${ctx['actual_usd']:.4f}"
            + (f", CLIENT SATURATED: {summary['saturation']}" if summary["saturation"] else ""))
        if recs and errors / len(recs) >= cfg.abort_error_rate:
            why = "account rate limit (HTTP 429)" if limited >= errors / 2 else "errors"
            log(f"  stopping sweep: {errors / len(recs):.0%} failed at level {level}, mostly {why}")
            break
    return summaries
