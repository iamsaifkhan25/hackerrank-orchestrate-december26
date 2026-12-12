"""Deterministic evidence: metric rows, A/B arm results, segment tables and citations.

Everything numeric in the output comes from here. The narrative layer receives
these structures and may only describe them.
"""

from __future__ import annotations

import re
from datetime import date

from .creative import fmt_ts
from .data import DataStore
from .metrics import CONFIRMED, PENDING, meets, outcome_reading, secondary_reading
from .planner import Evaluated, Plan


def r2(x):
    return None if x is None else round(float(x) + 0.0, 2)


def pretty_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}"


def metric_name(m: str) -> str:
    return m.replace("_", " ").capitalize()


def place(scope: dict) -> str:
    return scope.get("region") or scope.get("country") or scope["scope_id"]


# ----------------------------------------------------------------------------- decision metrics

def metric_row(ev: Evaluated, case: dict, funded: dict) -> dict:
    c = ev.cand
    sec = c.secondary
    row = {
        "ad_variant_id": c.ad_id,
        "scope": {"scope_id": c.scope_id},
        "delivery_ids": c.delivery_ids,
        "spend_usd": r2(c.spend_usd),
        "qualifying_outcomes": c.outcomes.value if c.outcomes.status == CONFIRMED else None,
        "primary": {
            "name": ev.primary_name,
            "value": r2(ev.primary_value) if ev.primary_status == CONFIRMED else None,
            "unit": ev.primary_unit,
            "status": ev.primary_status if ev.primary_value is not None or ev.primary_status != CONFIRMED else "unavailable",
        },
        "secondary": {
            "name": case["secondary_metric"],
            "value": r2(sec.value) if sec.status == CONFIRMED else None,
            "unit": "percent",
            "status": sec.status,
            "operator": case["secondary_operator"],
            "limit": float(case["secondary_limit_pct"]),
            "meets_limit": ev.secondary_meets if sec.status == CONFIRMED else None,
        },
        "funded_usd": funded.get(ev.key, 0),
    }
    if sec.numerator is not None or sec.denominator is not None:
        row["secondary"]["numerator"] = sec.numerator
        row["secondary"]["denominator"] = sec.denominator
    if sec.status == PENDING and sec.settles_on:
        row["secondary"]["expected_on"] = sec.settles_on
    if ev.primary_name == "net_value" and ev.unit_value is not None:
        row["primary"]["unit_value_usd"] = ev.unit_value
    if ev.block:
        row["projection"] = {k: v for k, v in ev.block.items()}
    if ev.ad_cap_usd is not None and c.limit:
        row["ad_limit"] = {"limit_id": c.limit["limit_id"], "max_spend_usd": c.limit["max_spend_usd"]}
    if ev.gate:
        row["creative_check"] = {"meets_requirement": ev.gate.get("satisfies"), "reference": ev.gate.get("reference")}
    if ev.blockers:
        row["not_funded_because"] = ev.blockers
    return row


def decision_metrics(plan: Plan) -> list[dict]:
    funded = {(a["ad_variant_id"], a["scope_id"]): a["allocation_usd"] for a in plan.allocations}
    rows = [metric_row(e, plan.case, funded) for e in plan.evaluated]
    rows.sort(key=lambda r: (-(r["funded_usd"] or 0), r["scope"]["scope_id"], r["ad_variant_id"]))
    return rows


# ----------------------------------------------------------------------------- A/B comparisons

def _delivery_result(ds: DataStore, case: dict, delivery_id: str) -> dict:
    d = ds.deliveries[delivery_id]
    s = ds.scopes[d["scope_id"]]
    o = outcome_reading(ds, delivery_id, case["success_event"], case["as_of"])
    sec = secondary_reading(ds, delivery_id, case["secondary_metric"], case["as_of"])
    return {
        "delivery_id": delivery_id, "ad_id": d["ad_id"], "scope_id": d["scope_id"], "region": place(s),
        "audience": s["audience"], "eligible_scope": s["eligible"] == 1 and s["case_id"] == case["case_id"],
        "delivery_date": d["delivery_date"], "spend_usd": d["spend_usd"], "impressions": d["impressions"],
        "clicks": d["clicks"], "outcomes": o.value if o.status == CONFIRMED else None, "outcome_status": o.status,
        "outcome_report_id": o.report_id, "secondary_value": r2(sec.value), "secondary_status": sec.status,
        "secondary_numerator": sec.numerator, "secondary_denominator": sec.denominator,
        "secondary_report_id": sec.report_id, "secondary_expected_on": sec.settles_on,
    }


