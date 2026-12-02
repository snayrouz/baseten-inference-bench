"""Command line entry point.

    bench estimate --target targets/model-api-gpt-oss-120b.yaml --prompt-set short_chat
    bench run      --target targets/model-api-gpt-oss-120b.yaml --prompt-set short_chat --approve-spend
    bench report   --in 'results/raw/*.jsonl' --out results/published
    bench teardown [--action delete]
    bench smoke
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from . import prompts as P
from .analysis import SLO
from .common.budget import BudgetGuard, cap_from_env
from .common.report import markdown_table
from .common.store import JsonlStore, new_run_id
from .loadgen import RunConfig, estimate_level_cost, level_requests, run_target
from .reportgen import generate
from .targets import load
from .teardown import record_created, teardown

LEDGER = Path("results/spend_ledger.jsonl")
DEFAULT_LEVELS = "1,2,4,8,16,32,64"


def _cfg(a: argparse.Namespace) -> RunConfig:
    return RunConfig(prompt_set=a.prompt_set, mode=a.mode,
                     levels=[float(x) for x in a.levels.split(",")],
                     requests_per_level=a.requests_per_level, per_worker=a.per_worker,
                     min_requests=a.min_requests, warmup=a.warmup, seed=a.seed,
                     cold_start=not a.no_cold_start, request_timeout_s=a.timeout)


def plan(targets, cfg: RunConfig) -> list[dict]:
    rows = []
    for t in targets:
        if cfg.cold_start:
            rows.append({"target": t.name, "level": "cold", "requests": 1,
                         "est_usd": estimate_level_cost(t, P.build(cfg.prompt_set, 1, cfg.seed), cfg, 1)})
        for lv in cfg.levels:
            n = level_requests(cfg, lv) + cfg.warmup
            ps = P.build(cfg.prompt_set, n, cfg.seed)
            rows.append({"target": t.name, "level": lv, "requests": n,
                         "est_usd": estimate_level_cost(t, ps, cfg, lv)})
    return rows


def cmd_estimate(a: argparse.Namespace) -> int:
    targets = [load(p) for p in a.target]
    rows = plan(targets, _cfg(a))
    total = sum(r["est_usd"] for r in rows)
    print(markdown_table(rows, headers={"est_usd": "est. USD (upper bound)"}, digits=4))
    print(f"total requests: {sum(r['requests'] for r in rows)}, estimated spend: ${total:.4f}, "
          f"cap (MAX_SPEND_USD): ${cap_from_env():.2f}")
    return 0


async def _run(a: argparse.Namespace) -> int:
    targets = [load(p) for p in a.target]
    cfg = _cfg(a)
    run_id = new_run_id(cfg.prompt_set)
    raw = Path(a.out) / f"{run_id}.jsonl"
    guard = BudgetGuard(ledger_path=LEDGER, approved=a.approve_spend or None)
    needs_teardown = a.teardown_after and any(t.kind in ("dedicated", "custom_server") for t in targets)
    print(f"run {run_id} -> {raw} (cap ${guard.cap:.2f}, already spent ${guard.spent:.4f})")
    try:
        for t in targets:
            print(f"target {t.name} [{t.kind}] {cfg.mode} loop over {cfg.levels}")
            store = JsonlStore(raw, run_id=run_id, target=t.name)
            await run_target(t, cfg, store, guard)
    finally:
        if needs_teardown:
            print("teardown (finally path):")
            for r in await teardown(a.teardown_action):
                print(f"  {r['method']} {r['path']} -> {r['status']} {r['error'] or ''}")
        print(f"cumulative spend ${guard.spent:.4f} of ${guard.cap:.2f}")
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    path = generate(a.inputs, a.out, SLO(a.ttft_slo, a.e2e_slo), title=a.title)
    print(f"report -> {path}")
    return 0


def cmd_teardown(a: argparse.Namespace) -> int:
    res = asyncio.run(teardown(a.action))
    if not res:
        print("nothing recorded in results/created_resources.jsonl")
    for r in res:
        print(f"{r['method']} {r['path']} -> {r['status']} {r['error'] or ''}")
    return 1 if any(r["error"] for r in res) else 0


def cmd_deploy(a: argparse.Namespace) -> int:
    from .deploy import deploy
    guard = BudgetGuard(ledger_path=LEDGER, approved=a.approve_spend or None)
    resolved = deploy(a.config, a.target, guard, a.est_hours)
    print(f"deployed; resolved target -> {resolved} (recorded in results/created_resources.jsonl)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bench", description="Streaming LLM load generator and cost model")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def run_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--target", action="append", required=True, help="target file; repeatable")
        p.add_argument("--prompt-set", default="short_chat", choices=sorted(P.SHAPES))
        p.add_argument("--mode", default="closed", choices=["closed", "open"])
        p.add_argument("--levels", default=DEFAULT_LEVELS, help="concurrency (closed) or req/s (open)")
        p.add_argument("--requests-per-level", type=int, default=0)
        p.add_argument("--per-worker", type=int, default=4)
        p.add_argument("--min-requests", type=int, default=16)
        p.add_argument("--warmup", type=int, default=2)
        p.add_argument("--seed", type=int, default=1234)
        p.add_argument("--timeout", type=float, default=300.0)
        p.add_argument("--no-cold-start", action="store_true")

    p = sub.add_parser("estimate", help="print planned requests and spend; sends nothing")
    run_args(p)
    p.set_defaults(fn=cmd_estimate)

    p = sub.add_parser("run", help="run a sweep and append raw records")
    run_args(p)
    p.add_argument("--out", default="results/raw")
    p.add_argument("--approve-spend", action="store_true", help="allow paid calls (else SPEND_APPROVED=1)")
    p.add_argument("--teardown-after", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--teardown-action", default="deactivate", choices=["deactivate", "delete"])
    p.set_defaults(fn=lambda a: asyncio.run(_run(a)))

    p = sub.add_parser("report", help="regenerate report from stored JSONL")
    p.add_argument("--in", dest="inputs", default="results/raw/*.jsonl")
    p.add_argument("--out", default="results/published")
    p.add_argument("--ttft-slo", type=float, default=1.0)
    p.add_argument("--e2e-slo", type=float, default=None)
    p.add_argument("--title", default="Inference benchmark")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("teardown", help="deactivate or delete deployments this project created")
    p.add_argument("--action", default="deactivate", choices=["deactivate", "delete"])
    p.set_defaults(fn=cmd_teardown)

    p = sub.add_parser("deploy", help="truss push a config, record it for teardown")
    p.add_argument("--config", required=True, help="directory holding config.yaml")
    p.add_argument("--target", required=True, help="target template with REPLACE_MODEL_ID")
    p.add_argument("--est-hours", type=float, default=0.75)
    p.add_argument("--approve-spend", action="store_true")
    p.set_defaults(fn=cmd_deploy)

    p = sub.add_parser("register", help="record a deployment you created so teardown can find it")
    p.add_argument("--model-id", required=True)
    p.add_argument("--deployment-id", default=None)
    p.add_argument("--target", required=True, help="target name")
    p.set_defaults(fn=lambda a: record_created(a.model_id, a.deployment_id, a.target) or 0)

    p = sub.add_parser("smoke", help="offline fake end-to-end run")
    p.set_defaults(fn=lambda a: __import__("baseten_bench.smoke", fromlist=["main"]).main() or 0)

    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
