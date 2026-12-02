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

## Platform documentation review

_To be filled in during M1, before any code calls Baseten._
