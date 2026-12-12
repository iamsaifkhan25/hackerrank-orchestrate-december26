"""Narrative layer: turns the fixed plan and evidence into client-facing text.

The model sees a compact evidence pack and returns creative recommendations,
the wording of analyzed and proposed comparisons, extra citations and the
rationale. It cannot change allocations, metrics or test prices: those are
merged in afterwards from the deterministic plan.
"""

from __future__ import annotations

import json
import re

from .llm import TEXT_MODEL, OpenAIClient, text_part

PEER_CTR_CLAUSE = re.compile(
    r"\bfrom (?P<clicks>[\d,]+) clicks, which (?:is|was|equals) (?:an? )?(?P<ctr>\d+(?:\.\d+)?)% CTR\b", re.I)


def clarify_peer_ctr(rationale: str, reference: dict | None) -> str:
    """Give peer click-through rate its impression denominator, separate from outcomes."""
    if not reference or reference["ad_source"] != "peer" or not reference["impressions"]:
        return rationale

    def replace(match: re.Match) -> str:
        clicks = reference["clicks"]
        ctr = reference["ctr_pct"]
        if int(match["clicks"].replace(",", "")) != clicks or float(match["ctr"]) != ctr:
            return match[0]
        return (f"from {clicks:,} clicks. The click-through rate was {ctr:g}% "
                f"({clicks:,} clicks from {reference['impressions']:,} impressions)")

    return PEER_CTR_CLAUSE.sub(replace, rationale)


NULLABLE_STR = {"type": ["string", "null"]}
STR_LIST = {"type": "array", "items": {"type": "string"}}

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["creative_recommendations", "analyzed_comparisons", "proposed_tests", "rationale", "extra_evidence"],
    "properties": {
        "creative_recommendations": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["ad_variant_id", "action", "element", "proposed_change", "reference", "reason", "source_id"],
            "properties": {
                "ad_variant_id": NULLABLE_STR,
                "action": {"type": "string", "enum": ["keep", "edit", "make"]},
                "element": {"type": "string"},
                "proposed_change": {"type": "string"},
                "reference": NULLABLE_STR,
                "reason": {"type": "string"},
                "source_id": NULLABLE_STR,
            }}},
        "analyzed_comparisons": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["comparison_id", "varied", "held_fixed", "finding"],
            "properties": {"comparison_id": {"type": "string"}, "varied": STR_LIST, "held_fixed": STR_LIST,
                           "finding": {"type": "string"}}}},
        "proposed_tests": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["base_ad_id", "arms", "varied", "held_fixed", "decision_rule"],
            "properties": {"base_ad_id": NULLABLE_STR, "arms": STR_LIST, "varied": STR_LIST, "held_fixed": STR_LIST,
                           "decision_rule": {"type": "string"}}}},
        "rationale": {"type": "string"},
        "extra_evidence": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["source_id", "detail"],
            "properties": {"source_id": {"type": "string"}, "detail": {"type": "string"}}}},
    },
}

