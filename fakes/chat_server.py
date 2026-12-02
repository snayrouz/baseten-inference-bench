"""Fake OpenAI-compatible chat completions server with controllable timing.

``POST /v1/chat/completions`` streams server-sent events when ``"stream": true``
and returns one JSON body otherwise. Knobs:

- ``ttft_s``: delay before the first content token
- ``itl_s``: delay between subsequent tokens
- ``error_rate``: fraction of requests answered with HTTP 500
- ``include_usage``: ``"always"``, ``"never"`` or ``"requested"`` (only when the
  client sends ``stream_options.include_usage``)
- ``default_max_tokens``: tokens to emit when the request has no max_tokens
- ``max_concurrency``: if set, requests beyond it get HTTP 429

Run standalone: ``python -m fakes.chat_server --port 8001 --ttft 0.05 --itl 0.01``
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
import uuid
from typing import Any

from ._http import BaseServer, Request, head, send_json


class FakeChatServer(BaseServer):
    def __init__(self, host: str = "127.0.0.1", port: int = 0, ttft_s: float = 0.02,
                 itl_s: float = 0.005, error_rate: float = 0.0, include_usage: str = "requested",
                 default_max_tokens: int = 32, max_concurrency: int | None = None,
                 seed: int = 0, model: str = "fake-model") -> None:
        super().__init__(host, port)
        self.ttft_s, self.itl_s, self.error_rate = ttft_s, itl_s, error_rate
        if include_usage not in ("always", "never", "requested"):
            raise ValueError("include_usage must be always|never|requested")
        self.include_usage = include_usage
        self.default_max_tokens = default_max_tokens
        self.max_concurrency = max_concurrency
        self.model = model
        self._rng = random.Random(seed)
        self.active = 0
        self.peak_active = 0
        self.requests = 0

    @staticmethod
    def _prompt_tokens(body: dict[str, Any]) -> int:
        text = " ".join(str(m.get("content", "")) for m in body.get("messages", []))
        return max(1, len(text.split()))

    def _chunk(self, cid: str, delta: dict, finish: str | None = None, usage: dict | None = None) -> bytes:
        obj: dict[str, Any] = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                               "model": self.model,
                               "choices": [] if delta is None else [{"index": 0, "delta": delta,
                                                                     "finish_reason": finish}]}
        if usage is not None:
            obj["usage"] = usage
        return f"data: {json.dumps(obj)}\n\n".encode()

    async def handle(self, req: Request, writer: asyncio.StreamWriter) -> None:
        if req.method == "GET" and req.path in ("/health", "/v1/models"):
            await send_json(writer, 200, {"object": "list", "data": [{"id": self.model}]})
            return
        if not (req.method == "POST" and req.path.rstrip("/").endswith("/chat/completions")):
            await send_json(writer, 404, {"error": {"message": "not found"}})
            return
        self.requests += 1
        if self.max_concurrency is not None and self.active >= self.max_concurrency:
            await send_json(writer, 429, {"error": {"message": "too many requests"}})
            return
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        try:
            await self._complete(req, writer)
        finally:
            self.active -= 1

    async def _complete(self, req: Request, writer: asyncio.StreamWriter) -> None:
        try:
            body = req.json() or {}
        except json.JSONDecodeError:
            await send_json(writer, 400, {"error": {"message": "invalid JSON"}})
            return
        if self._rng.random() < self.error_rate:
            await asyncio.sleep(self.ttft_s / 2)
            await send_json(writer, 500, {"error": {"message": "injected failure"}})
            return
        n_out = int(body.get("max_tokens") or body.get("max_completion_tokens") or self.default_max_tokens)
        n_in = self._prompt_tokens(body)
        usage = {"prompt_tokens": n_in, "completion_tokens": n_out, "total_tokens": n_in + n_out}
        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        tokens = [f"tok{i} " for i in range(n_out)]

        if not body.get("stream"):
            await asyncio.sleep(self.ttft_s + self.itl_s * max(0, n_out - 1))
            resp: dict[str, Any] = {"id": cid, "object": "chat.completion", "created": int(time.time()),
                                    "model": self.model,
                                    "choices": [{"index": 0, "finish_reason": "length",
                                                 "message": {"role": "assistant", "content": "".join(tokens)}}]}
            if self.include_usage != "never":
                resp["usage"] = usage
            await send_json(writer, 200, resp)
            return

        want_usage = self.include_usage == "always" or (
            self.include_usage == "requested"
            and bool((body.get("stream_options") or {}).get("include_usage")))
        writer.write(head(200, "text/event-stream", extra={"Cache-Control": "no-cache"}))
        writer.write(self._chunk(cid, {"role": "assistant", "content": ""}))
        await writer.drain()
        await asyncio.sleep(self.ttft_s)
        for i, tok in enumerate(tokens):
            if i:
                await asyncio.sleep(self.itl_s)
            finish = "length" if i == n_out - 1 else None
            writer.write(self._chunk(cid, {"content": tok}, finish))
            await writer.drain()
        if want_usage:
            writer.write(self._chunk(cid, None, usage=usage))  # type: ignore[arg-type]
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--ttft", type=float, default=0.05)
    ap.add_argument("--itl", type=float, default=0.01)
    ap.add_argument("--error-rate", type=float, default=0.0)
    ap.add_argument("--usage", default="requested", choices=["always", "never", "requested"])
    ap.add_argument("--max-concurrency", type=int, default=None)
    a = ap.parse_args()

    async def run() -> None:
        srv = await FakeChatServer(a.host, a.port, a.ttft, a.itl, a.error_rate, a.usage,
                                   max_concurrency=a.max_concurrency).start()
        print(f"fake chat server on {srv.url}", flush=True)
        await asyncio.Event().wait()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
