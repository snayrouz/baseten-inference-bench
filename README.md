# baseten-inference-bench

A load generator, metrics pipeline and GPU cost model for LLM endpoints on
[Baseten](https://docs.baseten.co/overview). It streams requests to any
OpenAI-compatible chat endpoint, records every token's arrival time, and turns
the raw records into latency, throughput, goodput and cost-per-token figures,
so that "shared Model API or dedicated deployment?" becomes a question with
numbers behind it.

An independent personal project. It is not affiliated with or endorsed by
Baseten; the name is used only to say what the code works with.

## The problem

Teams buying inference are buying three numbers at once: how fast the first
token arrives, how many tokens per second they get under real concurrency,
and what a million tokens costs at their traffic level. Baseten's public
customer stories focus on exactly these, for example
[Hebbia](https://www.baseten.co/resources/customers/hebbia/), [Parallel Web
Systems](https://www.baseten.co/resources/customers/how-parallel-web-systems-pioneers-programmatic-web-with-high-throughput-agentic-i/) and
[Rime](https://www.baseten.co/customers/rime/). The trade-off a team
faces is between a shared **Model API** (pay per token, nothing to operate)
and a **dedicated deployment** (pay per GPU-hour, cheaper per token once the
GPU is busy enough). Where that crossover sits depends on the workload's
shape and load, so it has to be measured.

## What this project does

```
prompt sets ──▶ load generator ──▶ streaming client ──▶ JSONL (one record per request)
(seeded)        closed loop:        every token time,        │
                fixed concurrency   usage, status, errors    ▼
                open loop:                              metrics + cost model ──▶ report
                Poisson arrivals                        TTFT, ITL, tok/s,        tables, charts,
                                                        goodput, $/1M tokens     crossovers
```

- **Two load models.** Closed loop holds a fixed number of requests in
  flight (capacity); open loop sends requests on a seeded Poisson schedule
  (latency under an offered load, including queueing). Sweeps default to
  concurrency 1–64.
- **Per-token recording.** Each request stores its start, first-token and
  every token arrival time, the server's `usage` counts, HTTP status, error
  text, rate-limit headers and reasoning-token count. Runs flag missing
  `usage`, streams that end without `[DONE]`, and HTTP 429s separately from
  server errors.
- **A load generator that checks itself.** Event-loop lag, client CPU and
  open-loop dispatch lag are measured at every level; if the client is the
  bottleneck the row is flagged instead of reported as server latency.
- **Three workload shapes**, seeded and identical across machines: short
  chat; long prompt with a short answer (RAG-like, about 2,500 input tokens);
  short prompt with a long answer (1,024 output tokens).
- **Targets are one small file each** (`targets/*.yaml`): a Model API, a
  dedicated Engine-Builder-LLM deployment, and the same model on a vLLM
  custom Docker server.
- **Cost model.** GPU-hour targets: `price_per_hour / (3600 × aggregate
  output tok/s) × 1e6`. Per-token targets: billed input + output divided by
  output tokens. The report picks the cheapest target at each load level and
  estimates the crossover load in log-log space.
- **Safe to run.** Every paid call goes through a budget guard (approval
  flag plus a `MAX_SPEND_USD` cap with a persistent ledger). Deployments are
  recorded the moment they get an ID and are deactivated in a `finally` path,
  and teardown touches only what this project created.
- **Reproducible.** `bench report` rebuilds every table and chart from stored
  JSONL alone; each row lists its run IDs and the report lists input file
  hashes.

## What was measured

Model: `openai/gpt-oss-120b` on Baseten Model APIs, `reasoning_effort: low`,
open loop at 0.1 and 0.2 requests/s, 12 measured requests per level after
warm-up, measured 2026-12-02 from an external cloud workspace in the US.
Model API regions are not pinnable without a support-enabled policy, so the
region is unknown. Prices are list prices from that date. All 72 measured
requests succeeded. Full report: [`results/published/report.md`](results/published/report.md).

| Workload | Avg in / out tokens | TTFT p50 | TTFT p95 | Inter-token p50 | Decode rate p50 | $ per 1k requests | $ per 1M output |
|---|---|---|---|---|---|---|---|
| Short chat | 186 / 92 | 0.20 s | 0.25–0.76 s | 4.3–5.6 ms | 211 tok/s | $0.065 | $0.69 |
| Long prompt, short answer | 2,537 / 32 | 0.14–0.21 s | 0.35–0.41 s | 4.2–4.4 ms | 232 tok/s | $0.27 | $8.31–8.55 |
| Short prompt, long answer | 141 / 1,024 | 0.22–0.28 s | 0.39–0.41 s | 5.0 ms | 199 tok/s | $0.53 | $0.51 |

Ranges are the two load levels. What these show:

- **Time to first token stayed around 0.2 s at the median** for every shape,
  including a 2,500-token prompt. Prefill did not show up as added latency at
  this size.
- **About 200–230 tokens/s per stream.** A 1,024-token answer took about
  5.3 s end to end.
- **"$ per million output tokens" misleads for RAG-style traffic.** With
  2,500 tokens in and 32 out, input is about 94% of the bill, so the same
  model looks 16× more expensive per output token than for long answers.
  Cost per 1,000 requests is the fairer unit for that shape.
- **The network path matters mostly at the tail.** The same short-chat
  profile run from a Baseten Sandbox in Oregon gave TTFT p50 0.20 s and p95
  0.24 s, against 0.20 s and 0.29 s from the external workspace; the first
  request of a run dropped from 0.60 s to 0.19 s.

## What the first real runs caught

1. **Reasoning tokens can use up the whole answer.** With default settings,
   `gpt-oss-120b` spent all 128 `max_tokens` reasoning and returned no
   visible text. The harness now records first-token and first-visible-token
   times separately, keeps reasoning token counts from `usage`, and the target
   file sets the documented `reasoning_effort`. A benchmark that only checks
   HTTP 200 would have reported fast, empty answers.
2. **The account's rate limit, not the service, was the ceiling.** Response
   headers showed 15 requests per minute (Baseten's documented default for an
   unverified Basic account), and the first concurrency sweep hit HTTP 429
   on its 10th request. 429s now have their own field and report column and
   stop the sweep early, so a quota is never published as a latency result.

## Which Baseten offering for which workload

| Workload | Fit | Evidence |
|---|---|---|
| Low or spiky traffic, a supported open model | **Model APIs** | Measured above: ~0.2 s TTFT, ~200+ tok/s per stream, nothing to operate, $0.07–0.53 per 1k requests depending on shape. No idle cost. |
| RAG or long-context traffic with short answers | **Model APIs first; check prompt caching** | Input is ~94% of the bill. Cached input tokens are reported in `usage`; session affinity routes related requests to the same replica. |
| Sustained high throughput on one model | **Dedicated deployment** (Engine-Builder-LLM) | Projection, not yet measured: at list prices an L4 ($0.85/h) beats $0.50 per 1M output tokens only above ~471 aggregate output tok/s, an H100 ($6.50/h) above ~3,600. The sweep measures where a deployment actually reaches that. |
| A model or engine Model APIs don't offer | **Custom Docker server** (e.g. vLLM) | Config included in `deploy/custom-vllm-qwen3b/`; same model and GPU as the Engine-Builder config so the engine is the only variable. Not yet measured. |
| Multi-step pipelines | **Chains** | Out of scope here. |

The break-even rule behind the dedicated rows:
`aggregate tok/s = price_per_hour × 1e6 / (3600 × $ per 1M tokens)`.

## Not yet measured, and why

The dedicated-GPU half of the comparison is built and tested but not run.
On this account, `truss push` was refused for both deployment configs
("account does not support deploying custom models"), no GPU instance types
were listed, and Model APIs were capped at 15 requests per minute. These are
account settings that Baseten support enables. Once they are:

```bash
bench deploy --config deploy/dedicated-engine-qwen3b --target targets/dedicated-engine-qwen3b-l4.yaml --approve-spend
bench deploy --config deploy/custom-vllm-qwen3b      --target targets/custom-vllm-qwen3b-l4.yaml      --approve-spend
bench run --target results/targets/dedicated-engine-qwen3b-l4.yaml \
          --target results/targets/custom-vllm-qwen3b-l4.yaml --prompt-set short_chat --approve-spend
bench report
```

Teardown runs automatically after the sweep. Estimated cost is $1.00–1.50
for both L4 deployments, including build and startup.

## Run it

```bash
pip install -e '.[dev]'          # the harness itself is standard library; dev adds pytest, matplotlib, pyyaml
make test                        # 51 tests against local fake servers, no network, no spend
make test-offline                # same, inside a network namespace with only loopback (Linux)
make smoke                       # fake end-to-end run: two fake targets, sweep, report with a cost crossover

export BASETEN_API_KEY=...       # never committed; see .env.example
bench estimate --target targets/model-api-gpt-oss-120b.yaml --prompt-set short_chat    # spend plan, sends nothing
bench run      --target targets/model-api-gpt-oss-120b.yaml --prompt-set short_chat --mode open --levels 0.1,0.2 --approve-spend
bench report   --in 'results/raw/*.jsonl' --out results/published
bench teardown                   # deactivate anything this project deployed
```

(`PYTHONPATH=src:.` and `python -m baseten_bench.cli` if not installed.)
Paid calls are refused without `--approve-spend` or `SPEND_APPROVED=1`, and
the cumulative cap is `MAX_SPEND_USD` (default $5).

**Expected cost:** the Model API profile above (three shapes, two load
levels) cost $0.022 in total. A full closed-loop sweep to concurrency 64 on
one Model API is estimated at $0.04–0.28 per shape and needs a higher rate
limit.

## What I would change at larger scale

- **Pooled HTTP/2 connections.** The client opens one HTTP/1.1 connection per
  request (standard library only), so TTFT includes connection setup. A
  pooled client separates network setup from server time.
- **Distributed load generation.** One asyncio process is fine to a few
  hundred streams; beyond that, several workers with a shared clock and merged
  JSONL, and the saturation flags already in place to prove the client isn't
  the limit.
- **Realistic traffic.** Replay real arrival traces and length
  distributions, and multi-turn conversations with session affinity, to
  measure cache hit rates and their effect on TTFT and cost.
- **Autoscaling behaviour.** Step and burst load against a deployment with
  scale-to-zero, recording cold starts, replica counts from the management
  API, and goodput during scale-up.
- **Speculative decoding and quantization variants** as extra target files on
  the same GPU, since the harness already isolates one variable per target.

## Layout

```
src/baseten_bench/
  loadgen.py       closed/open loop, per-request recorder, client saturation checks
  analysis.py      TTFT, ITL, goodput, cost model, cheapest-at-load, crossovers
  reportgen.py     report from JSONL with provenance
  targets.py, prompts.py, deploy.py, teardown.py, cli.py, smoke.py
  common/          JSONL store, metrics, cost, budget guard, report helpers, streaming client
fakes/             fake OpenAI-compatible streaming server
targets/           one file per endpoint
deploy/            Engine-Builder-LLM and vLLM custom-server configs
config/            dated list prices
results/published/ report, summary CSV, charts (raw runs are gitignored)
NOTES.md           documentation review, mismatches, open questions, findings
```

## Reproducing and publishing

Numbers are measurements of one setup on one date, not general claims about
Baseten. To reproduce: the model, prompt sets (seed 1234), load settings and
prices are all in this repository; region and client location are stated
above. Baseten's terms had no clause on publishing benchmarks when checked on
2026-12-02; check again before publishing new results.

## License

MIT