SYSTEM = """You are the planning analyst at a marketing agency. You receive one client request and an evidence pack that \
was already computed from the campaign records visible at the cutoff (as_of). The budget allocation in the pack is final: \
it was produced by a deterministic planner that enforces eligibility, scope caps, ad limits, shared caps, the secondary \
metric limit and the cutoff. Your job is to explain and extend it, never to change it.

Rules:
- Use only facts in the evidence pack. Every number you write must appear in the pack or follow by simple arithmetic from it.
- Never mention reports dated after the cutoff as evidence for today's decision; you may say a result is pending and when it is expected.
- Name ads by their IDs (ad_12) and places by region.
- rationale: 2 to 4 short sentences for the client. Say what is funded and why, how the plan respects the budget and the \
secondary limit, and what would change the plan (for example a pending report settling, a cap reopening, or a test result). \
Answer the specific question asked.
- analyzed_comparisons: one entry for every comparison in ab_comparisons that is visible at the cutoff. "varied" lists what \
actually differed between arms; "held_fixed" what stayed the same. Give a specific element credit only when the comparison \
isolates it (single change, same audience, placement, offer, randomized). If arms also differ in audience eligibility, flight, \
or several elements, say the result compares full ads only. In "finding" report each arm's primary and secondary result \
with the counts given, which arms met the secondary limit, anything pending, and whether the result changes the recommendation.
- proposed_tests: only when test_policy.propose_test is true (otherwise return []). At most one test unless the request asks for \
more. Arms are short names. Change exactly one element; hold the approved audience, placement, offer, CTA and spend per arm \
fixed. decision_rule must name the primary metric and the secondary limit with its number, e.g. "Switch if ... and ... stays at \
or below 10% after both arms settle." Do not write prices: cost and timing fields are added automatically from test_feasibility, \
but you may mention in the rationale whether the test fits the budget or deadline as stated there.
- creative_recommendations: when creative_policy.expected is true, give 1 to 2 recommendations (keep, edit or make) for the \
funded or tested creative; otherwise return [] unless a creative detail clearly changed the decision. Cite the exact timestamp \
(mm:ss–mm:ss from the segment table or creative timeline), the image detail, or the quoted copy line in "reference", and put the \
supporting source_id (segment_report_id, ad_id, comparison_id or limit_id) in source_id. For a new creative ("make"), use a null \
ad_variant_id and describe scene, headline/copy and CTA in proposed_change. Peer creatives can inspire ideas but peer \
performance is only a benchmark when goal, audience and measurement window match the client's.
- extra_evidence: cite additional source IDs from the pack you relied on that are not already obvious (ad IDs for copy you \
quote, segment_report_ids, peer delivery or report IDs, limit_ids). Use only IDs present in the pack.
- Write plain, specific English. No markdown."""


def build_messages(pack: dict) -> list[dict]:
    return [text_part("Evidence pack (JSON):\n" + json.dumps(pack, ensure_ascii=False, separators=(",", ":")))]


def write(client: OpenAIClient, pack: dict, case_id: str, feedback: str | None = None) -> dict:
    parts = build_messages(pack)
    if feedback:
        parts.append(text_part(feedback))
    return client.structured(purpose="narrative_redraft" if feedback else "narrative", case_id=case_id, system=SYSTEM,
                             user_parts=parts, schema=SCHEMA, schema_name="campaign_plan_text", model=TEXT_MODEL,
                             reasoning_effort="medium", max_output_tokens=14000)


# ----------------------------------------------------------------------------- budget-figure check
#
# The brief states campaign-level amounts (total budget, testing allowance). Each request has its own,
# smaller budget, and the plan is measured against that. The model sometimes quotes the brief's amount
# as the budget ("uses 150 USD of the 570 USD budget"). This check finds such figures so the draft can
# be redrafted, and repaired from the template if the redraft still has them.

_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_MONEY = re.compile(rf"(?:\$\s?|USD\s?)(?P<a>{_NUM})(?![\d%])|(?<![\w.])(?P<b>{_NUM})\s?USD\b", re.I)
_BUDGET_PHRASE = re.compile(
    rf"(?P<c1>\$\s?|USD\s?)?(?<![\w.])(?P<a>{_NUM})(?![\d%])(?!\s*percent)\s*(?P<c2>USD\s+)?(?:[\w'’-]+\s+){{0,2}}"
    rf"(?:budget|allowance)\b"
    rf"|\b(?:budget|allowance)\s+(?:of\s+|is\s+|was\s+|:\s*)?(?P<c3>\$\s?|USD\s?)(?P<b>{_NUM})(?![\d%])", re.I)
_SKIP = re.compile(r"\b[a-z][a-z-]*_\d+\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}(?:\.\d)?\b")


def _amount(m: re.Match) -> float:
    return round(float((m.group("a") or m.group("b")).replace(",", "")), 2)


def brief_budget_figures(brief_text: str | None) -> dict[float, str]:
    """Amounts in the brief's Budget section, keyed by value: {570.0: 'Total budget', 280.0: 'Testing allowance'}."""
    out: dict[float, str] = {}
    if not brief_text:
        return out
    section = re.search(r"^## Budget\s*$(.*?)(?=^## |\Z)", brief_text, re.M | re.S)
    for line in (section.group(1) if section else "").splitlines():
        label = re.search(r"\*\*([^*]+)\*\*", line)
        for m in _MONEY.finditer(line):
            out.setdefault(_amount(m), label.group(1).strip() if label else "budget figure")
    return out


