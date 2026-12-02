"""Seeded synthetic prompt sets with controlled length distributions.

Prompts are built from a fixed neutral vocabulary so that they contain no
personal or copyrighted text and are identical across machines for the same
seed. Lengths are in words; the server's ``usage`` field gives real token
counts, and planning uses ``TOKENS_PER_WORD`` only for spend estimates.

Shapes:

- ``short_chat``: about 40–120 word prompt, up to 128 output tokens
- ``long_prompt_short_answer``: about 1,500–3,000 word prompt, up to 32 output tokens (RAG-style)
- ``short_prompt_long_answer``: about 20–60 word prompt, up to 1,024 output tokens (generation-heavy)
"""
from __future__ import annotations

import random
from dataclasses import dataclass

TOKENS_PER_WORD = 1.35  # planning estimate only; never used for reported numbers

_VOCAB = (
    "system latency queue request token batch model cache memory region replica "
    "throughput budget schedule metric signal window buffer stream packet route "
    "service record ledger planner sensor river valley orchard harvest barrel cellar "
    "granite meadow canyon harbor lantern compass atlas ember willow cobalt amber "
    "velvet copper silver maple cedar birch spruce falcon heron otter badger "
    "analyze compare summarize describe estimate classify explain outline list"
).split()

_TASKS = {
    "short_chat": "Answer briefly and clearly.",
    "long_prompt_short_answer": "Read the notes above and reply with the three most frequent words only.",
    "short_prompt_long_answer": "Write a long, detailed, numbered explanation covering every term above.",
}


@dataclass(frozen=True)
class PromptShape:
    name: str
    min_words: int
    max_words: int
    max_tokens: int


SHAPES = {
    "short_chat": PromptShape("short_chat", 40, 120, 128),
    "long_prompt_short_answer": PromptShape("long_prompt_short_answer", 1500, 3000, 32),
    "short_prompt_long_answer": PromptShape("short_prompt_long_answer", 20, 60, 1024),
}


@dataclass(frozen=True)
class Prompt:
    set_name: str
    index: int
    text: str
    words: int
    max_tokens: int

    def messages(self) -> list[dict[str, str]]:
        return [{"role": "user", "content": self.text}]


def build(set_name: str, n: int = 64, seed: int = 1234) -> list[Prompt]:
    """``n`` prompts of one shape. Same (set, n, seed) -> identical prompts."""
    if set_name not in SHAPES:
        raise ValueError(f"unknown prompt set {set_name!r}; choose from {sorted(SHAPES)}")
    shape = SHAPES[set_name]
    rng = random.Random(f"{set_name}:{seed}")
    out = []
    for i in range(n):
        words = rng.randint(shape.min_words, shape.max_words)
        body = " ".join(rng.choice(_VOCAB) for _ in range(words))
        text = f"Request {i}. Notes: {body}\n\n{_TASKS[set_name]}"
        out.append(Prompt(set_name, i, text, words, shape.max_tokens))
    return out


def estimate_tokens(prompts: list[Prompt]) -> tuple[int, int]:
    """(input, max output) tokens for planning spend; an upper-bound-ish guess."""
    tin = sum(int(p.words * TOKENS_PER_WORD) + 20 for p in prompts)
    tout = sum(p.max_tokens for p in prompts)
    return tin, tout
