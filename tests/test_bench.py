import asyncio
import json
import math
from pathlib import Path

import pytest

from baseten_bench import prompts as P
from baseten_bench.analysis import SLO, aggregate, break_even_tps, crossovers, level_metrics
from baseten_bench.cli import main as cli_main
from baseten_bench.common.budget import BudgetExceeded, BudgetGuard, SpendNotApproved
from baseten_bench.common.store import JsonlStore, read_jsonl
from baseten_bench.loadgen import RunConfig, run_target, saturation_flags, stream_one
from baseten_bench.reportgen import generate
from baseten_bench.targets import from_dict, load, load_dir
from baseten_bench.teardown import record_created, teardown
from fakes._http import BaseServer, send_json
from fakes.chat_server import FakeChatServer

ROOT = Path(__file__).resolve().parents[1]


def fake_target(url, name="fake", pricing=None):
    return from_dict({"name": name, "kind": "fake", "base_url": url + "/v1", "model": "fake",
                      "pricing": pricing or {"mode": "free"}})


# ------------------------------------------------------------------ targets & prompts
def test_shipped_target_files_load_and_validate():
    targets = load_dir(ROOT / "targets")
    kinds = {t.kind for t in targets}
    assert {"model_api", "dedicated", "custom_server"} <= kinds
    for t in targets:
        assert t.chat_url.endswith("/chat/completions")


def test_target_validation_errors():
    with pytest.raises(ValueError):
        from_dict({"name": "x", "kind": "bogus", "base_url": "u", "model": "m"})
    with pytest.raises(ValueError):
        from_dict({"name": "x", "kind": "dedicated", "base_url": "u", "model": "m",
                   "pricing": {"mode": "gpu_hour"}})


def test_missing_key_is_reported_by_name(monkeypatch):
    monkeypatch.delenv("BASETEN_API_KEY", raising=False)
    t = from_dict({"name": "x", "kind": "model_api", "base_url": "u", "model": "m",
                   "api_key_env": "BASETEN_API_KEY"})
    with pytest.raises(RuntimeError, match="BASETEN_API_KEY"):
        t.headers()


def test_adding_a_target_is_one_file(tmp_path):
    (tmp_path / "new.json").write_text(json.dumps(
        {"name": "n", "kind": "custom_server", "base_url": "https://x/v1", "model": "m",
         "pricing": {"mode": "gpu_hour", "gpu": "L4", "price_per_hour": 0.85}}))
    assert load(tmp_path / "new.json").pricing.hourly == 0.85


def test_prompt_sets_are_seeded_and_shaped():
    a, b = P.build("short_chat", 10, 7), P.build("short_chat", 10, 7)
    assert a == b and P.build("short_chat", 10, 8) != a
    for name, shape in P.SHAPES.items():
        ps = P.build(name, 20)
        assert all(shape.min_words <= p.words <= shape.max_words for p in ps)
        assert all(p.max_tokens == shape.max_tokens for p in ps)
    lp = P.build("long_prompt_short_answer", 5)
    sp = P.build("short_prompt_long_answer", 5)
    assert min(p.words for p in lp) > 10 * max(p.words for p in sp)


# ------------------------------------------------------------------ recorder
def test_stream_one_records_every_token_and_usage():
    async def go():
        async with FakeChatServer(ttft_s=0.04, itl_s=0.005) as srv:
            p = P.Prompt("short_chat", 0, "hi", 1, 6)
            r = await stream_one(fake_target(srv.url), p, epoch=0, timeout=5)
        assert r["ok"] and r["status"] == 200 and r["output_tokens"] == 6
        assert len(r["token_times"]) == 6 and r["usage_missing"] is False
        assert r["first_token_s"] >= 0.035 and r["incomplete_stream"] is False
        assert r["token_times"] == sorted(r["token_times"])
    asyncio.run(go())


def test_stream_one_flags_missing_usage_and_http_errors():
    async def go():
        async with FakeChatServer(ttft_s=0, itl_s=0, include_usage="never") as srv:
            r = await stream_one(fake_target(srv.url), P.Prompt("s", 0, "x", 1, 3), 0, 5)
            assert r["ok"] and r["usage_missing"] is True and r["output_tokens"] is None
        async with FakeChatServer(ttft_s=0, itl_s=0, error_rate=1.0) as srv:
            r = await stream_one(fake_target(srv.url), P.Prompt("s", 0, "x", 1, 3), 0, 5)
            assert not r["ok"] and r["status"] == 500 and "injected" in r["error"]
        r = await stream_one(fake_target("http://127.0.0.1:9"), P.Prompt("s", 0, "x", 1, 3), 0, 2)
        assert not r["ok"] and r["status"] is None and r["error"]
    asyncio.run(go())