def _pool(rows: list[dict], case: dict) -> dict:
    spend = sum(r["spend_usd"] for r in rows)
    out_known = all(r["outcome_status"] == CONFIRMED for r in rows)
    outcomes = sum(r["outcomes"] or 0 for r in rows) if out_known else None
    sec_known = all(r["secondary_status"] == CONFIRMED for r in rows)
    num = sum(r["secondary_numerator"] or 0 for r in rows) if sec_known else None
    den = sum(r["secondary_denominator"] or 0 for r in rows) if sec_known else None
    rate = 100.0 * num / den if (sec_known and den) else None
    return {
        "spend_usd": r2(spend), "qualifying_outcomes": outcomes,
        "cost_per_outcome": r2(spend / outcomes) if outcomes else None,
        "secondary_value": r2(rate), "secondary_numerator": num, "secondary_denominator": den,
        "secondary_status": CONFIRMED if sec_known else (PENDING if any(r["secondary_status"] == PENDING for r in rows) else "unavailable"),
        "meets_limit": meets(rate, case["secondary_operator"], float(case["secondary_limit_pct"])) if rate is not None else None,
    }


def ab_analysis(ds: DataStore, plan: Plan) -> list[dict]:
    case = plan.case
    delivery_ids = {d for e in plan.evaluated + plan.ineligible for d in e.cand.delivery_ids}
    for s in ds.case_scopes(case["case_id"]):
        delivery_ids |= {d["delivery_id"] for d in ds.deliveries_by_scope.get(s["scope_id"], [])}
    comps = sorted({row["comparison_id"] for d in delivery_ids for row in ds.ab_by_delivery.get(d, [])})
    out = []
    for cid in comps:
        rows = ds.ab_by_comparison[cid]
        reported = max(r["reported_on"] for r in rows)
        arms: dict[str, list[dict]] = {}
        for r in sorted(rows, key=lambda r: (r["arm_id"], r["delivery_id"])):
            arms.setdefault(r["arm_id"], []).append(r)
        arm_results = []
        for arm_id, arm_rows in arms.items():
            dels = [_delivery_result(ds, case, r["delivery_id"]) for r in arm_rows]
            res = {"arm_id": arm_id, "ad_ids": sorted({d["ad_id"] for d in dels}), "deliveries": dels,
                   "pooled": _pool(dels, case),
                   "changed_element": arm_rows[0]["changed_element"], "assignment_method": arm_rows[0]["assignment_method"],
                   "held_fixed": arm_rows[0]["held_fixed"]}
            elig = [d for d in dels if d["eligible_scope"]]
            if 0 < len(elig) < len(dels):
                res["eligible_only"] = _pool(elig, case)
                res["out_of_scope_delivery_ids"] = [d["delivery_id"] for d in dels if not d["eligible_scope"]]
            arm_results.append(res)
        out.append({"comparison_id": cid, "reported_on": reported, "visible_at_cutoff": reported <= case["as_of"],
                    "arms": arm_results})
    return out


QUOTED_SPAN = re.compile(r"“[^”]*”|\"[^\"]*\"")
# Sentences that describe an arm or tell the reader where to look, rather than state a change.
CONTEXT_SENTENCE = re.compile(
    r"^This is the .+ (?:control|treatment)\b|^The caption opens with|^The button reads|^The ad has no CTA label|"
    r"^Arm [A-Z] contains the change|verify the treatment|^The incumbent retains", re.I)
