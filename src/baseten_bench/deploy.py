"""Push a Truss config as a dedicated deployment and record it for teardown.

    bench deploy --config deploy/custom-vllm-qwen3b --target targets/custom-vllm-qwen3b-l4.yaml --approve-spend

Authentication comes from the environment only: ``BASETEN_API_KEY`` is passed
to ``truss`` as ``BASETEN_TRUSS_AUTH_API_KEY`` together with
``BASETEN_TRUSS_AUTH_REMOTE_URL``, so no ``~/.trussrc`` is written.

The resolved target (with the real model ID) is written to
``results/targets/<name>.yaml``, which is gitignored, so account identifiers
never reach the repository. The new model and deployment IDs are appended to
``results/created_resources.jsonl`` *before* waiting for the build, so a crash
during the wait still leaves teardown something to remove.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from .common.budget import BudgetGuard
from .common.cost import gpu_time_cost
from .targets import load
from .teardown import record_created

REMOTE_URL = os.environ.get("BASETEN_REMOTE_URL", "https://app.baseten.co")
LOCAL_TARGETS = Path("results/targets")


def _truss_env() -> dict[str, str]:
    key = os.environ.get("BASETEN_API_KEY")
    if not key:
        raise RuntimeError("deploy needs $BASETEN_API_KEY")
    return {**os.environ, "BASETEN_TRUSS_AUTH_API_KEY": key, "BASETEN_TRUSS_AUTH_REMOTE_URL": REMOTE_URL}


def _ids(text: str) -> tuple[str | None, str | None]:
    """Pull model and deployment IDs from ``truss push --output json`` (or text) output."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            mid = obj.get("model_id") or (obj.get("model") or {}).get("id")
            did = obj.get("model_version_id") or obj.get("deployment_id") or (obj.get("deployment") or {}).get("id")
            if mid:
                return mid, did
    m = re.search(r"model-([a-z0-9]{6,})\.api\.baseten\.co", text) or re.search(r"/models/([a-z0-9]{6,})", text)
    d = re.search(r"/deployments/([a-z0-9]{6,})", text)
    return (m.group(1) if m else None), (d.group(1) if d else None)


def deploy(config_dir: str, target_file: str, guard: BudgetGuard, est_hours: float = 0.75,
           timeout_s: int = 3600) -> Path:
    target = load(target_file)
    est = gpu_time_cost(target.pricing.hourly, est_hours * 3600)
    guard.reserve(est, f"deploy:{target.name}")  # settled by the run that uses it
    cmd = ["truss", "push", config_dir, "--output", "json", "--no-wait", "--non-interactive"]
    proc = subprocess.run(cmd, env=_truss_env(), capture_output=True, text=True, timeout=timeout_s)
    out = proc.stdout + "\n" + proc.stderr
    mid, did = _ids(out)
    if mid:
        record_created(mid, did, target.name)
    if proc.returncode != 0 or not mid:
        tail = "\n".join(out.strip().splitlines()[-15:])
        raise RuntimeError(f"truss push failed (exit {proc.returncode}); model_id={mid}\n{tail}")
    LOCAL_TARGETS.mkdir(parents=True, exist_ok=True)
    resolved = LOCAL_TARGETS / Path(target_file).name
    resolved.write_text(Path(target_file).read_text().replace("REPLACE_MODEL_ID", mid))
    return resolved