def plan_budget_figures(pack: dict) -> set[float]:
    """Money amounts a budget sentence may legitimately use: the request budget, the plan, caps, limits, test terms."""
    vals: set[float] = set()

    def add(x) -> None:
        if isinstance(x, (int, float)) and not isinstance(x, bool):
            vals.add(round(float(x), 2))
        elif isinstance(x, str) and re.fullmatch(_NUM, x.strip() or "x"):
            vals.add(round(float(x.replace(",", "")), 2))

    req = pack["request"]
    for k in ("budget_usd", "outcome_value_usd", "incentive_cost_usd"):
        add(req.get(k))
    for m in re.finditer(_NUM, _SKIP.sub(" ", req.get("question", ""))):
        add(m.group(0))
    plan = pack["plan"]
    add(plan.get("allocated_usd"))
    add(plan.get("unallocated_usd"))
    for a in plan.get("allocations", []):
        add(a.get("allocation_usd"))
    for sc in plan.get("shared_caps") or []:
        add(sc.get("amount"))
    for s in pack.get("scopes", []):
        add(s.get("max_spend_usd"))
    for n in pack.get("ad_limit_notes", []):
        add(n.get("max_spend_usd"))
    for k, v in (pack.get("test_feasibility") or {}).items():
        if k.endswith("_usd"):
            add(v)
    for opt in (pack.get("test_feasibility") or {}).get("options") or []:
        if isinstance(opt, dict):
            for k, v in opt.items():
                if k.endswith("_usd"):
                    add(v)
    return vals


def _texts(text: dict) -> list[tuple[str, str]]:
    out = [("rationale", text.get("rationale") or "")]
    out += [(f"finding:{c.get('comparison_id')}", c.get("finding") or "") for c in text.get("analyzed_comparisons", [])]
    out += [(f"decision_rule:{i}", p.get("decision_rule") or "") for i, p in enumerate(text.get("proposed_tests", []))]
    return out


def budget_issues(text: dict, pack: dict, brief_text: str | None) -> list[dict]:
    """Budget figures in the draft that are not this request's budget, its plan, caps, limits or test terms."""
    allowed = plan_budget_figures(pack)
    brief = brief_budget_figures(brief_text)
    issues = []
    for field, t in _texts(text):
        clean = _SKIP.sub(" ", t)
        seen = set()
        for rx, kind in ((_MONEY, "brief"), (_BUDGET_PHRASE, "phrase")):
            for m in rx.finditer(clean):
                x = _amount(m)
                if x in allowed or (field, x) in seen:
                    continue
                if kind == "brief" and x not in brief:
                    continue
                gd = m.groupdict()
                if kind == "phrase" and x <= 10 and x == int(x) and not (gd.get("c1") or gd.get("c2") or gd.get("c3")):
                    continue  # small counts ("two arms within budget"), not amounts
                seen.add((field, x))
                issues.append({"field": field, "figure": x, "quote": m.group(0).strip(),
                               "brief_label": brief.get(x)})
    return issues


def _usd(x: float) -> str:
    return f"USD {int(x) if x == int(x) else x}"


def redraft_feedback(issues: list[dict], pack: dict, draft: dict, brief_text: str | None) -> str:
    req, plan = pack["request"], pack["plan"]
    lines = ["A check of your draft found budget figures that do not belong to this request:"]
    for i in issues:
        why = (f"{_usd(i['figure'])} is the campaign brief's {i['brief_label']}, not this request's budget"
               if i["brief_label"] else f"{_usd(i['figure'])} is not this request's budget or a figure from its plan")
        lines.append(f"- {i['field'].split(':')[0]}: \"{i['quote']}\": {why}.")
    brief = brief_budget_figures(brief_text)
    lines.append(
        f"This request's budget is {_usd(float(req['budget_usd']))} (request.budget_usd). The plan allocates "
        f"{_usd(float(plan['allocated_usd']))} and leaves {_usd(float(plan['unallocated_usd']))} unallocated. "
        + (("The brief's " + " and ".join(f"{lab} ({_usd(v)})" for v, lab in brief.items())
            + " are campaign-level figures: do not quote them or compare the plan with them. ") if brief else "")
        + "Return the full JSON again with only those sentences corrected, and keep everything else as it was.")
    lines.append("Your previous draft (JSON):\n" + json.dumps(draft, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)