def test_stream_one_detects_truncated_stream():
    class Truncating(BaseServer):
        async def handle(self, req, writer):
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                         b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
            await writer.drain()

    async def go():
        async with Truncating() as srv:
            r = await stream_one(fake_target(srv.url), P.Prompt("s", 0, "x", 1, 3), 0, 5)
        assert r["incomplete_stream"] and not r["ok"] and len(r["token_times"]) == 1
    asyncio.run(go())


def test_timeout_is_recorded():
    async def go():
        async with FakeChatServer(ttft_s=2.0, itl_s=0) as srv:
            r = await stream_one(fake_target(srv.url), P.Prompt("s", 0, "x", 1, 1), 0, 0.2)
        assert not r["ok"] and "timeout" in r["error"]
    asyncio.run(go())


# ------------------------------------------------------------------ load generator
def _run(srv_kwargs, cfg, pricing=None, guard=None, tmp=None):
    async def go():
        async with FakeChatServer(**srv_kwargs) as srv:
            store = JsonlStore(tmp / "r.jsonl", target="fake")
            g = guard or BudgetGuard(cap_usd=10, approved=True)
            s = await run_target(fake_target(srv.url, pricing=pricing), cfg, store, g, log=lambda m: None)
            return s, srv.peak_active
    return asyncio.run(go())


def test_closed_loop_holds_concurrency_and_tags_phases(tmp_path):
    cfg = RunConfig(levels=[1, 4], requests_per_level=8, warmup=2)
    summaries, peak = _run({"ttft_s": 0.02, "itl_s": 0.001}, cfg, tmp=tmp_path)
    assert peak == 4
    recs = list(read_jsonl(tmp_path / "r.jsonl"))
    phases = [r["phase"] for r in recs if r["type"] == "request"]
    assert phases.count("cold") == 1 and phases.count("warmup") == 4 and phases.count("measure") == 16
    assert [s["level"] for s in summaries] == [1, 4]
    assert all(s["requests"] == 8 and s["errors"] == 0 for s in summaries)


def test_open_loop_arrival_rate_and_dispatch_lag(tmp_path):
    cfg = RunConfig(mode="open", levels=[50], requests_per_level=25, warmup=0, cold_start=False)
    summaries, _ = _run({"ttft_s": 0.01, "itl_s": 0.0}, cfg, tmp=tmp_path)
    recs = [r for r in read_jsonl(tmp_path / "r.jsonl") if r.get("phase") == "measure"]
    starts = sorted(r["t_start"] for r in recs)
    rate = (len(starts) - 1) / (starts[-1] - starts[0])
    assert 20 < rate < 120  # Poisson at 50/s over 25 arrivals
    assert all("dispatch_lag_s" in r for r in recs)
    assert summaries[0]["dispatch_lag_p95_s"] is not None


def test_open_loop_client_cap_counts_drops(tmp_path):
    cfg = RunConfig(mode="open", levels=[500], requests_per_level=30, warmup=0, cold_start=False,
                    open_max_inflight=2)
    summaries, _ = _run({"ttft_s": 0.2, "itl_s": 0}, cfg, tmp=tmp_path)
    assert summaries[0]["dropped"] > 0 and "client_inflight_cap" in summaries[0]["saturation"]


def test_saturation_rules():
    assert saturation_flags(0.001, 0.2, 0.001, 0) == []
    assert saturation_flags(0.05, 0.95, 0.5, 3) == ["event_loop_lag", "client_cpu",
                                                     "open_loop_dispatch_lag", "client_inflight_cap"]


def test_sweep_stops_on_errors(tmp_path):
    cfg = RunConfig(levels=[1, 2, 4], requests_per_level=4, warmup=0, cold_start=False)
    summaries, _ = _run({"ttft_s": 0, "itl_s": 0, "error_rate": 1.0}, cfg, tmp=tmp_path)
    assert len(summaries) == 1