GENERIC_CHANGE = "planned comparison changed the presentation"
CONTROL_STATEMENT = re.compile(
    r"^(?:Both arms shared|Same|Across the arms, the test kept|For .+?, the matched conditions were|"
    r"\w+ controls and observed settings:)\s+(?P<items>.+?)\.?$|^(?P<held>.+?) held fixed\.?$")
RAN_ON = re.compile(r"\b(?:control|treatment) ran on (?P<placement>.+?) in (?P<market>.+?) on (?P<date>\d{4}-\d{2}-\d{2})\.?$")
ELEMENT_TERMS = re.compile(r"\b(?:CTA|PDF|edition|destination|languages?|captions?|attachment|image|video|opening line)\b", re.I)


def _sentences(text: str | None) -> list[str]:
    """Split on sentence ends outside quoted copy, so a quoted caption stays in its sentence.

    A quote whose copy ends a sentence (“… store.”) also ends the sentence around it.
    """
    spans: list[str] = []

    def hide(match: re.Match) -> str:
        spans.append(match[0])
        end = "\x01" if re.search(r"[.!?…]\W?$", match[0][:-1]) else "\x00"
        return f"\x00{len(spans) - 1}{end}"

    masked = QUOTED_SPAN.sub(hide, (text or "").strip())
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+|(?<=\x01)\s+(?=[A-Z])", masked):
        sentence = re.sub(r"\x00(\d+)[\x00\x01]", lambda m: spans[int(m[1])], sentence).strip()
        if sentence:
            out.append(sentence)
    return out


def _phrase(text: str) -> str:
    text = re.sub(r"^(?:The|and|same)\s+", "", text.strip().removesuffix("."), flags=re.I).strip()
    return text if re.match(r"^[A-Z]{2,}\b", text) else text[:1].lower() + text[1:]


def _mentions(text: str, phrase: str) -> bool:
    """Whole-phrase match, ignoring case and a plural ending (caption matches captions and the reverse)."""
    stem = re.escape(re.sub(r"s$", "", phrase, flags=re.I) if len(phrase) > 3 else phrase)
    return bool(re.search(rf"(?<!\w){stem}s?(?!\w)", text, re.I))


def _control_items(held_fixed: str | None) -> list[str]:
    items = []
    for sentence in _sentences(held_fixed):
        m = CONTROL_STATEMENT.match(sentence)
        if m:
            items += [_phrase(p) for p in re.split(r",\s*|\s+and\s+", m["items"] or m["held"]) if _phrase(p)]
    return list(dict.fromkeys(items))


def _shared_run_settings(records: list[dict]) -> list[str]:
    """Placement, market and date stated in each arm's run note, kept when every arm shares them."""
    runs = []
    for record in records:
        m = next((RAN_ON.search(s) for s in _sentences(record["held_fixed"]) if RAN_ON.search(s)), None)
        if not m:
            return []
        runs.append(m.groupdict())
    labels = {"placement": "placement", "market": "market", "date": "delivery date"}
    return [f"{labels[k]}: {runs[0][k]}" for k in labels if all(r[k] == runs[0][k] for r in runs)]


