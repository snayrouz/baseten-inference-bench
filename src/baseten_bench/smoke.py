"""Offline end-to-end smoke test: fake servers -> load generator -> JSONL ->
metrics -> report with charts. No network, no keys, no spend.

    make smoke            # or: PYTHONPATH=src:. python -m baseten_bench.smoke [out_dir]

Two fake targets with different timing stand in for a shared endpoint and a
dedicated GPU so the cost-crossover logic is exercised too.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

from fakes.chat_server import FakeChatServer

from .analysis import SLO
from .common.budget import BudgetGuard
from .common.store import JsonlStore, read_jsonl
from .loadgen import RunConfig, run_target
from .reportgen import generate
from .targets import from_dict


async def run(out_dir: Path, levels: list[float] | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = out_dir / "raw" / "smoke.jsonl"
    if raw.exists():
        raw.unlink()
    guard = BudgetGuard(cap_usd=1.0, approved=True)  # fake "prices", no real money
    cfg = RunConfig(prompt_set="short_chat", levels=levels or [1, 4, 16], per_worker=2,
                    min_requests=8, warmup=1)
    async with FakeChatServer(ttft_s=0.03, itl_s=0.002, seed=1) as shared, \
               FakeChatServer(ttft_s=0.015, itl_s=0.001, seed=2) as dedicated:
        targets = [
            from_dict({"name": "fake-shared", "kind": "fake", "base_url": shared.url + "/v1",
                       "model": "fake", "pricing": {"mode": "per_token", "input_per_m": 0.1,
                                                    "output_per_m": 0.5}}),
            from_dict({"name": "fake-dedicated", "kind": "fake", "base_url": dedicated.url + "/v1",
                       "model": "fake", "pricing": {"mode": "gpu_hour", "gpu": "FAKE",
                                                    "price_per_hour": 3.0}}),
        ]
        for t in targets:
            await run_target(t, cfg, JsonlStore(raw, target=t.name), guard, log=lambda s: None)
    recs = [r for r in read_jsonl(raw) if r.get("type") == "request" and r.get("phase") == "measure"]
    if not recs or not all(r["ok"] and r["output_tokens"] == 128 for r in recs):
        raise SystemExit("smoke FAILED: not every measured request succeeded with full usage")
    return generate(str(raw), out_dir / "report", SLO(ttft_s=0.5), title="Smoke run (fake servers)")


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="smoke-"))
    report = asyncio.run(run(out))
    print(f"smoke OK -> {report}")


if __name__ == "__main__":
    main()
