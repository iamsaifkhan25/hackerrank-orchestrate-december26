"""Minimal OpenAI Responses API client (standard library only).

* Structured output: every call passes a strict JSON schema and returns a dict.
* Usage: each call is appended to a thread-safe ledger used for usage_report.md.
* Cache: responses are stored under ``code/cache/llm`` keyed by a hash of the
  full request, so a rerun reproduces the same text without new spend. Pass
  ``cache_mode="refresh"`` (``--fresh`` on the CLI) to ignore stored answers.

The API key is read from ``OPENAI_API_KEY`` and is never written anywhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

API_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/") + "/responses"
TEXT_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.4-mini")
VISION_MODEL = os.environ.get("OPENAI_VISION_MODEL", TEXT_MODEL)
GATE_MODEL = os.environ.get("OPENAI_GATE_MODEL", "gpt-5.5")
CACHE_DIR = Path(__file__).resolve().parents[1] / "cache" / "llm"


class LLMUnavailable(RuntimeError):
    pass


@dataclass
class CallRecord:
    purpose: str
    case_id: str | None
    model: str
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    reasoning_tokens: int
    from_cache: bool
    latency_s: float


@dataclass
class Ledger:
    records: list[CallRecord] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)  # requests that returned no usable response
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, rec: CallRecord) -> None:
        with self.lock:
            self.records.append(rec)

    def add_failure(self, purpose: str, case_id: str | None, model: str, error: str) -> None:
        # Keep only the status: provider error bodies can echo request details.
        status = re.search(r"\bHTTP (\d{3})\b", error)
        kind = f"HTTP {status[1]}" if status else ("unavailable" if "not set" in error else "request failed")
        with self.lock:
            self.failures.append({"purpose": purpose, "case_id": case_id, "model": model, "error": kind})

    def dump(self, path: Path) -> None:
        with self.lock:
            path.write_text("\n".join(json.dumps(r.__dict__) for r in self.records) + "\n", encoding="utf-8")


LEDGER = Ledger()

# One lock per cache key: concurrent identical requests (several cases describing the same creative)
# wait for the first call and then read its cached answer, instead of each calling the API and
# overwriting each other's cache entry, which made reruns differ from the run that wrote the cache.
_KEY_LOCKS: dict[str, threading.Lock] = {}
_KEY_LOCKS_GUARD = threading.Lock()


def _key_lock(key: str) -> threading.Lock:
    with _KEY_LOCKS_GUARD:
        return _KEY_LOCKS.setdefault(key, threading.Lock())


class OpenAIClient:
    def __init__(self, cache_mode: str = "use", timeout: int = 180, max_retries: int = 6) -> None:
        self.api_key = os.environ.get("OPENAI_API_KEY")
        self.cache_mode = cache_mode  # use | refresh | off
        self.timeout = timeout
        self.max_retries = max_retries
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _post(self, body: dict) -> dict:
        if not self.api_key:
            raise LLMUnavailable("OPENAI_API_KEY is not set")
        data = json.dumps(body).encode("utf-8")
        delay = 2.0
        for attempt in range(self.max_retries):
            req = urllib.request.Request(API_URL, data=data, method="POST", headers={
                "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:500]
                if e.code in (429, 500, 502, 503, 504) and attempt < self.max_retries - 1:
                    time.sleep(delay + random.random())
                    delay = min(delay * 2, 60)
                    continue
                raise RuntimeError(f"OpenAI HTTP {e.code}: {detail}") from None
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt < self.max_retries - 1:
                    time.sleep(delay + random.random())
                    delay = min(delay * 2, 60)
                    continue
                raise RuntimeError(f"OpenAI request failed: {e}") from None
        raise RuntimeError("OpenAI request failed after retries")

    @staticmethod
    def _output_text(resp: dict) -> str:
        if resp.get("output_text"):
            return resp["output_text"]
        parts = []
        for item in resp.get("output", []):
            if item.get("type") == "message":
                for c in item.get("content", []):
                    if c.get("type") in ("output_text", "text"):
                        parts.append(c.get("text", ""))
        return "".join(parts)

    def structured(self, *, purpose: str, case_id: str | None, system: str, user_parts: list[dict],
                   schema: dict, schema_name: str, model: str | None = None,
                   reasoning_effort: str = "low", max_output_tokens: int = 6000) -> dict:
        """Run one structured call. ``user_parts`` are Responses API content parts."""
        model = model or TEXT_MODEL
        body = {
            "model": model,
            "input": [
                {"role": "system", "content": [{"type": "input_text", "text": system}]},
                {"role": "user", "content": user_parts},
            ],
            "text": {"format": {"type": "json_schema", "name": schema_name, "schema": schema, "strict": True}},
            "reasoning": {"effort": reasoning_effort},
            "max_output_tokens": max_output_tokens,
            "store": False,
        }
        key = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
        with _key_lock(key):
            return self._structured_locked(key, body, purpose=purpose, case_id=case_id, system=system,
                                           user_parts=user_parts, schema=schema, schema_name=schema_name, model=model,
                                           reasoning_effort=reasoning_effort, max_output_tokens=max_output_tokens)

    def _structured_locked(self, key: str, body: dict, *, purpose: str, case_id: str | None, system: str,
                           user_parts: list[dict], schema: dict, schema_name: str, model: str,
                           reasoning_effort: str, max_output_tokens: int) -> dict:
        path = CACHE_DIR / f"{key}.json"
        if self.cache_mode == "use" and path.exists():
            stored = json.loads(path.read_text(encoding="utf-8"))
            u = stored["usage"]
            LEDGER.add(CallRecord(purpose, case_id, model, u["input_tokens"], u["output_tokens"],
                                  u.get("cached_input_tokens", 0), u.get("reasoning_tokens", 0), True, 0.0))
            return stored["result"]
        t0 = time.time()
        try:
            resp = self._post(body)
        except (LLMUnavailable, RuntimeError) as exc:
            LEDGER.add_failure(purpose, case_id, model, str(exc))
            raise
        latency = time.time() - t0
        text = self._output_text(resp)
        usage = resp.get("usage") or {}
        u = {
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cached_input_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens", 0),
            "reasoning_tokens": (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0),
        }
        incomplete = resp.get("status") == "incomplete"
        # Incomplete calls are billed too, so they go in the ledger before any retry.
        LEDGER.add(CallRecord(purpose + ("_incomplete" if incomplete else ""), case_id, model, u["input_tokens"],
                              u["output_tokens"], u["cached_input_tokens"], u["reasoning_tokens"], False,
                              round(latency, 2)))
        if incomplete:
            if reasoning_effort != "low":
                return self.structured(purpose=purpose, case_id=case_id, system=system, user_parts=user_parts,
                                       schema=schema, schema_name=schema_name, model=model, reasoning_effort="low",
                                       max_output_tokens=max_output_tokens)
            raise RuntimeError(f"OpenAI response incomplete: {resp.get('incomplete_details')}")
        result = json.loads(text)
        if self.cache_mode != "off":
            path.write_text(json.dumps({"model": model, "purpose": purpose, "usage": u, "result": result},
                                       ensure_ascii=False), encoding="utf-8")
        return result


def text_part(text: str) -> dict:
    return {"type": "input_text", "text": text}


def image_part(data_url: str, detail: str = "low") -> dict:
    return {"type": "input_image", "image_url": data_url, "detail": detail}