def comparison_design(records: list[dict], model_varied: list[str] | None = None) -> dict[str, list[str]]:
    """What varied and what was held fixed, taken from the comparison records.

    ``held_fixed`` lists the controls every arm record states, minus any control a change statement
    contradicts. ``varied`` lists the recorded change statements; a statement that appears in only some arms
    is labeled with its arm. When a record only says that the presentation changed and points to the
    creatives, the model's description of the change replaces that sentence, provided it names no control.
    """
    ordered = sorted(records, key=lambda r: (r["arm_id"], r["delivery_id"]))
    arms = list(dict.fromkeys(r["arm_id"] for r in ordered))
    by_arm: dict[str, list[str]] = {a: [] for a in arms}
    context: dict[str, list[str]] = {a: [] for a in arms}
    for r in ordered:
        for s in _sentences(r["changed_element"]):
            (context if CONTEXT_SENTENCE.search(s) else by_arm)[r["arm_id"]].append(_phrase(s))
    shared_changes = [s for s in dict.fromkeys(x for a in arms for x in by_arm[a]) if all(s in by_arm[a] for a in arms)]
    arm_changes = [f"{a}: {s}" for a in arms for s in dict.fromkeys(by_arm[a]) if s not in shared_changes]
    changes = shared_changes + arm_changes
    if not changes:
        # No change statement: describe each arm by the arm notes that differ (for example its button text).
        changes = [f"{a}: {s}" for a in arms for s in dict.fromkeys(context[a])
                   if not s.startswith("this is the") and not all(s in context[b] for b in arms)]
    change_text = " ".join(changes)

    per_arm = [_control_items(" ".join(r["held_fixed"] or "" for r in ordered if r["arm_id"] == a)) for a in arms]
    held = [i for i in per_arm[0] if all(i in other for other in per_arm[1:])] if per_arm else []
    held = [i for i in held if not _mentions(change_text, i)
            and not any(_mentions(change_text, t) for t in ELEMENT_TERMS.findall(i))]
    if not held:
        held = _shared_run_settings(ordered)

    if GENERIC_CHANGE in changes:
        model = [v.strip() for v in model_varied or [] if isinstance(v, str) and v.strip()]
        model_text = " ".join(model)
        valid = bool(model) and not any(_mentions(model_text, i) for i in held)
        others = [c for c in changes if c != GENERIC_CHANGE]
        if valid:
            # Keep a recorded difference unless the model's wording already names its element.
            others = [c for c in others if not (terms := ELEMENT_TERMS.findall(c))
                      or not all(_mentions(model_text, t) for t in terms)]
            changes = model + others
        else:
            changes = ["presentation"] + others
    return {"varied": changes, "held_fixed": held}


def comparison_entry(ab: dict, records: list[dict], text: dict | None) -> dict:
    """Merge recorded design and arm results with the model's finding."""
    text = text or {}
    arm_results = []
    for a in ab["arms"]:
        p = a.get("eligible_only") or a["pooled"]
        item = {"arm_id": a["arm_id"], "ad_ids": a["ad_ids"], "delivery_ids": [d["delivery_id"] for d in a["deliveries"]],
                "spend_usd": p["spend_usd"], "qualifying_outcomes": p["qualifying_outcomes"],
                "cost_per_outcome": p["cost_per_outcome"], "secondary_value": p["secondary_value"],
                "secondary_counts": [p["secondary_numerator"], p["secondary_denominator"]],
                "secondary_status": p["secondary_status"], "meets_secondary_limit": p["meets_limit"]}
        if "eligible_only" in a:
            item["pooling"] = "eligible deliveries only"
            item["excluded_delivery_ids"] = a["out_of_scope_delivery_ids"]
            item["all_deliveries_pooled"] = {k: a["pooled"][k] for k in ("spend_usd", "qualifying_outcomes", "cost_per_outcome")}
        arm_results.append(item)
    return {
        "status": "analyzed",
        "comparison_id": ab["comparison_id"],
        "arms": [a["arm_id"] for a in ab["arms"]],
        **comparison_design(records, text.get("varied")),
        "arm_results": arm_results,
        "finding": text.get("finding") or "",
    }


# ----------------------------------------------------------------------------- segments and references

def segment_table(ds: DataStore, case: dict, delivery_id: str) -> list[dict]:
    rows = []
    for s in ds.segments_by_delivery.get(delivery_id, []):
        if s["reported_on"] > case["as_of"]:
            continue
        start = s["playbacks_at_start"]
        rows.append({
            "segment_report_id": s["segment_report_id"], "window": f"{fmt_ts(s['segment_start_ms'])}–{fmt_ts(s['segment_end_ms'])}",
            "start_ms": s["segment_start_ms"], "end_ms": s["segment_end_ms"],
            "playbacks_at_start": start, "playbacks_at_end": s["playbacks_at_end"],
            "retention_pct": r2(100.0 * s["playbacks_at_end"] / start) if start else None,
            "cta_clicks": s["cta_clicks"],
            "cta_clicks_per_100_playbacks": r2(100.0 * s["cta_clicks"] / start) if (start and s["cta_clicks"] is not None) else None,
        })
    return rows