def test_budget_blocks_unapproved_and_over_cap_runs(tmp_path, monkeypatch):
    monkeypatch.delenv("SPEND_APPROVED", raising=False)
    pricing = {"mode": "per_token", "input_per_m": 1000.0, "output_per_m": 1000.0}
    cfg = RunConfig(levels=[1], requests_per_level=2, warmup=0, cold_start=False)
    with pytest.raises(SpendNotApproved):
        _run({"ttft_s": 0, "itl_s": 0}, cfg, pricing, BudgetGuard(cap_usd=100), tmp=tmp_path)
    with pytest.raises(BudgetExceeded):
        _run({"ttft_s": 0, "itl_s": 0}, cfg, pricing, BudgetGuard(cap_usd=0.01, approved=True), tmp=tmp_path)
    assert not (tmp_path / "r.jsonl").exists() or not any(
        r.get("phase") == "measure" for r in read_jsonl(tmp_path / "r.jsonl"))


def test_spend_is_settled_from_usage(tmp_path):
    pricing = {"mode": "per_token", "input_per_m": 1.0, "output_per_m": 2.0}
    cfg = RunConfig(levels=[2], requests_per_level=4, warmup=0, cold_start=False)
    g = BudgetGuard(cap_usd=10, approved=True)
    summaries, _ = _run({"ttft_s": 0, "itl_s": 0}, cfg, pricing, g, tmp=tmp_path)
    recs = [r for r in read_jsonl(tmp_path / "r.jsonl") if r.get("phase") == "measure"]
    expect = sum(r["input_tokens"] * 1e-6 + r["output_tokens"] * 2e-6 for r in recs)
    assert math.isclose(summaries[0]["spend_usd"], expect) and math.isclose(g.spent, expect)


# ------------------------------------------------------------------ analysis
def _req(t_start, ttft, n, itl, ok=True, inp=10):
    tt = [ttft + i * itl for i in range(n)]
    return {"type": "request", "phase": "measure", "ok": ok, "t_start": t_start, "first_token_s": ttft,
            "token_times": tt, "end_s": tt[-1] + 0.001, "output_tokens": n, "input_tokens": inp}


def test_level_metrics_known_values():
    recs = [_req(0.0, 0.1, 11, 0.01), _req(0.0, 0.3, 11, 0.02), _req(0.5, 0.2, 11, 0.01, ok=False)]
    m = level_metrics(recs, {"mode": "gpu_hour", "price_per_hour": 3.6, "replicas": 1}, SLO(ttft_s=0.2))
    assert m["ok"] == 2 and math.isclose(m["error_rate"], 1 / 3)
    assert math.isclose(m["tpot_p50"], 0.015)
    window = 0.5 + 0.2 + 0.1 + 0.001  # last end minus first start
    assert math.isclose(m["agg_output_tps"], 22 / window)
    assert math.isclose(m["goodput_rps"], 1 / window)
    assert math.isclose(m["cost_per_m_output"], 3.6 / (3600 * 22 / window) * 1e6)


def test_per_token_cost_includes_input():
    m = level_metrics([_req(0, 0.1, 1_000, 0.0, inp=2_000)],
                      {"mode": "per_token", "input_per_m": 1.0, "output_per_m": 2.0}, SLO())
    assert math.isclose(m["cost_per_m_output"], (2_000 * 1 + 1_000 * 2) / 1_000)


def test_crossover_and_break_even():
    rows = []
    for lvl, ded in [(1, 2.0), (2, 1.0), (4, 0.5)]:
        rows.append({"prompt_set": "p", "mode": "closed", "level": lvl, "target": "ded",
                     "cost_per_m_output": ded, "ok": 1})
        rows.append({"prompt_set": "p", "mode": "closed", "level": lvl, "target": "api",
                     "cost_per_m_output": 1.5, "ok": 1})
    xs = crossovers(rows)
    assert len(xs) == 1 and xs[0]["from"] == "api" and xs[0]["to"] == "ded"
    assert math.isclose(xs[0]["approx_level"], 2 / 1.5)  # cost = 2/level crosses 1.5 at 4/3
    assert math.isclose(break_even_tps(3.6, 1.0), 1000.0)


# ------------------------------------------------------------------ report & CLI
def test_report_regenerates_from_jsonl_alone(tmp_path):
    from baseten_bench.smoke import run
    report = asyncio.run(run(tmp_path, levels=[1, 2]))
    text = report.read_text()
    assert "Cost crossovers" in text and "sha256:" in text
    again = generate(str(tmp_path / "raw" / "*.jsonl"), tmp_path / "again", SLO(ttft_s=0.5),
                     title="Smoke run (fake servers)")
    strip = lambda s: [l for l in s.splitlines() if not l.startswith("Generated")]
    assert strip(again.read_text()) == strip(text)  # deterministic from stored records
    rows = (tmp_path / "again" / "summary.csv").read_text()
    assert "run_ids" in rows.splitlines()[0]


