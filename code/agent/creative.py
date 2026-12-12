"""Creative inspection: frames from the media viewers actually saw, plus model reads.

Video frames come from the delivery's played window, taken from
``video_segment_metrics`` (timestamps are measured from the start of the linked
original video). A gallery ad lists several image paths in ``media_path``.
Model results are cached by the LLM client, so each ad window is read once and
reused across the cases that cite it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from functools import lru_cache
from pathlib import Path

from .data import DataStore
from .llm import GATE_MODEL, VISION_MODEL, OpenAIClient, image_part, text_part

FRAME_DIR = Path(__file__).resolve().parents[1] / "cache" / "frames"


def media_paths(ad: dict) -> list[str]:
    return [p.strip() for p in (ad.get("media_path") or "").splitlines() if p.strip()]


def is_video(ad: dict) -> bool:
    return any(p.endswith(".mp4") for p in media_paths(ad))


def fmt_ts(ms: float) -> str:
    s = ms / 1000.0
    m, sec = divmod(s, 60)
    return f"{int(m):02d}:{sec:04.1f}" if sec % 1 else f"{int(m):02d}:{int(sec):02d}"


@lru_cache(maxsize=128)
def duration_ms(path: Path) -> float:
    """Probe each read-only kickoff video once where possible across media requests."""
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True).stdout.strip()
    return float(out) * 1000.0


def _frame(path: Path, at_ms: float | None, width: int = 512) -> bytes:
    FRAME_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{path.name}|{at_ms}|{width}".encode()).hexdigest()[:16]
    out = FRAME_DIR / f"{key}.jpg"
    if not out.exists():
        cmd = ["ffmpeg", "-v", "error", "-y"]
        if at_ms is not None:
            cmd += ["-ss", f"{at_ms / 1000.0:.3f}"]
        cmd += ["-i", str(path), "-frames:v", "1", "-vf", f"scale='min({width},iw)':-2", "-q:v", "4", str(out)]
        subprocess.run(cmd, capture_output=True, check=True)
    return out.read_bytes()


def data_url(jpg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii")


def played_window(ds: DataStore, delivery_id: str | None, as_of: str | None = None) -> tuple[float, float] | None:
    if not delivery_id:
        return None
    segs = [s for s in ds.segments_by_delivery.get(delivery_id, []) if not as_of or s["reported_on"] <= as_of]
    if not segs:
        return None
    return (min(s["segment_start_ms"] for s in segs), max(s["segment_end_ms"] for s in segs))


def frames_for(ds: DataStore, ad: dict, window: tuple[float, float] | None, n: int = 4) -> list[tuple[str, str]]:
    """[(label, data_url)] for an ad. Images give one frame per gallery card."""
    out = []
    paths = [ds.root / p for p in media_paths(ad)]
    for i, p in enumerate(paths):
        if not p.exists():
            continue
        if p.suffix == ".mp4":
            dur = duration_ms(p)
            lo, hi = window if window else (0.0, dur)
            hi = min(hi, dur - 50)
            span = max(hi - lo, 1.0)
            points = [lo + 100] + [lo + span * k / (n - 1) for k in range(1, n - 1)] + [hi - 100] if n > 1 else [lo + 100]
            for t in points:
                t = max(0.0, min(t, dur - 60))
                out.append((f"frame at {fmt_ts(t)}", data_url(_frame(p, t))))
        else:
            label = f"gallery card {i + 1} of {len(paths)}" if len(paths) > 1 else "image"
            out.append((label, data_url(_frame(p, None, width=640))))
    return out


GATE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["satisfies", "confidence", "observed", "reference", "reason"],
    "properties": {
        "satisfies": {"type": "boolean"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "observed": {"type": "string", "description": "What is actually visible or written, in one or two sentences."},
        "reference": {"type": "string", "description": "Exact timestamp range, image detail or quoted copy line."},
        "reason": {"type": "string", "description": "Why the creative does or does not meet the requirement."},
    },
}

GATE_SYSTEM = (
    "You audit paid-media creatives against a signed placement requirement. Judge only what a viewer of this "
    "delivery actually saw: the supplied frames (from the played window when a window is given), the ad copy and "
    "the CTA button. Do not assume content that is not visible. A requirement about body-copy language is judged "
    "on the ad copy text; a requirement about the image or video is judged on the frames. If the requirement "
    "excludes something that is present, the creative fails. Quote copy exactly and give timestamps as mm:ss."
)


GROUP_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["candidates"],
    "properties": {"candidates": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["ad_id", "satisfies", "confidence", "observed", "reference", "reason"],
        "properties": {
            "ad_id": {"type": "string"},
            "satisfies": {"type": "boolean"},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "observed": {"type": "string", "description": "What this candidate's viewers actually saw."},
            "reference": {"type": "string", "description": "A timestamp range such as 00:00.4–00:04.4, an image detail, or a quoted copy line from THIS candidate. Never restate the requirement."},
            "reason": {"type": "string"},
        }}}},
}

GROUP_SYSTEM = GATE_SYSTEM + (
    " Several candidates competing for the same placement are shown together. Judge each one independently "
    "against the requirement, but use the contrast between them: a requirement usually describes what one "
    "version shows and another does not. Treat a three-quarter or mostly frontal running shot as forward-facing; "
    "treat a shot that frames the ear or device from the side as a side profile."
)


def check_requirement_group(client: OpenAIClient, ds: DataStore, case: dict, requirement: str,
                            targets: list[dict], model: str | None = None) -> dict[str, dict]:
    """Judge every ad competing for one placement requirement in a single call."""
    parts = [text_part(f"Signed requirement for this placement: {requirement}")]
    windows = {}
    for t in targets:
        ad = ds.ads[t["ad_id"]]
        window = None
        for d in t.get("delivery_ids", []):
            window = played_window(ds, d, case["as_of"]) or window
        windows[t["ad_id"]] = window
        frames = frames_for(ds, ad, window, n=5)
        head = [f"--- Candidate {ad['ad_id']} ({ad['brand']}). CTA button: {ad['cta'] or 'none'}.",
                f"Ad copy: {ad['ad_copy'] or '(none)'}"]
        if window:
            head.append(f"Played window in this placement: {fmt_ts(window[0])}–{fmt_ts(window[1])} of the original video.")
        if not frames:
            head.append("No attached image or video (copy-only unit).")
        parts.append(text_part("\n".join(head)))
        for label, url in frames:
            parts.append(text_part(f"{ad['ad_id']} {label}"))
            parts.append(image_part(url, detail="high"))
    res = client.structured(purpose="creative_gate", case_id=case["case_id"], system=GROUP_SYSTEM, user_parts=parts,
                            schema=GROUP_SCHEMA, schema_name="creative_gate_group", model=model or GATE_MODEL,
                            reasoning_effort="medium", max_output_tokens=3000)
    out = {}
    by_ad = {c["ad_id"]: c for c in res["candidates"]}
    for t in targets:
        c = dict(by_ad.get(t["ad_id"]) or {"satisfies": None, "confidence": "low", "observed": "", "reference": "",
                                            "reason": "No judgement returned."})
        w = windows[t["ad_id"]]
        c.update(window=[fmt_ts(w[0]), fmt_ts(w[1])] if w else None, source_id=t["source_id"], requirement=requirement)
        out[t["ad_id"]] = c
    return out


def check_requirement(client: OpenAIClient, ds: DataStore, case: dict, target: dict) -> dict:
    ad = ds.ads[target["ad_id"]]
    window = None
    for d in target.get("delivery_ids", []):
        window = played_window(ds, d, case["as_of"]) or window
    frames = frames_for(ds, ad, window, n=5)
    desc = [
        f"Signed requirement for this placement: {target['requirement']}",
        f"Ad {ad['ad_id']} ({ad['brand']}). CTA button: {ad['cta'] or 'none'}.",
        f"Ad copy: {ad['ad_copy'] or '(none)'}",
    ]
    if window:
        desc.append(f"Played window in this placement: {fmt_ts(window[0])}–{fmt_ts(window[1])} of the original video.")
    if not frames:
        desc.append("This ad has no attached image or video (copy-only unit).")
    parts = [text_part("\n".join(desc))]
    for label, url in frames:
        parts.append(text_part(label))
        parts.append(image_part(url, detail="high"))
    res = client.structured(purpose="creative_gate", case_id=case["case_id"], system=GATE_SYSTEM, user_parts=parts,
                            schema=GATE_SCHEMA, schema_name="creative_gate", model=VISION_MODEL,
                            reasoning_effort="low", max_output_tokens=1500)
    res["window"] = [fmt_ts(window[0]), fmt_ts(window[1])] if window else None
    res["source_id"] = target["source_id"]
    res["requirement"] = target["requirement"]
    return res


DESCRIBE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "timeline", "visible_text", "product_moment", "notes"],
    "properties": {
        "summary": {"type": "string"},
        "timeline": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["at", "shows"],
            "properties": {"at": {"type": "string"}, "shows": {"type": "string"}}}},
        "visible_text": {"type": "array", "items": {"type": "string"}},
        "product_moment": {"type": "string", "description": "When and how the product, offer or next step first appears."},
        "notes": {"type": "string"},
    },
}

DESCRIBE_SYSTEM = (
    "You describe ad creatives for a media buyer. Be literal and specific: people, objects, setting, on-screen "
    "text (quote it exactly), product shots and when they appear. For video frames use the given timestamps. "
    "Keep each field short."
)


def describe(client: OpenAIClient, ds: DataStore, ad_id: str, window: tuple[float, float] | None,
             case_id: str | None = None) -> dict:
    ad = ds.ads[ad_id]
    frames = frames_for(ds, ad, window, n=6 if is_video(ad) else 1)
    if not frames:
        return {"summary": "Copy-only unit with no attached image or video.", "timeline": [], "visible_text": [],
                "product_moment": "", "notes": ""}
    parts = [text_part(f"Ad {ad_id} ({ad['brand']}, {ad['ad_source']}). CTA: {ad['cta'] or 'none'}. Copy: {ad['ad_copy'] or '(none)'}"
                       + (f"\nWindow: {fmt_ts(window[0])}–{fmt_ts(window[1])}" if window else ""))]
    for label, url in frames:
        parts.append(text_part(label))
        parts.append(image_part(url, detail="low"))
    res = client.structured(purpose="creative_describe", case_id=case_id, system=DESCRIBE_SYSTEM, user_parts=parts,
                            schema=DESCRIBE_SCHEMA, schema_name="creative_description", model=VISION_MODEL,
                            reasoning_effort="low", max_output_tokens=1500)
    res["window"] = [fmt_ts(window[0]), fmt_ts(window[1])] if window else None
    return res


def describe_cache_key(ad_id: str, window) -> str:
    return json.dumps([ad_id, window])