def reference_delivery_info(ds: DataStore, case: dict, delivery_id: str) -> dict | None:
    d = ds.deliveries.get(delivery_id)
    if not d:
        return None
    s = ds.scopes[d["scope_id"]]
    ad = ds.ads[d["ad_id"]]
    events = []
    for o in sorted(ds.outcomes_by_delivery.get(delivery_id, []), key=lambda o: (o["event"], o["reported_on"])):
        events.append({"report_id": o["report_id"], "event": o["event"], "stage": o["stage"], "count": o["count"],
                       "reported_on": o["reported_on"], "visible_at_cutoff": o["reported_on"] <= case["as_of"],
                       "measurement_definition": o["measurement_definition"]})
    secs = [{"report_id": x["report_id"], "metric": x["metric"], "numerator": x["numerator"], "denominator": x["denominator"],
             "window_days": x["window_days"], "reported_on": x["reported_on"]}
            for x in ds.secondary_by_delivery.get(delivery_id, [])]
    return {
        "delivery_id": delivery_id, "ad_id": d["ad_id"], "ad_source": ad["ad_source"], "brand": ad["brand"],
        "scope_id": s["scope_id"], "scope_kind": "peer scope (no client eligibility)" if s["case_id"] is None else
        ("eligible client scope" if s["eligible"] == 1 else "ineligible client scope"),
        "country": s["country"], "region": s["region"], "audience": s["audience"], "channel": s["channel"],
        "device": s["device"], "os": s["os"], "language": s["language"], "age_band": s["age_band"],
        "delivery_date": d["delivery_date"], "spend_usd": d["spend_usd"], "impressions": d["impressions"],
        "clicks": d["clicks"], "ctr_pct": r2(100.0 * d["clicks"] / d["impressions"]) if d["impressions"] else None,
        "measures_client_success_event": any(e["event"] == case["success_event"] for e in events),
        "events": events, "secondary_reports": secs, "segments": segment_table(ds, case, delivery_id),
    }


class Refs:
    def __init__(self) -> None:
        self.items: list[dict] = []
        self.seen: set[str] = set()

    def add(self, source_id: str | None, detail: str) -> None:
        if not source_id or source_id in self.seen:
            return
        self.seen.add(source_id)
        self.items.append({"source_id": source_id, "detail": detail})


OBJECTIVE_PHRASE = {
    "cost_per_outcome": "Lower cost per {e}",
    "max_confirmed_outcomes": "Maximize confirmed {e}",
    "net_value": "Maximize net contribution from {e}",
}