def test_estimate_command_sends_nothing(capsys, tmp_path):
    t = tmp_path / "t.json"
    t.write_text(json.dumps({"name": "api", "kind": "model_api", "base_url": "http://127.0.0.1:9/v1",
                             "model": "m", "api_key_env": "NOPE",
                             "pricing": {"mode": "per_token", "input_per_m": 0.1, "output_per_m": 0.5}}))
    assert cli_main(["estimate", "--target", str(t), "--levels", "1,2"]) == 0
    out = capsys.readouterr().out
    assert "estimated spend: $" in out


# ------------------------------------------------------------------ teardown
class FakeMgmt(BaseServer):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def handle(self, req, writer):
        self.calls.append((req.method, req.path, req.headers.get("authorization", "")))
        await send_json(writer, 200, {"ok": True})


def test_teardown_only_touches_recorded_resources(tmp_path, monkeypatch):
    monkeypatch.setenv("BASETEN_API_KEY", "test-key-not-real")
    reg = tmp_path / "created.jsonl"

    async def go():
        async with FakeMgmt() as m:
            assert await teardown(registry=reg, log_path=tmp_path / "log", base=m.url) == []
            record_created("m1", "d1", "t", reg)
            record_created("m1", "d1", "t", reg)  # duplicate collapses
            record_created("m2", None, "t", reg)
            res = await teardown("deactivate", reg, tmp_path / "log", base=m.url)
            assert [c[:2] for c in m.calls] == [("POST", "/v1/models/m1/deployments/d1/deactivate"),
                                                ("DELETE", "/v1/models/m2")]
            assert all(c[2] == "Bearer test-key-not-real" for c in m.calls)
            assert all(r["status"] == 200 for r in res)
            m.calls.clear()
            await teardown("delete", reg, tmp_path / "log", base=m.url)
            assert m.calls[0][:2] == ("DELETE", "/v1/models/m1/deployments/d1")
    asyncio.run(go())


def test_run_tears_down_in_finally_even_on_failure(tmp_path, monkeypatch):
    """A dedicated target whose run blows up still triggers teardown."""
    import baseten_bench.cli as cli
    called = {}

    async def fake_teardown(action):
        called["action"] = action
        return []

    async def boom(*a, **k):
        raise RuntimeError("mid-run failure")

    monkeypatch.setattr(cli, "teardown", fake_teardown)
    monkeypatch.setattr(cli, "run_target", boom)
    monkeypatch.chdir(tmp_path)
    t = tmp_path / "d.json"
    t.write_text(json.dumps({"name": "d", "kind": "dedicated", "base_url": "http://x/v1", "model": "m",
                             "pricing": {"mode": "gpu_hour", "price_per_hour": 1.0}}))
    with pytest.raises(RuntimeError):
        cli.main(["run", "--target", str(t), "--levels", "1"])
    assert called == {"action": "deactivate"}


def test_rate_limits_are_recorded_separately(tmp_path):
    cfg = RunConfig(levels=[4], requests_per_level=8, warmup=0, cold_start=False)
    summaries, _ = _run({"ttft_s": 0.1, "itl_s": 0, "max_concurrency": 1}, cfg, tmp=tmp_path)
    recs = [r for r in read_jsonl(tmp_path / "r.jsonl") if r.get("phase") == "measure"]
    assert summaries[0]["rate_limited"] == sum(r["rate_limited"] for r in recs) > 0
    assert aggregate(read_jsonl(tmp_path / "r.jsonl"))[0]["rate_limited"] > 0


def test_deploy_id_parsing():
    from baseten_bench.deploy import _ids
    assert _ids('noise\n{"model_id": "abc1234", "model_version_id": "dep9876"}\n') == ("abc1234", "dep9876")
    assert _ids("see https://model-qq11ww22.api.baseten.co/deployments/zz99xx88/x") == ("qq11ww22", "zz99xx88")
    assert _ids("nothing here") == (None, None)
    multi = 'Pushing...\n{\n  "model_id": "m1x2y3z4",\n  "model_version_id": "v9w8u7t6",\n  "is_draft": false\n}\n'
    assert _ids(multi) == ("m1x2y3z4", "v9w8u7t6")
