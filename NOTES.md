# Engineering notes

Open questions, assumptions and places where the platform docs differ from the
original plan. Facts that could not be confirmed are marked **TODO** and kept as
config values rather than hard-coded.

## Environment

- `httpx` is not installed in the build environment, so the load generator uses
  `src/baseten_bench/common/http_stream.py`, a small standard-library asyncio
  HTTP/1.1 client (one request per connection, chunked/SSE streaming,
  `HTTPS_PROXY` CONNECT). Connection setup is therefore included in each
  request's time to first token; this is recorded per run as
  `client: stdlib-http1` so it can be compared with a pooled client later.
- Charts use matplotlib if present; tables render without it.

## Platform documentation review (read 2026-12-02)

Sources: [overview](https://docs.baseten.co/overview),
[Model APIs](https://docs.baseten.co/inference/model-apis/overview),
[chat completions reference](https://docs.baseten.co/reference/inference-api/chat-completions),
[calling a deployed model](https://docs.baseten.co/inference/calling-your-model),
[custom Docker server](https://docs.baseten.co/development/model/custom-server),
[Management API](https://docs.baseten.co/reference/management-api/overview),
[pricing](https://www.baseten.co/pricing/),
[terms](https://www.baseten.co/terms-and-conditions).

### Confirmed

| Topic | What the docs say | Where it lives in code |
|---|---|---|
| Model API endpoint | `POST https://inference.baseten.co/v1/chat/completions`, model given as an `org/model` slug | `targets/model-api-*.yaml` |
| Dedicated / custom-server endpoint | `https://model-{model_id}.api.baseten.co/environments/production/sync/v1` + `/chat/completions` | `targets/dedicated-*.yaml`, `targets/custom-vllm-*.yaml` |
| Auth | `Authorization: Bearer <key>`; `Api-Key <key>` also accepted | `auth_scheme` per target, default `Bearer` |
| Streamed usage | Only with `stream_options.include_usage: true`; arrives in the final chunk | always sent; runs flag `usage_missing` |
| `max_completion_tokens` | Not in the Model API schema, which disallows extra fields | harness sends `max_tokens` only |
| Mid-stream failure | A stream can fail after HTTP 200 with no new status | recorder marks `incomplete_stream` when `[DONE]`/`finish_reason` never arrives |
| Rate-limit headers | `x-ratelimit-*` on responses; limits are per minute, values not published | recorded on 429 |
| Custom server config | `base_image.image`, `docker_server.{start_command, server_port, predict_endpoint, readiness_endpoint, liveness_endpoint}`, `resources.{accelerator, use_gpu}`; port 8080 reserved | `deploy/custom-vllm/config.yaml` |
| Management API | Base `https://api.baseten.co`, Bearer auth. `DELETE /v1/models/{model_id}`, `DELETE /v1/models/{model_id}/deployments/{deployment_id}`, `POST .../deployments/{deployment_id}/deactivate`, `PATCH .../deployments/{deployment_id}/autoscaling_settings` | `teardown.py` |
| Prices | Read from the public pricing page on 2026-12-02, e.g. H100 $6.50/h, L4 $0.8484/h, GPT OSS 120B $0.10 in / $0.50 out per 1M tokens | `config/prices-2026-12-02.yaml` |
| Benchmark publication | Terms list no benchmarking clause; 4.3(c) bars reverse engineering and 4.3(e) bars building a competing product. Neither is what this project does. Re-check before publishing. | README "Reproducing" section |

### Mismatches with the original plan

- The plan says Model APIs are OpenAI-compatible. They are, and they also accept the Anthropic Messages format. Only Chat Completions is used here.
- Most Model API models reason by default. Reasoning tokens arrive before any
  visible content. The harness therefore records two timestamps: the first
  streamed token of any kind (`first_token`) and the first visible content
  token (`first_content`). TTFT means `first_token` everywhere in the report.
- Model API regions are not fixed, so a run cannot pin a region without a
  support-enabled compliance policy. Reports print "region: not pinned".
- `baseten model push` is the documented deploy command for no-build images;
  the `truss` CLI is not installed in the build environment. Deploys happen
  from your machine (see README), and teardown only touches IDs listed in
  `results/created_resources.jsonl`.

### TODO (unconfirmed, kept as config)

- **TODO** Field names returned by `GET /v1/instance_type_prices`. Prices are a dated config file until this is verified against a live response.
- **TODO** Body schema for `PATCH .../autoscaling_settings`. `min_replica: 0` is assumed. Teardown defaults to `deactivate`, which needs no body.
- **TODO** Whether dedicated Engine-Builder deployments honour `stream_options.include_usage`. The recorder flags any run where usage is missing.
- **TODO** Per-minute rate limits on the account. The open-loop sweep stops a level early on sustained 429s.

## Findings from the first real run (2026-12-02)

- **Account rate limit.** Response headers on this account show
  `x-ratelimit-limit-requests: 15` (per minute) and
  `x-ratelimit-limit-tokens: 100000`. The first 429 came on the 10th request,
  about 8 s into a concurrency-1 run, so a concurrency sweep on the Model API
  measures the account quota rather than the service. 429s are now recorded
  as `rate_limited` and shown in their own report column. Concurrency sweeps
  wait until the limit is raised; until then only low-rate open-loop runs are
  meaningful.
- **Reasoning budget.** With default settings, `openai/gpt-oss-120b` spent all
  128 `max_tokens` on reasoning and produced no visible content
  (`finish_reason: length`). The target now sends the documented
  `reasoning_effort: low`. `usage.completion_tokens_details.reasoning_tokens`
  is recorded per request.
- **Custom deployments disabled.** `truss push` (0.18.44, auth from
  `BASETEN_TRUSS_AUTH_API_KEY` / `BASETEN_TRUSS_AUTH_REMOTE_URL`, no
  `~/.trussrc`) reached the API for both the vLLM custom server and the
  Engine-Builder config and was refused with "account does not support
  deploying custom models". Support has to enable this. Nothing was created.
- Hosts a cloud runner needs: `inference.baseten.co`, `api.baseten.co`,
  `app.baseten.co` (truss uses GraphQL there), `*.api.baseten.co` (per-model
  endpoints) and S3 (`*.s3.amazonaws.com`) for the truss upload.
- **Sandbox runner.** A Baseten Sandbox (Python App image, 2 vCPU / 4 GiB,
  Oregon) runs the harness inside Baseten's network. Short chat at 0.2 req/s
  from the sandbox: TTFT p50 0.20 s, p95 0.24 s; from the external workspace:
  p50 0.20 s, p95 0.29 s. The network path mainly affects the tail and the
  first request. Sandbox tokens come from `POST /v1/token` with
  `{"scopes": ["sandboxes"]}` and last two hours.

## Status (paused 2026-12-02)

M2 done at low rate. Waiting on account verification (15 → 120 RPM) and
dedicated GPU enablement. Planned next: model comparison, reasoning effort
sweep and session-affinity cache study on Model APIs, run from the sandbox.
