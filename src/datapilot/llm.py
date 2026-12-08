"""OpenAI-compatible chat client, usable against vLLM or any hosted endpoint."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass


@dataclass
class Completion:
    text: str
    prompt_tokens: int
    completion_tokens: int
    latency_s: float


class LLM:
    def __init__(self, base_url: str, model: str, api_key: str = "EMPTY",
                 thinking: bool = False, timeout: float = 180.0) -> None:
        from openai import OpenAI

        self.model = model
        self.client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=2)
        # Qwen3 emits a reasoning trace unless told not to; the agent only reads
        # the action, so the trace is pure cost.
        self.extra = {} if thinking else {"chat_template_kwargs": {"enable_thinking": False}}

    @classmethod
    def from_env(cls, prefix: str) -> "LLM":
        return cls(
            base_url=os.environ[f"{prefix}_URL"],
            model=os.environ[f"{prefix}_MODEL"],
            api_key=os.environ.get(f"{prefix}_KEY", "EMPTY"),
            thinking=os.environ.get(f"{prefix}_THINKING", "0") == "1",
        )

    def chat(self, messages: list[dict], temperature: float = 0.0, max_tokens: int = 400) -> Completion:
        started = time.perf_counter()
        r = self.client.chat.completions.create(
            model=self.model, messages=messages, temperature=temperature,
            max_tokens=max_tokens, extra_body=self.extra or None,
        )
        u = r.usage
        return Completion((r.choices[0].message.content or "").strip(),
                          getattr(u, "prompt_tokens", 0) or 0,
                          getattr(u, "completion_tokens", 0) or 0,
                          time.perf_counter() - started)

    def complete(self, messages: list[dict], temperature: float = 0.0, max_tokens: int = 400) -> str:
        return self.chat(messages, temperature, max_tokens).text
