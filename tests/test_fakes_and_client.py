import asyncio
import json
import time

from baseten_bench.common.http_stream import request
from fakes.chat_server import FakeChatServer


async def _stream(url, body):
    t0 = time.perf_counter()
    arrivals, usage, content = [], None, []
    async with request("POST", url + "/v1/chat/completions", json_body=body) as resp:
        status = resp.status
        if status != 200:
            return status, await resp.json(), [], None, t0
        async for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            data = line[6:]
            if data == "[DONE]":
                break
            obj = json.loads(data)
            if obj.get("usage"):
                usage = obj["usage"]
            for ch in obj.get("choices", []):
                if ch["delta"].get("content"):
                    arrivals.append(time.perf_counter())
                    content.append(ch["delta"]["content"])
    return status, "".join(content), arrivals, usage, t0


def test_fake_chat_streams_with_timing_and_usage():
    async def go():
        async with FakeChatServer(ttft_s=0.05, itl_s=0.01) as srv:
            body = {"model": "m", "stream": True, "max_tokens": 5,
                    "stream_options": {"include_usage": True},
                    "messages": [{"role": "user", "content": "hello there"}]}
            status, text, arrivals, usage, t0 = await _stream(srv.url, body)
            assert status == 200
            assert len(arrivals) == 5 and text.startswith("tok0")
            assert usage == {"prompt_tokens": 2, "completion_tokens": 5, "total_tokens": 7}
            assert 0.045 <= arrivals[0] - t0 < 0.5
            assert arrivals[-1] - arrivals[0] >= 0.035
            # usage omitted when not requested
            body.pop("stream_options")
            _, _, _, usage2, _ = await _stream(srv.url, body)
            assert usage2 is None
    asyncio.run(go())


def test_fake_chat_errors_and_nonstream_and_concurrency_cap():
    async def go():
        async with FakeChatServer(ttft_s=0.0, itl_s=0.0, error_rate=1.0) as srv:
            status, err, *_ = await _stream(srv.url, {"stream": True, "messages": []})
            assert status == 500 and "injected" in err["error"]["message"]
        async with FakeChatServer(ttft_s=0.0, itl_s=0.0, include_usage="always") as srv:
            async with request("POST", srv.url + "/v1/chat/completions",
                               json_body={"max_tokens": 3, "messages": []}) as r:
                body = await r.json()
            assert body["usage"]["completion_tokens"] == 3
        async with FakeChatServer(ttft_s=0.2, itl_s=0.0, max_concurrency=1) as srv:
            b = {"stream": True, "max_tokens": 1, "messages": []}
            res = await asyncio.gather(_stream(srv.url, b), _stream(srv.url, b))
            assert sorted(r[0] for r in res) == [200, 429]
    asyncio.run(go())


def test_client_handles_chunked_encoding():
    async def handler(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                     b"6\r\nline1\n\r\n5\r\nline2\r\n0\r\n\r\n")
        await writer.drain()
        writer.close()

    async def go():
        srv = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with request("GET", f"http://127.0.0.1:{port}/") as r:
            lines = [l async for l in r.iter_lines()]
        srv.close()
        assert lines == ["line1", "line2"]
    asyncio.run(go())