def base_refs(ds: DataStore, plan: Plan, abs_: list[dict], gates: dict) -> Refs:
    case = plan.case
    refs = Refs()
    ev_phrase = case["success_event"].replace("_", " ")
    refs.add(case["case_id"], OBJECTIVE_PHRASE.get(case["objective"], "Optimize {e}").format(e=ev_phrase)
             + f". The budget is ${float(case['budget_usd']):g}, the secondary limit is {case['secondary_metric'].replace('_', ' ')} "
             f"{case['secondary_operator']} {float(case['secondary_limit_pct']):g}%, and the evidence cutoff is {pretty_date(case['as_of'])}.")
    brief = ds.brief(case["campaign_id"])
    if brief:
        refs.add(case["campaign_id"], f"Campaign brief ({brief['path']}) defines the goal, audience and qualifying outcome.")
    funded = {(a["ad_variant_id"], a["scope_id"]) for a in plan.allocations}
    scopes_done = set()
    for e in sorted(plan.evaluated, key=lambda e: (e.key not in funded, e.cand.scope_id, e.cand.ad_id)):
        s = e.scope
        if s["scope_id"] not in scopes_done:
            scopes_done.add(s["scope_id"])
            cap = "no scope cap" if s["max_spend_usd"] is None else f"spend cap ${s['max_spend_usd']:g}"
            refs.add(s["scope_id"], f"Eligible placement in {place(s)} ({s['audience']}, {s['channel']}, {s['os'] or s['device']}); {cap}.")
        c = e.cand
        o = c.outcomes
        if o.report_id:
            if o.status == CONFIRMED:
                refs.add(o.report_id.split(",")[0], f"{place(s)} {c.ad_id}: {o.value} qualifying outcomes on ${c.spend_usd:g} spend"
                         + (f" (${c.spend_usd / o.value:.2f} each)." if o.value else "."))
            else:
                refs.add(o.report_id.split(",")[0], f"{place(s)} {c.ad_id}: qualifying outcomes pending until {o.settles_on}.")
        sec = c.secondary
        if sec.report_id:
            if sec.status == CONFIRMED:
                refs.add(sec.report_id.split(",")[0], f"{metric_name(case['secondary_metric'])} for {c.ad_id} in {place(s)} was "
                         f"{sec.numerator} of {sec.denominator} ({sec.value:.2f}%).")
            elif sec.status == PENDING:
                refs.add(sec.report_id.split(",")[0], f"{metric_name(case['secondary_metric'])} for {c.ad_id} in {place(s)} is pending; "
                         f"expected {pretty_date(sec.settles_on)}, after the cutoff.")
        if c.limit:
            refs.add(c.limit["limit_id"], f"Limit in force for {c.ad_id} in {place(s)}: ${c.limit['max_spend_usd']:g}. {c.limit['reason'][:160]}")
        if e.key in funded:
            for did in c.delivery_ids:
                d = ds.deliveries[did]
                refs.add(did, f"{c.ad_id} ran in {place(s)} on {pretty_date(d['delivery_date'])}: ${d['spend_usd']:g} spent, "
                         f"{d['impressions']:,} impressions, {d['clicks']:,} clicks.")
    for ab in abs_:
        if ab["visible_at_cutoff"]:
            refs.add(ab["comparison_id"], f"Completed comparison reported {pretty_date(ab['reported_on'])} with arms "
                     + ", ".join(f"{a['arm_id']} ({'/'.join(a['ad_ids'])})" for a in ab["arms"]) + ".")
            for a in ab["arms"]:
                for d in a["deliveries"]:
                    if d["outcome_report_id"]:
                        refs.add(d["outcome_report_id"], f"{a['arm_id']} delivery {d['delivery_id']} ({d['region']}"
                                 f"{'' if d['eligible_scope'] else ', outside the eligible scope'}): {d['outcomes']} qualifying outcomes on ${d['spend_usd']:g}.")
                    if d["secondary_report_id"]:
                        refs.add(d["secondary_report_id"], f"{a['arm_id']} delivery {d['delivery_id']}: {metric_name(case['secondary_metric'])} "
                                 + (f"{d['secondary_numerator']} of {d['secondary_denominator']}." if d["secondary_status"] == CONFIRMED
                                    else f"pending until {d['secondary_expected_on']}."))
    for g in gates.values():
        for check in g.get("checks") or [g]:
            if check.get("source_id"):
                refs.add(check["source_id"], f"Signed requirement: {check.get('requirement', '')[:160]}")
    if plan.test:
        for sid in plan.test.get("source_ids", []):
            lim = next((l for l in ds.limits if l["limit_id"] == sid), None)
            if lim:
                refs.add(sid, f"Signed test terms: {lim['reason'][:180]}")
    return refs


def known_source_ids(ds: DataStore) -> set[str]:
    ids = set(ds.scopes) | set(ds.ads) | set(ds.deliveries)
    ids |= {o["report_id"] for o in ds.outcomes} | {s["report_id"] for s in ds.secondary}
    ids |= {l["limit_id"] for l in ds.limits} | {r["comparison_id"] for r in ds.ab_rows} | {r["arm_id"] for r in ds.ab_rows}
    ids |= {s["segment_report_id"] for s in ds.segments}
    return ids
