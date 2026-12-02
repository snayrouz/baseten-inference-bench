# Model API latency and cost profile (openai/gpt-oss-120b)

Generated 2026-12-02 22:24 UTC from stored records only. These are measurements of one setup on the dates shown, not general claims about any product.

## Setup

- Run dates (UTC): 2026-12-02
- Targets: model-api-gpt-oss-120b
- Models: openai/gpt-oss-120b
- Client: stdlib-http1 (connection setup included in TTFT)
- SLO used for goodput: TTFT ≤ 1 s
- Region: Model API region is not pinned; dedicated region as listed in each target file

Load is concurrency (closed loop) or arrival rate in requests/s (open loop).

## long_prompt_short_answer — open loop

At the lightest load (0.1), **model-api-gpt-oss-120b** had the lowest p95 TTFT (0.409 s). At the heaviest load measured (0.2), **model-api-gpt-oss-120b** was cheapest at $8.312 per 1M output tokens. The highest load that kept p95 TTFT within 1 s was 0.2 on model-api-gpt-oss-120b.

| target | load | ok reqs | err | 429s | TTFT p50 s | TTFT p95 s | TTFT p99 s | ITL p50 s | ITL p95 s | agg tok/s | goodput rps | $ / 1M out | client sat. |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| model-api-gpt-oss-120b | 0.100 | 12 | 0 | 0 | 0.212 | 0.409 | 0.433 | 0.004 | 0.007 | 4.289 | 0.134 | 8.545 | no |
| model-api-gpt-oss-120b | 0.200 | 12 | 0 | 0 | 0.141 | 0.350 | 0.388 | 0.004 | 0.007 | 6.802 | 0.213 | 8.312 | no |

![p95 TTFT (s)](charts/long_prompt_short_answer-open-latency.png)
![aggregate output tok/s](charts/long_prompt_short_answer-open-throughput.png)
![$ per 1M output tokens](charts/long_prompt_short_answer-open-cost.png)

## short_chat — open loop

At the lightest load (0.1), **model-api-gpt-oss-120b** had the lowest p95 TTFT (0.763 s). At the heaviest load measured (0.2), **model-api-gpt-oss-120b** was cheapest at $0.722 per 1M output tokens. The highest load that kept p95 TTFT within 1 s was 0.2 on model-api-gpt-oss-120b.

| target | load | ok reqs | err | 429s | TTFT p50 s | TTFT p95 s | TTFT p99 s | ITL p50 s | ITL p95 s | agg tok/s | goodput rps | $ / 1M out | client sat. |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| model-api-gpt-oss-120b | 0.100 | 12 | 0 | 0 | 0.209 | 0.763 | 0.944 | 0.004 | 0.006 | 14.011 | 0.133 | 0.687 | no |
| model-api-gpt-oss-120b | 0.200 | 12 | 0 | 0 | 0.197 | 0.292 | 0.338 | 0.005 | 0.008 | 16.829 | 0.212 | 0.722 | no |

![p95 TTFT (s)](charts/short_chat-open-latency.png)
![aggregate output tok/s](charts/short_chat-open-throughput.png)
![$ per 1M output tokens](charts/short_chat-open-cost.png)

## short_prompt_long_answer — open loop

At the lightest load (0.1), **model-api-gpt-oss-120b** had the lowest p95 TTFT (0.405 s). At the heaviest load measured (0.2), **model-api-gpt-oss-120b** was cheapest at $0.514 per 1M output tokens. The highest load that kept p95 TTFT within 1 s was 0.2 on model-api-gpt-oss-120b.

| target | load | ok reqs | err | 429s | TTFT p50 s | TTFT p95 s | TTFT p99 s | ITL p50 s | ITL p95 s | agg tok/s | goodput rps | $ / 1M out | client sat. |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| model-api-gpt-oss-120b | 0.100 | 12 | 0 | 0 | 0.277 | 0.405 | 0.425 | 0.005 | 0.007 | 130.752 | 0.128 | 0.514 | no |
| model-api-gpt-oss-120b | 0.200 | 12 | 0 | 0 | 0.223 | 0.388 | 0.393 | 0.005 | 0.006 | 195.446 | 0.191 | 0.514 | no |

![p95 TTFT (s)](charts/short_prompt_long_answer-open-latency.png)
![aggregate output tok/s](charts/short_prompt_long_answer-open-throughput.png)
![$ per 1M output tokens](charts/short_prompt_long_answer-open-cost.png)

## Cheapest target at each load

| prompt_set | mode | level | cheapest | cost_per_m_output |
|---|---|---|---|---|
| long_prompt_short_answer | open | 0.100 | model-api-gpt-oss-120b | 8.545 |
| long_prompt_short_answer | open | 0.200 | model-api-gpt-oss-120b | 8.312 |
| short_chat | open | 0.100 | model-api-gpt-oss-120b | 0.687 |
| short_chat | open | 0.200 | model-api-gpt-oss-120b | 0.722 |
| short_prompt_long_answer | open | 0.100 | model-api-gpt-oss-120b | 0.514 |
| short_prompt_long_answer | open | 0.200 | model-api-gpt-oss-120b | 0.514 |

## Cost crossovers

No crossover between adjacent load levels in these runs.

## First request of each run (cold or idle path)

| target | ttft_s |
|---|---|
| model-api-gpt-oss-120b | 0.438 |


## Provenance

Inputs:

- `short_chat-20261202T210211-94e811.jsonl` sha256:59c82175d8277c30
- `long_prompt_short_answer-20261202T210517-96c6a0.jsonl` sha256:8a26b3a5e386fee8
- `short_prompt_long_answer-20261202T210823-b91859.jsonl` sha256:e3b5173389201802

Per-row run IDs are in `summary.csv` (`run_ids` column).
