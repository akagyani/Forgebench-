"""litellm wrapper: structured JSON in/out, schema validation with error-feedback retries,
and token/latency logging.

Secrets are read ONLY from the environment (``ANTHROPIC_API_KEY`` / ``GEMINI_API_KEY``),
which litellm picks up itself. Nothing key-like is ever written to disk or logs.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from .schemas import write_lf

T = TypeVar("T", bound=BaseModel)

DEFAULT_MODELS = {
    "ANTHROPIC_API_KEY": "anthropic/claude-sonnet-5-5",
    "GEMINI_API_KEY": "gemini/gemini-3.8-flash",
}

_LOG_DIR = Path(os.environ.get("FORGEBENCH_EVIDENCE_DIR", "evidence"))


class LLMError(RuntimeError):
    pass


def set_log_dir(path: str | Path) -> None:
    global _LOG_DIR
    _LOG_DIR = Path(path)


def resolve_model() -> str:
    """FORGEBENCH_MODEL wins; otherwise pick by which API key is present in the env."""
    if os.environ.get("FORGEBENCH_MODEL"):
        return os.environ["FORGEBENCH_MODEL"]
    for key, model in DEFAULT_MODELS.items():
        if os.environ.get(key):
            return model
    raise LLMError(
        "No LLM credentials: export ANTHROPIC_API_KEY or GEMINI_API_KEY (or set FORGEBENCH_MODEL "
        "for a provider whose key litellm reads from the environment)."
    )


def extract_json(text: str) -> object:
    """Parse JSON from a model reply, tolerating ```json fences and leading/trailing prose."""
    text = (text or "").strip()
    if not text:
        raise ValueError("empty model reply")
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        snippet = text[start : end + 1] if (start != -1 and end > start) else text
        try:
            return json.loads(snippet)
        except json.JSONDecodeError:
            import json_repair
            return json_repair.loads(snippet)


def _log_call(record: dict) -> None:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(_LOG_DIR / "llm_calls.jsonl", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def _trace(stage: str, task_id: str | None, attempt: int, messages: list[dict], reply: str) -> str:
    digest = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()[:12]
    name = f"{stage}-{task_id or 'global'}-{attempt}-{digest}.json"
    write_lf(
        _LOG_DIR / "llm_traces" / name,
        json.dumps({"messages": messages, "reply": reply}, indent=2) + "\n",
    )
    return name


def complete_json(
    system: str,
    user: str,
    model_cls: type[T],
    *,
    stage: str,
    task_id: str | None = None,
    max_attempts: int = 6,
    temperature: float = 0.0,
    max_tokens: int = 16000,
) -> T:
    """Ask for JSON matching ``model_cls``; on parse/validation failure feed the error back."""
    import litellm  # imported lazily so offline stages/tests never need it
    litellm.drop_params = True
    litellm.num_retries = 0
    litellm.drop_params = True
    litellm.num_retries = 0

    model = resolve_model()
    schema = json.dumps(model_cls.model_json_schema(), indent=1)
    sys_msg = (
        system.rstrip()
        + "\n\nReply with ONE JSON object only (no prose, no markdown fences) that validates against "
        + "this JSON Schema:\n"
        + schema
    )
    messages: list[dict] = [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user},
    ]
    last_err = ""
    for attempt in range(1, max_attempts + 1):
        t0 = time.monotonic()
        fallbacks = [m for m in ("gemini/gemini-3-flash-preview", "gemini/gemini-3.8-flash", "gemini/gemini-3.7-flash", "gemini/gemini-3.5-flash-lite") if m != model]
        kwargs: dict = dict(model=model, messages=messages, temperature=temperature, max_tokens=max_tokens, reasoning_effort="low", fallbacks=fallbacks)
        try:
            if litellm.supports_response_schema(model=model):
                if not model.startswith("gemini/"):
                    kwargs["response_format"] = model_cls
        except Exception:  # unknown model in litellm's table -> prompt-only JSON
            pass
        try:
            resp = _call(litellm, kwargs)
        except Exception as api_exc:
            last_err = f"{type(api_exc).__name__}: {str(api_exc)[:400]}"
            time.sleep(min(30, 8 * attempt))
            continue
        latency = time.monotonic() - t0
        reply = resp.choices[0].message.content or ""
        if not reply.strip():
            print("EMPTY REPLY, finish_reason =", resp.choices[0].finish_reason, flush=True)
        usage = getattr(resp, "usage", None)
        record = {
            "stage": stage,
            "task_id": task_id,
            "model": model,
            "attempt": attempt,
            "latency_s": round(latency, 3),
            "prompt_tokens": getattr(usage, "prompt_tokens", None),
            "completion_tokens": getattr(usage, "completion_tokens", None),
        }
        try:
            obj = model_cls.model_validate(extract_json(reply))
            record["ok"] = True
            record["trace"] = _trace(stage, task_id, attempt, messages, reply)
            _log_call(record)
            return obj
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            last_err = str(exc)[:3000]
            record["ok"] = False
            record["error"] = last_err[:500]
            record["trace"] = _trace(stage, task_id, attempt, messages, reply)
            _log_call(record)
            messages = messages + [
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": "Your reply was rejected:\n"
                    + last_err
                    + "\nReturn corrected JSON only, matching the schema exactly.",
                },
            ]
    raise LLMError(f"{stage}: no valid JSON after {max_attempts} attempts: {last_err}")


_LAST = [0.0]


def _call(litellm, kwargs):
    """Pace requests (~10/min) and wait out free-tier 429s instead of burning attempts."""
    for _ in range(15):
        gap = 6.0 - (time.monotonic() - _LAST[0])
        if gap > 0:
            time.sleep(gap)
        _LAST[0] = time.monotonic()
        try:
            return litellm.completion(**kwargs)
        except litellm.RateLimitError:
            print("rate limited by provider; waiting 35s ...", flush=True)
            time.sleep(35)
        except (litellm.APIConnectionError, litellm.Timeout):
            print("network hiccup; retrying in 10s ...", flush=True)
            time.sleep(10)
    raise LLMError("still rate limited after 15 waits")
