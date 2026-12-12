"""Token and cost report for a run (evaluation/usage_report.md)."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PRICING_PATH = Path(__file__).resolve().parents[1] / "config" / "pricing.json"


def _cost(model: str, inp: int, cached: int, out: int, pricing: dict) -> float | None:
    p = pricing.get(model)
    if not p:
        return None
    return ((inp - cached) * p["input"] + cached * p["cached_input"] + out * p["output"]) / 1_000_000


def summarize(records, pricing: dict) -> dict:
    by_model: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    by_purpose: dict[tuple[str, str], dict] = defaultdict(lambda: defaultdict(float))
    for r in records:
        for bucket in (by_model[r.model], by_purpose[(r.model, r.purpose)]):
            bucket["calls"] += 1
            bucket["live_calls"] += 0 if r.from_cache else 1
            bucket["input"] += r.input_tokens
            bucket["cached_input"] += r.cached_input_tokens
            bucket["output"] += r.output_tokens
            bucket["reasoning"] += r.reasoning_tokens
    for m, b in by_model.items():
        b["cost"] = _cost(m, int(b["input"]), int(b["cached_input"]), int(b["output"]), pricing) or 0.0
    for (m, _), b in by_purpose.items():
        b["cost"] = _cost(m, int(b["input"]), int(b["cached_input"]), int(b["output"]), pricing) or 0.0
    return {"by_model": by_model, "by_purpose": by_purpose}


def write_usage_report(records, n_requests: int, path: Path, run_meta: dict) -> None:
    pricing = json.loads(PRICING_PATH.read_text(encoding="utf-8"))
    s = summarize(records, pricing)
    tot = defaultdict(float)
    for b in s["by_model"].values():
        for k, v in b.items():
            tot[k] += v
    n = max(1, n_requests)
    failed = run_meta.get("failed_model_requests") or []
    fallbacks = run_meta.get("narrative_fallbacks") or []
    lines = [
        "# Token usage and cost report",
        "",
        f"Run: full scored dataset, {n_requests} requests from `{run_meta.get('input')}`, generated "
        f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}. This is the run that wrote the submitted `output.csv`.",
        "",
        "Provider: OpenAI (Responses API, standard tier). Prices per 1M tokens come from `config/pricing.json` "
        f"({pricing.get('_source', '')})",
        "",
        "Token counts are the `usage` figures returned by the API for each call. "
        + ("Every call in this run was made live (`--fresh`)." if run_meta.get("fresh") else
           "Calls served from the local response cache are counted with the token usage recorded when they were first "
           "made, so the totals reflect what producing this output costs; the live-call column shows how many hit the API in this run."),
        "",
        "## Totals",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Requests in run | {n_requests} |",
        f"| Model calls | {int(tot['calls'])} (live in this run: {int(tot['live_calls'])}) |",
        f"| Input tokens | {int(tot['input']):,} (of which cached: {int(tot['cached_input']):,}) |",
        f"| Output tokens | {int(tot['output']):,} (of which reasoning: {int(tot['reasoning']):,}) |",
        f"| Total tokens | {int(tot['input'] + tot['output']):,} |",
        f"| Average tokens per request | {(tot['input'] + tot['output']) / n:,.0f} |",
        f"| Estimated total cost | ${tot['cost']:.2f} |",
        f"| Estimated cost per request | ${tot['cost'] / n:.4f} |",
        f"| Failed model requests (no usage returned, not counted above) | {len(failed)} |",
        f"| Requests answered with template text | {len(fallbacks)}"
        + (f" ({', '.join(fallbacks)})" if fallbacks else "") + " |",
        "",
        "## By model",
        "",
        "| Model | Calls | Input tokens | Cached input | Output tokens | Total tokens | Est. cost (USD) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for m, b in sorted(s["by_model"].items()):
        lines.append(f"| {m} | {int(b['calls'])} | {int(b['input']):,} | {int(b['cached_input']):,} | {int(b['output']):,} | "
                     f"{int(b['input'] + b['output']):,} | {b['cost']:.2f} |")
    lines += ["", "## By model and purpose", "",
              "| Model | Purpose | Calls | Input tokens | Output tokens | Est. cost (USD) |",
              "| --- | --- | ---: | ---: | ---: | ---: |"]
    for (m, p), b in sorted(s["by_purpose"].items()):
        lines.append(f"| {m} | {p} | {int(b['calls'])} | {int(b['input']):,} | {int(b['output']):,} | {b['cost']:.2f} |")
    lines += ["", "Purposes: `creative_gate` checks a creative against a signed placement requirement (vision); "
              "`creative_describe` reads an ad's image or video frames (vision, shared across cases); `narrative` writes "
              "the recommendations, comparison wording and rationale for one request; `narrative_redraft` is the one "
              "rewrite asked for when that text quotes a budget figure that is not the request's (for example the "
              "brief's campaign total).", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
