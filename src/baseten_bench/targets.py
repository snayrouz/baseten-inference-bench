"""Benchmark targets. One small YAML (or JSON) file per target in ``targets/``.

Example::

    name: model-api-gpt-oss-120b
    kind: model_api            # model_api | dedicated | custom_server | fake
    base_url: https://inference.baseten.co/v1
    model: openai/gpt-oss-120b
    api_key_env: BASETEN_API_KEY
    pricing:
      mode: per_token          # per_token | gpu_hour
      input_per_m: 0.10
      output_per_m: 0.50
      source: config/prices-2026-12-02.yaml

For ``gpu_hour`` pricing give ``gpu``, ``price_per_hour`` and ``replicas``.
Dedicated targets also carry ``baseten: {model_id, deployment_id}`` so teardown
knows what to remove.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KINDS = {"model_api", "dedicated", "custom_server", "fake"}


@dataclass
class Pricing:
    mode: str  # per_token | gpu_hour | free
    input_per_m: float = 0.0
    output_per_m: float = 0.0
    gpu: str | None = None
    price_per_hour: float = 0.0
    replicas: int = 1
    source: str | None = None

    @property
    def hourly(self) -> float:
        return self.price_per_hour * self.replicas


@dataclass
class Target:
    name: str
    kind: str
    base_url: str
    model: str
    pricing: Pricing
    api_key_env: str | None = None
    auth_scheme: str = "Bearer"
    extra_body: dict[str, Any] = field(default_factory=dict)
    baseten: dict[str, Any] = field(default_factory=dict)
    path: str | None = None

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    def headers(self) -> dict[str, str]:
        if not self.api_key_env:
            return {}
        key = os.environ.get(self.api_key_env)
        if not key:
            raise RuntimeError(f"target '{self.name}' needs ${self.api_key_env} in the environment")
        return {"Authorization": f"{self.auth_scheme} {key}"}

    @property
    def is_paid(self) -> bool:
        return self.pricing.mode != "free"


def _load_mapping(path: Path) -> dict[str, Any]:
    text = path.read_text()
    if path.suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("pyyaml is not installed; use a .json target file") from exc
        return yaml.safe_load(text) or {}
    return json.loads(text)


def from_dict(d: dict[str, Any], path: str | None = None) -> Target:
    missing = [k for k in ("name", "kind", "base_url", "model") if not d.get(k)]
    if missing:
        raise ValueError(f"{path or 'target'}: missing {', '.join(missing)}")
    if d["kind"] not in KINDS:
        raise ValueError(f"{path}: kind must be one of {sorted(KINDS)}")
    p = dict(d.get("pricing") or {"mode": "free"})
    if p.get("mode") not in ("per_token", "gpu_hour", "free"):
        raise ValueError(f"{path}: pricing.mode must be per_token, gpu_hour or free")
    if p["mode"] == "gpu_hour" and not p.get("price_per_hour"):
        raise ValueError(f"{path}: gpu_hour pricing needs price_per_hour")
    return Target(name=d["name"], kind=d["kind"], base_url=d["base_url"], model=d["model"],
                  pricing=Pricing(**p), api_key_env=d.get("api_key_env"),
                  auth_scheme=d.get("auth_scheme", "Bearer"),
                  extra_body=d.get("extra_body") or {}, baseten=d.get("baseten") or {}, path=path)


def load(path: str | os.PathLike) -> Target:
    p = Path(path)
    return from_dict(_load_mapping(p), str(p))


def load_dir(directory: str | os.PathLike) -> list[Target]:
    d = Path(directory)
    files = sorted([*d.glob("*.yaml"), *d.glob("*.yml"), *d.glob("*.json")])
    return [load(f) for f in files]
