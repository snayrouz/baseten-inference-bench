"""Remove or scale to zero every dedicated deployment this project created.

Only resources recorded in ``results/created_resources.jsonl`` are touched;
nothing is discovered by listing the account. Each line looks like::

    {"model_id": "abc123", "deployment_id": "xyz789", "target": "dedicated-qwen-l4"}

Actions (Management API, base ``https://api.baseten.co``):

- ``deactivate`` (default): ``POST /v1/models/{model_id}/deployments/{deployment_id}/deactivate``
- ``delete``: ``DELETE /v1/models/{model_id}/deployments/{deployment_id}``, or
  ``DELETE /v1/models/{model_id}`` when no deployment ID was recorded

Every attempt and its HTTP status is appended to ``results/teardown.jsonl``.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from .common.http_stream import request

API_BASE = os.environ.get("BASETEN_MANAGEMENT_API", "https://api.baseten.co")
REGISTRY = Path("results/created_resources.jsonl")
LOG = Path("results/teardown.jsonl")


def record_created(model_id: str, deployment_id: str | None, target: str,
                   registry: Path = REGISTRY) -> None:
    registry.parent.mkdir(parents=True, exist_ok=True)
    with open(registry, "a") as fh:
        fh.write(json.dumps({"ts": time.time(), "model_id": model_id,
                             "deployment_id": deployment_id, "target": target}) + "\n")


def created(registry: Path = REGISTRY) -> list[dict[str, Any]]:
    if not registry.exists():
        return []
    seen: dict[tuple, dict] = {}
    for line in registry.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            seen[(r["model_id"], r.get("deployment_id"))] = r
    return list(seen.values())


async def _one(res: dict, action: str, key: str, base: str, rf: Callable) -> dict:
    mid, did = res["model_id"], res.get("deployment_id")
    if action == "deactivate" and did:
        method, path = "POST", f"/v1/models/{mid}/deployments/{did}/deactivate"
    elif did:
        method, path = "DELETE", f"/v1/models/{mid}/deployments/{did}"
    else:
        method, path = "DELETE", f"/v1/models/{mid}"
    out = {"ts": time.time(), "model_id": mid, "deployment_id": did, "action": action,
           "method": method, "path": path, "status": None, "error": None}
    try:
        async with rf(method, base + path, headers={"Authorization": f"Bearer {key}"},
                      json_body={} if method == "POST" else None, read_timeout=60) as r:
            out["status"] = r.status
            if r.status >= 300 and r.status != 404:
                out["error"] = (await r.read())[:300].decode("utf-8", "replace")
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


async def teardown(action: str = "deactivate", registry: Path = REGISTRY, log_path: Path = LOG,
                   base: str = API_BASE, request_fn: Callable = request,
                   api_key_env: str = "BASETEN_API_KEY") -> list[dict]:
    if action not in ("deactivate", "delete"):
        raise ValueError("action must be deactivate or delete")
    resources = created(registry)
    if not resources:
        return []
    key = os.environ.get(api_key_env)
    if not key:
        raise RuntimeError(f"teardown needs ${api_key_env}")
    results = []
    for res in resources:
        r = await _one(res, action, key, base, request_fn)
        if r["error"]:  # one retry; a second failure is reported, not looped
            await asyncio.sleep(2)
            r = await _one(res, action, key, base, request_fn)
        results.append(r)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as fh:
        for r in results:
            fh.write(json.dumps(r) + "\n")
    return results
