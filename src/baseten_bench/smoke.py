"""Offline end-to-end smoke test: fake server -> streaming client -> JSONL ->
metrics -> markdown report. No network, no keys, no spend.

    PYTHONPATH=src python -m baseten_bench.smoke
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

from fakes.chat_server import FakeChatServer

from .common.budget import BudgetGuard
from .common.http_stream import request
from .common.metrics import summarize
from .common.report import markdown_table
from .common.store import JsonlStore, read_jsonl


async def _one(url: str, store: JsonlStore, i: int) -> None:
    body = {"model": "fake", "stream": True, "max_tokens": 16,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": f"smoke request {i}"}]}
    t0 = time.perf_counter()
    first, n_chunks, usage, status, err = None, 0, None, None, None
    try:
        async with request("POST", url + "/v1/chat/completions", json_body=body) as r:
            status = r.status
            async for line in r.iter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                obj = json.loads(line[6:])
                usage = obj.get("usage") or usage
                if any(c.get("delta", {}).get("content") for c in obj.get("choices", [])):
                    first = first or time.perf_counter()
                    n_chunks += 1
    except Exception as exc:  # recorded, not raised: the store is the source of truth
        err = repr(exc)
    end = time.perf_counter()
    store.append({"i": i, "status": status, "error": err, "ttft_s": first and first - t0,
                  "latency_s": end - t0, "chunks": n_chunks,
                  "output_tokens": (usage or {}).get("completion_tokens")})


async def run(out_dir: Path, n: int = 8) -> Path:
    guard = BudgetGuard(cap_usd=0.0)  # proves the fake path needs no budget
    raw = out_dir / "smoke.jsonl"
    async with FakeChatServer(ttft_s=0.02, itl_s=0.002) as srv:
        store = JsonlStore(raw, target="fake")
        with guard.guard(0.0, "smoke"):
            await asyncio.gather(*(_one(srv.url, store, i) for i in range(n)))
    recs = list(read_jsonl(raw))
    s = summarize(r["ttft_s"] for r in recs)
    ok = sum(1 for r in recs if r["status"] == 200)
    report = out_dir / "smoke.md"
    report.write_text("# Smoke run\n\n" + markdown_table(
        [{"requests": len(recs), "ok": ok, "ttft_p50_ms": s["p50"] * 1e3, "ttft_p95_ms": s["p95"] * 1e3,
          "tokens": sum(r["output_tokens"] or 0 for r in recs)}]))
    if ok != n or any(r["output_tokens"] != 16 for r in recs):
        raise SystemExit(f"smoke FAILED: {ok}/{n} ok")
    return report


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="smoke-"))
    report = asyncio.run(run(out))
    print(report.read_text())
    print(f"smoke OK -> {report}")


if __name__ == "__main__":
    main()
