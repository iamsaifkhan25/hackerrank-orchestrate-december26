"""Evaluator for the campaign budget agent.

Reads the agent's output CSV, the requests, the dataset and the per-case
traces, then checks every case from evidence retrieval to the final decision.
Writes ``evaluation/evaluation.md`` with one verdict per scored case.

The checks recompute metrics, comparison results, test feasibility and unused
rollout room from the raw records instead of trusting the agent's numbers. They
import only the dataset loader, the record readers (cutoff, latest snapshot,
in-force limit, played video window) and the request and signed-note parsers.
They do not import the planner or the output assembly, so a planning error
is not repeated by the check.

Usage (from the repository root):
    python code/evaluation/main.py
    python code/evaluation/main.py --output output.csv --samples code/evaluation/sample_run.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from subprocess import SubprocessError

HERE = Path(__file__).resolve().parent
CODE = HERE.parent
sys.path.insert(0, str(CODE))

from agent.creative import duration_ms, media_paths, played_window  # noqa: E402
from agent.data import DataStore, read_requests  # noqa: E402
from agent.metrics import CONFIRMED, ad_limit, meets, outcome_reading, secondary_reading  # noqa: E402
from agent.rules import Rules, family_of, parse_limit_note, parse_question, requested_result_deadline  # noqa: E402

INF = float("inf")
TEST_FIELDS = ("estimated_cost_usd", "per_arm_usd", "setup_fee_usd", "available_for_test_usd", "fits_budget", "shortfall_usd",
               "per_arm_affordable_usd", "slot_region", "start_date", "delivery_days", "review_days", "enough_recipients",
               "result_date", "result_deadline", "chosen_option", "estimate_option", "fits_deadline", "quote_options")
# A/B design vocabulary. Quoted copy is removed before matching, so a caption's words never count.
QUOTED_COPY = re.compile(r"“[^”]*”|\"[^\"]*\"")
CHANGE_WORDS = re.compile(r"\bchange[ds]?\b|\bdiffer|\bfrom\b.+\bto\b|\badds?\b|\badded\b", re.I)
DESIGN_ELEMENTS = re.compile(r"\b(?:CTA|PDF|edition|destination|languages?|captions?|attachment|image|video|opening line)\b", re.I)
CONTROLLED = re.compile(r"\b(?:offer|audience|placement|destination|CTA|copy|caption|language|spend|price|market|channel|"
                        r"media|platform)\b", re.I)
SETTING_LABELS = ("placement", "market", "delivery date")
STOP_WORDS = {"and", "the", "same", "both", "arms", "per", "for", "with", "all", "each"}

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = [c for c in COLUMNS if c.endswith("_json")]
TOL = 0.011
CREATIVE_ASK = re.compile(r"creative|edit|keep visible|should stay|remain|carry over|refresh|idea|opening|timestamp|"
                          r"image detail|line of copy|caption|what should|cut\b|thumbnail|cover", re.I)
NUM = re.compile(r"(?<![\w.])\$?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(%?)")
DATE_LIKE = re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2}\b|\b\d{4}-\d{2}-\d{2}\b")
ID_LIKE = re.compile(r"\b[a-z][a-z-]*_\d+\b")
TIME_LIKE = re.compile(r"\b\d{1,2}:\d{2}(?:\.\d)?\b")
MEDIA_TIMESTAMP = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,3}):(\d{2}(?:\.\d+)?)(?![\d:])")
QUOTE = re.compile(r"[\"“”]([^\"“”]{12,})[\"“”]")
AMT = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
MONEY_TXT = re.compile(rf"(?:\$\s?|USD\s?)({AMT})(?![\d%])|(?<![\w.])({AMT})\s?USD\b", re.I)
BUDGET_WORD = re.compile(rf"(\$\s?|USD\s?)?(?<![\w.])({AMT})(?![\d%])(?!\s*percent)\s*(USD\s+)?(?:[\w'’-]+\s+){{0,2}}"
                         rf"(?:budget|allowance)\b|\b(?:budget|allowance)\s+(?:of\s+|is\s+|was\s+|:\s*)?(\$\s?|USD\s?)({AMT})(?![\d%])",
                         re.I)


class CaseResult:
    def __init__(self, case_id: str) -> None:
        self.case_id = case_id
        self.fails: list[str] = []
        self.warns: list[str] = []
        self.passed: Counter = Counter()
        self.info: dict = {}

    def check(self, ok: bool, area: str, msg: str, hard: bool = True) -> bool:
        if ok:
            self.passed[area] += 1
        else:
            (self.fails if hard else self.warns).append(f"{area}: {msg}")
        return ok

    @property
    def verdict(self) -> str:
        return "FAIL" if self.fails else ("PASS (warnings)" if self.warns else "PASS")


def money_eq(a, b) -> bool:
    return a is not None and b is not None and abs(float(a) - float(b)) <= TOL


# ----------------------------------------------------------------------------- id ownership

class Index:
    def __init__(self, ds: DataStore) -> None:
        self.ds = ds
        self.outcome = {o["report_id"]: o for o in ds.outcomes}
        self.secondary = {s["report_id"]: s for s in ds.secondary}
        self.limit = {lim["limit_id"]: lim for lim in ds.limits}
        self.segment = {s["segment_report_id"]: s for s in ds.segments}
        self.comparison = defaultdict(list)
        for r in ds.ab_rows:
            self.comparison[r["comparison_id"]].append(r)
        self.arm_ids = {r["arm_id"] for r in ds.ab_rows}

    def exists(self, sid: str, case: dict) -> bool:
        ds = self.ds
        return (sid == case["case_id"] or sid == case["campaign_id"] or sid in ds.scopes or sid in ds.ads
                or sid in ds.deliveries or sid in self.outcome or sid in self.secondary or sid in self.limit
                or sid in self.segment or sid in self.comparison or sid in self.arm_ids)

    def published_on(self, sid: str) -> str | None:
        for table in (self.outcome, self.secondary, self.limit, self.segment):
            if sid in table:
                return table[sid]["reported_on"]
        if sid in self.comparison:
            return max(r["reported_on"] for r in self.comparison[sid])
        return None

    def delivery_of(self, sid: str) -> str | None:
        for table in (self.outcome, self.secondary, self.segment):
            if sid in table:
                return table[sid]["delivery_id"]
        if sid in self.ds.deliveries:
            return sid
        return None


# ----------------------------------------------------------------------------- checks

def check_format(header: list[str], rows: list[dict], requests: list[dict]) -> list[str]:
    problems = []
    if header != COLUMNS:
        problems.append(f"Header is {header}, expected {COLUMNS}.")
    ids = [r["case_id"] for r in rows]
    want = [c["case_id"] for c in requests]
    dup = [k for k, v in Counter(ids).items() if v > 1]
    if dup:
        problems.append(f"Duplicate case_id rows: {dup[:10]}.")
    missing = sorted(set(want) - set(ids))
    extra = sorted(set(ids) - set(want))
    if missing:
        problems.append(f"{len(missing)} requests have no row: {missing[:10]}.")
    if extra:
        problems.append(f"{len(extra)} rows are not in the requests file: {extra[:10]}.")
    return problems


def parse_row(row: dict, res: CaseResult) -> dict | None:
    out = {}
    for col in JSON_COLS:
        try:
            v = json.loads(row[col])
        except Exception as exc:
            res.check(False, "format", f"{col} is not valid JSON ({exc}).")
            return None
        if not (isinstance(v, list) and all(isinstance(x, dict) for x in v)):
            res.check(False, "format", f"{col} is not an array of objects.")
            return None
        out[col] = v
    try:
        out["unallocated"] = float(row["unallocated_budget_usd"])
    except ValueError:
        res.check(False, "format", "unallocated_budget_usd is not a number.")
        return None
    res.check(bool(row["rationale"].strip()), "format", "rationale is empty.")
    res.check(True, "format", "")
    return out


def check_decision(ds: DataStore, case: dict, parsed: dict, trace: dict | None, res: CaseResult) -> None:
    budget = float(case["budget_usd"])
    allocs = parsed["allocations_json"]
    total = 0.0
    per_scope = defaultdict(float)
    per_ad = defaultdict(float)
    by_placement = defaultdict(float)
    rules = parse_question(case)
    gate_trace = (trace or {}).get("gates") or {}
    gates = {tuple(key.split("@", 1)): verdict for key, verdict in gate_trace.items()}
    case_scopes = {s["scope_id"]: s for s in ds.case_scopes(case["case_id"])}
    for a in allocs:
        ad_id, scope_id = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id")
        amt = a.get("allocation_usd")
        if not res.check(isinstance(amt, (int, float)) and amt > 0, "decision", f"allocation {a} has no positive amount."):
            continue
        total += amt
        per_scope[scope_id] += amt
        per_ad[ad_id] += amt
        by_placement[ad_id, scope_id] += amt
        scope = case_scopes.get(scope_id)
        res.check(scope is not None, "decision", f"{scope_id} is not one of this case's scopes.")
        if scope is None:
            continue
        res.check(scope["eligible"] == 1, "decision", f"{ad_id} funded in ineligible scope {scope_id}.")
        ad = ds.ads.get(ad_id)
        res.check(ad is not None and ad["ad_source"] == "campaign" and ad["campaign_id"] == case["campaign_id"],
                  "decision", f"{ad_id} is not one of the client's campaign ads.")
        dels = [d for d in ds.deliveries_by_scope.get(scope_id, []) if d["ad_id"] == ad_id
                and d["delivery_date"] <= case["as_of"]]
        if not res.check(bool(dels), "decision", f"{ad_id} has no delivery in {scope_id} by the cutoff."):
            continue
        # Primary evidence: confirmed qualifying outcomes at the cutoff.
        outs = [outcome_reading(ds, d["delivery_id"], case["success_event"], case["as_of"]) for d in dels]
        n_out = sum(o.value or 0 for o in outs if o.status == CONFIRMED)
        res.check(all(o.status == CONFIRMED for o in outs) and n_out > 0, "decision",
                  f"{ad_id}@{scope_id} is funded without confirmed qualifying outcomes at the cutoff.")
        secs = [secondary_reading(ds, d["delivery_id"], case["secondary_metric"], case["as_of"]) for d in dels]
        if all(s.status == CONFIRMED for s in secs):
            num = sum(s.numerator for s in secs)
            den = sum(s.denominator for s in secs)
            rate = 100.0 * num / den
            res.check(bool(meets(rate, case["secondary_operator"], float(case["secondary_limit_pct"]))), "decision",
                      f"{ad_id}@{scope_id} funded at {rate:.2f}% which misses {case['secondary_operator']} "
                      f"{case['secondary_limit_pct']}%.")
        else:
            res.check(False, "decision", f"{ad_id}@{scope_id} funded while its secondary metric is not confirmed at the cutoff.")
        lim = ad_limit(ds, scope_id, ad_id, case["as_of"])
        if lim is not None and lim["max_spend_usd"] is not None:
            res.check(per_ad_scope(allocs, ad_id, scope_id) <= lim["max_spend_usd"] + TOL, "decision",
                      f"{ad_id}@{scope_id} exceeds its in-force limit {lim['limit_id']} (${lim['max_spend_usd']}).")
        note = parse_limit_note(lim["reason"], int(case["as_of"][:4])) if lim else {}
        sources = required_approvals(case, rules, lim, note)
        if sources:
            res.check(approved(gates.get((ad_id, scope_id)), sources), "decision",
                      f"{ad_id}@{scope_id} is funded without verified creative approval for every applicable requirement.")
    for scope_id, amt in per_scope.items():
        s = case_scopes.get(scope_id)
        if s and s["max_spend_usd"] is not None:
            res.check(amt <= s["max_spend_usd"] + TOL, "decision", f"{scope_id} gets ${amt:g} over its ${s['max_spend_usd']:g} cap.")
    for sc in rules.shared_caps:
        amt = sum(per_ad.get(a, 0) for a in sc.ads)
        res.check(amt <= sc.amount + TOL, "decision", f"shared cap for {'/'.join(sc.ads)} is ${sc.amount:g}; plan uses ${amt:g}.")
    res.check(total <= budget + TOL, "decision", f"allocations ${total:g} exceed the ${budget:g} budget.")
    res.check(parsed["unallocated"] >= -TOL, "decision", "unallocated budget is negative.")
    res.check(money_eq(total + parsed["unallocated"], budget), "decision",
              f"allocations ${total:g} + unallocated ${parsed['unallocated']:g} != budget ${budget:g}.")
    if rules.block_mode:
        res.check(len(allocs) <= 1, "decision", "block mode allows one indivisible block, plan funds several.")
    check_unallocated_rollout(ds, case, rules, case_scopes.values(), gates, by_placement, per_scope, per_ad,
                              budget - total, res)
    res.info["allocated"] = round(total, 2)
    res.info["budget"] = budget


def required_approvals(case: dict, rules: Rules, lim: dict | None, note: dict) -> list[str]:
    """Sources of the creative requirements that apply to a placement: its in-force signed note and the request."""
    sources = []
    if lim and note.get("requirement"):
        sources.append(lim["limit_id"])
    if rules.placement_requirement:
        sources.append(case["case_id"])
    return sources


def approved(gate: dict | None, sources: list[str]) -> bool:
    """Every applicable requirement needs an affirmative check in the trace; unknown counts as not approved."""
    checks = (gate.get("checks") or [gate]) if gate else []
    passed = {c.get("source_id") for c in checks if c.get("satisfies") is True}
    return all(s in passed for s in sources)


def placement_evidence(ds: DataStore, case: dict, scope_id: str, ad_id: str) -> dict | None:
    """Pooled settled evidence for one ad in one scope at the cutoff, or None when anything is unsettled."""
    dels = [d for d in ds.deliveries_by_scope.get(scope_id, []) if d["ad_id"] == ad_id and d["delivery_date"] <= case["as_of"]]
    outs = [outcome_reading(ds, d["delivery_id"], case["success_event"], case["as_of"]) for d in dels]
    secs = [secondary_reading(ds, d["delivery_id"], case["secondary_metric"], case["as_of"]) for d in dels]
    if not dels or not all(o.status == CONFIRMED for o in outs) or not all(s.status == CONFIRMED for s in secs):
        return None
    den = sum(s.denominator for s in secs)
    return {"outcomes": sum(o.value for o in outs), "spend": sum(d["spend_usd"] for d in dels),
            "rate": 100.0 * sum(s.numerator for s in secs) / den if den else None}


def check_unallocated_rollout(ds: DataStore, case: dict, rules: Rules, scopes, gates: dict, allocated: dict,
                              scope_used: dict, per_ad: dict, remaining: float, res: CaseResult) -> None:
    """Unallocated money is a failure when a placement that passes every check still has room for it."""
    if remaining <= TOL or (rules.block_mode and allocated):
        return
    as_of, year = case["as_of"], int(case["as_of"][:4])
    for scope in scopes:
        if scope["eligible"] != 1:
            continue
        scope_id = scope["scope_id"]
        scope_room = INF if scope["max_spend_usd"] is None else scope["max_spend_usd"] - scope_used.get(scope_id, 0.0)
        ads = sorted({d["ad_id"] for d in ds.deliveries_by_scope.get(scope_id, [])
                      if d["delivery_date"] <= as_of and ds.ads[d["ad_id"]]["ad_source"] == "campaign"})
        for ad_id in ads:
            ev = placement_evidence(ds, case, scope_id, ad_id)
            if not ev or not ev["outcomes"] or ev["spend"] <= 0 or (rules.min_outcomes and ev["outcomes"] < rules.min_outcomes):
                continue
            if not meets(ev["rate"], case["secondary_operator"], float(case["secondary_limit_pct"])):
                continue
            lim = ad_limit(ds, scope_id, ad_id, as_of)
            note = parse_limit_note(lim["reason"], year) if lim else {}
            if note.get("not_current") or not approved(gates.get((ad_id, scope_id)), required_approvals(case, rules, lim, note)):
                continue
            cap = INF
            if lim and lim["max_spend_usd"] is not None:
                cap = lim["max_spend_usd"]
            if lim and lim["remaining_capacity"] is not None:
                cap = min(cap, lim["remaining_capacity"] * ev["spend"] / ev["outcomes"])
            shared = min([sc.amount - sum(per_ad.get(a, 0.0) for a in sc.ads) for sc in rules.shared_caps if ad_id in sc.ads],
                         default=INF)
            room = min(remaining, scope_room, cap - allocated.get((ad_id, scope_id), 0.0), shared)
            if rules.block_mode:
                price = lim["max_spend_usd"] if lim else None
                if not price or price > min(remaining, scope_room) + TOL or not positive_block(case, rules, note, ad_id, ev, price):
                    continue
                room = price
            if room > TOL:
                res.check(False, "decision", f"plan omits supported rollout: ${room:.2f} could still go to {ad_id}@{scope_id}.")
                return
    res.check(True, "decision", "")


def positive_block(case: dict, rules: Rules, note: dict, ad_id: str, ev: dict, price: float) -> bool:
    """A block needs positive projected net value when the request requires it."""
    if not (rules.require_positive_net and case["objective"] == "net_value"):
        return True
    unit = rules.unit_values.get(ad_id) or note.get("contribution_per_unit") or (
        float(case["outcome_value_usd"]) if case.get("outcome_value_usd") else None)
    if unit is None:
        return True
    incentive = float(case["incentive_cost_usd"]) if case.get("incentive_cost_usd") else 0.0
    projected = int(price * ev["outcomes"] / ev["spend"] + 1e-9)
    return projected * (unit - incentive) - price > 0


def per_ad_scope(allocs, ad_id, scope_id) -> float:
    return sum(a["allocation_usd"] for a in allocs if a["ad_variant_id"] == ad_id and a["scope"]["scope_id"] == scope_id)


def check_metrics(ds: DataStore, case: dict, parsed: dict, res: CaseResult) -> None:
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in parsed["allocations_json"]}
    rows = parsed["decision_metrics_json"]
    keys = {(r.get("ad_variant_id"), (r.get("scope") or {}).get("scope_id")) for r in rows}
    for f in funded:
        res.check(f in keys, "reasoning", f"no decision metric row for funded {f[0]}@{f[1]}.")
    for r in rows:
        ad_id, scope_id = r.get("ad_variant_id"), (r.get("scope") or {}).get("scope_id")
        dels = r.get("delivery_ids") or [d["delivery_id"] for d in ds.deliveries_by_scope.get(scope_id, [])
                                         if d["ad_id"] == ad_id and d["delivery_date"] <= case["as_of"]]
        bad = [d for d in dels if d not in ds.deliveries or ds.deliveries[d]["scope_id"] != scope_id
               or ds.deliveries[d]["ad_id"] != ad_id]
        hard = (ad_id, scope_id) in funded
        if not res.check(not bad, "reasoning", f"metric row {ad_id}@{scope_id} cites deliveries from another ad or scope: {bad}.", hard):
            continue
        late = [d for d in dels if ds.deliveries[d]["delivery_date"] > case["as_of"]]
        res.check(not late, "evidence", f"metric row {ad_id}@{scope_id} uses deliveries after the cutoff: {late}.", hard)
        outs = [outcome_reading(ds, d, case["success_event"], case["as_of"]) for d in dels]
        spend = sum(ds.deliveries[d]["spend_usd"] for d in dels)
        p = r.get("primary") or {}
        if all(o.status == CONFIRMED for o in outs):
            n = sum(o.value for o in outs)
            if r.get("qualifying_outcomes") is not None:
                res.check(r["qualifying_outcomes"] == n, "reasoning",
                          f"{ad_id}@{scope_id} reports {r['qualifying_outcomes']} outcomes; records at the cutoff give {n}.", hard)
            if p.get("name") == "cost_per_outcome" and n:
                res.check(money_eq(p.get("value"), round(spend / n, 2)), "reasoning",
                          f"{ad_id}@{scope_id} cost per outcome {p.get('value')} != {spend / n:.2f} from the records.", hard)
            if p.get("name") == "max_confirmed_outcomes":
                res.check(p.get("value") == n, "reasoning", f"{ad_id}@{scope_id} outcome count {p.get('value')} != {n}.", hard)
        else:
            res.check(p.get("status") != CONFIRMED or p.get("value") is None, "evidence",
                      f"{ad_id}@{scope_id} reports a confirmed primary metric while its outcomes are not settled at the cutoff.", hard)
        s = r.get("secondary") or {}
        secs = [secondary_reading(ds, d, case["secondary_metric"], case["as_of"]) for d in dels]
        if all(x.status == CONFIRMED for x in secs):
            rate = 100.0 * sum(x.numerator for x in secs) / sum(x.denominator for x in secs)
            res.check(money_eq(s.get("value"), round(rate, 2)), "reasoning",
                      f"{ad_id}@{scope_id} secondary {s.get('value')} != {rate:.2f}% from the records.", hard)
            res.check(s.get("meets_limit") == meets(rate, case["secondary_operator"], float(case["secondary_limit_pct"])),
                      "reasoning", f"{ad_id}@{scope_id} meets_limit flag is wrong.", hard)
        else:
            res.check(s.get("status") != CONFIRMED, "evidence",
                      f"{ad_id}@{scope_id} marks the secondary metric confirmed but it is not settled at the cutoff.", hard)
        res.check(s.get("operator") == case["secondary_operator"] and money_eq(s.get("limit"), float(case["secondary_limit_pct"])),
                  "reasoning", f"{ad_id}@{scope_id} states the wrong secondary limit.", hard)


def required_comparisons(ds: DataStore, idx: Index, case: dict) -> dict[str, str]:
    """Completed comparisons the plan must report: an arm delivery runs in one of this case's scopes and
    every arm row was reported by the cutoff. Returns {comparison_id: reported_on}."""
    dels = {d["delivery_id"] for s in ds.case_scopes(case["case_id"]) for d in ds.deliveries_by_scope.get(s["scope_id"], [])}
    out = {}
    for cid, rows in idx.comparison.items():
        reported = max(r["reported_on"] for r in rows)
        if reported <= case["as_of"] and any(r["delivery_id"] in dels for r in rows):
            out[cid] = reported
    return out


def arm_from_records(ds: DataStore, case: dict, delivery_ids: list[str]) -> dict:
    """Spend, outcomes, cost per outcome and secondary rate pooled over the given deliveries at the cutoff."""
    spend = sum(ds.deliveries[d]["spend_usd"] for d in delivery_ids)
    outs = [outcome_reading(ds, d, case["success_event"], case["as_of"]) for d in delivery_ids]
    secs = [secondary_reading(ds, d, case["secondary_metric"], case["as_of"]) for d in delivery_ids]
    n = sum(o.value for o in outs) if outs and all(o.status == CONFIRMED for o in outs) else None
    sec_ok = bool(secs) and all(s.status == CONFIRMED for s in secs)
    num = sum(s.numerator for s in secs) if sec_ok else None
    den = sum(s.denominator for s in secs) if sec_ok else None
    rate = 100.0 * num / den if sec_ok and den else None
    return {"spend": round(spend, 2), "outcomes": n, "cost": round(spend / n, 2) if n else None,
            "num": num, "den": den, "rate": round(rate, 2) if rate is not None else None,
            "meets": meets(rate, case["secondary_operator"], float(case["secondary_limit_pct"])) if rate is not None else None}


def same_number(reported, expected) -> bool:
    if expected is None:
        return reported is None
    return isinstance(reported, (int, float)) and not isinstance(reported, bool) and money_eq(reported, expected)


def check_arm(ds: DataStore, case: dict, cid: str, arm: dict, assigned: list[str], res: CaseResult) -> None:
    """Recompute one reported arm from the deliveries the comparison assigned to it."""
    aid = arm.get("arm_id")
    listed = arm.get("delivery_ids") or []
    if not res.check(sorted(listed) == sorted(assigned), "evidence",
                     f"{cid} {aid} lists deliveries {sorted(listed)}; the comparison assigns {sorted(assigned)}."):
        return
    eligible = {s["scope_id"] for s in ds.case_scopes(case["case_id"]) if s["eligible"] == 1}
    excl = list(arm.get("excluded_delivery_ids") or [])
    bad_excl = [d for d in excl if d not in assigned or ds.deliveries[d]["scope_id"] in eligible]
    res.check(not bad_excl, "reasoning",
              f"{cid} {aid} excludes {bad_excl}, which are not assigned deliveries outside the eligible scopes.")
    use = [d for d in assigned if d not in excl]
    if not res.check(bool(use), "reasoning", f"{cid} {aid} excludes every assigned delivery."):
        return
    t = arm_from_records(ds, case, use)
    where = f"{cid} {aid} ({'eligible deliveries ' if excl else ''}{', '.join(use)})"
    res.check(same_number(arm.get("spend_usd"), t["spend"]), "reasoning",
              f"{where} spend {arm.get('spend_usd')} != {t['spend']} from the delivery report.")
    res.check(arm.get("qualifying_outcomes") == t["outcomes"], "reasoning",
              f"{where} reports {arm.get('qualifying_outcomes')} outcomes; records at the cutoff give {t['outcomes']}.")
    res.check(same_number(arm.get("cost_per_outcome"), t["cost"]), "reasoning",
              f"{where} cost per outcome {arm.get('cost_per_outcome')} != {t['cost']} from its assigned deliveries.")
    res.check(same_number(arm.get("secondary_value"), t["rate"]), "reasoning",
              f"{where} secondary rate {arm.get('secondary_value')} != {t['rate']} from its assigned deliveries.")
    if t["rate"] is not None:
        res.check(list(arm.get("secondary_counts") or []) == [t["num"], t["den"]], "reasoning",
                  f"{where} secondary counts {arm.get('secondary_counts')} != {[t['num'], t['den']]}.")
        res.check(arm.get("secondary_status") == CONFIRMED, "reasoning", f"{where} secondary status should be confirmed.")
    else:
        res.check(arm.get("secondary_status") != CONFIRMED, "evidence",
                  f"{where} marks the secondary metric confirmed but it is not settled at the cutoff.")
    res.check(arm.get("meets_secondary_limit") == t["meets"], "reasoning",
              f"{where} meets_secondary_limit {arm.get('meets_secondary_limit')} != {t['meets']}.")
    pooled = arm.get("all_deliveries_pooled")
    if pooled:
        a = arm_from_records(ds, case, assigned)
        res.check(same_number(pooled.get("spend_usd"), a["spend"]) and pooled.get("qualifying_outcomes") == a["outcomes"]
                  and same_number(pooled.get("cost_per_outcome"), a["cost"]), "reasoning",
                  f"{cid} {aid} all-deliveries figures {pooled} do not match the records "
                  f"(${a['spend']}, {a['outcomes']} outcomes, {a['cost']} each).")


def mentions_arm(text: str, arm_id: str, ad_ids: list[str]) -> bool:
    t = text.lower()
    num = arm_id.split("_")[-1]
    return (bool(re.search(rf"\barm[ _-]?0*{int(num)}\b", t)) if num.isdigit() else arm_id.lower() in t) \
        or any(a.lower() in t for a in ad_ids)


def _stems(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOP_WORDS}


def check_design(cid: str, c: dict, rows: list[dict], res: CaseResult) -> None:
    """Check the reported design against the arm records without the agent's own extraction.

    Every held-fixed item must be stated by the records (or, for a shared setting, by the arms' run notes), and
    it must not name an element a recorded change statement says differed. A varied item must not name a control
    the records hold fixed unless a change statement names it too. A recorded change left out of ``varied``
    is a warning.
    """
    held_text = QUOTED_COPY.sub(" ", " ".join(f"{r['held_fixed'] or ''} {r['assignment_method'] or ''}" for r in rows))
    # A quote that ends with its own full stop also ends the sentence around it.
    unquoted = [QUOTED_COPY.sub(lambda m: "“…”." if re.search(r"[.!?…]\W?$", m[0][:-1]) else "“…”", r["changed_element"] or "")
                for r in rows]
    statements = [s for text in unquoted for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text) if CHANGE_WORDS.search(s)]
    change_text = " ".join(statements)
    support = _stems(held_text)
    for item in c.get("held_fixed") or []:
        label, _, value = item.partition(": ")
        claim = value if label in SETTING_LABELS and value else item
        res.check(_stems(claim) <= support, "reasoning", f"{cid} held_fixed item {item!r} is not among the recorded controls.")
        changed = [t for t in DESIGN_ELEMENTS.findall(item) if re.search(rf"\b{re.escape(t[:5])}", change_text, re.I)]
        res.check(not changed, "reasoning",
                  f"{cid} held_fixed item {item!r} names {changed[0] if changed else ''}, which a recorded change statement says differed.")
    varied_text = QUOTED_COPY.sub(" ", " ".join(c.get("varied") or []))
    for word in dict.fromkeys(w.lower() for w in CONTROLLED.findall(varied_text)):
        contradicts = re.search(rf"\b{word}\b", held_text, re.I) and not re.search(rf"\b{word}", change_text, re.I)
        res.check(not contradicts, "reasoning", f"{cid} varied names {word}, which the records hold fixed.")
    for term in dict.fromkeys(t.lower() for t in DESIGN_ELEMENTS.findall(change_text)):
        res.check(term[:5] in varied_text.lower(), "reasoning",
                  f"{cid} varied leaves out the recorded change to {term}.", hard=False)


def signed_test_terms(ds: DataStore, case: dict, rules: Rules) -> dict | None:
    """Test price and timing: the request's own terms first, then the newest in-force signed note for each term."""
    found = rules.test is not None
    terms: dict = {}
    if rules.test:
        for key, value in vars(rules.test).items():
            if key not in ("source_ids", "options", "arms") and value not in (None, 0.0):
                terms[key] = value
    notes = [lim for s in ds.case_scopes(case["case_id"]) for lim in ds.limits_by_scope.get(s["scope_id"], [])
             if lim["reported_on"] <= case["as_of"] and lim["effective_on"] <= case["as_of"]]
    notes.sort(key=lambda lim: (lim["effective_on"], lim["reported_on"], lim["limit_id"]), reverse=True)
    for lim in notes:
        test = parse_limit_note(lim["reason"], int(case["as_of"][:4])).get("test")
        if test:
            found = True
            for key, value in test.items():
                terms.setdefault(key, value)
    if not found:
        return None
    if not terms.get("result_deadline"):
        deadline = requested_result_deadline(case["question"], int(case["as_of"][:4]))
        if deadline:
            terms["result_deadline"] = deadline
    return terms


def expected_test(case: dict, terms: dict | None, allocated: float) -> dict:
    """Recompute a proposed test's cost, budget fit, timing and slot choice from the terms and the CSV rollout."""
    if not terms:
        return {}
    available = round(float(case["budget_usd"]) - allocated, 2)
    start, review, deadline = terms.get("start_date"), terms.get("review_days"), terms.get("result_deadline")
    out: dict = {"available_for_test_usd": available}

    def timing(recipients, per_day, available_per_arm) -> dict:
        t: dict = {}
        if recipients and per_day:
            t["delivery_days"] = -(-recipients // per_day)
            if start and review is not None:
                t["result_date"] = (date.fromisoformat(start) + timedelta(days=t["delivery_days"] + review)).isoformat()
                if deadline:
                    t["fits_deadline"] = t["result_date"] <= deadline
        if recipients and available_per_arm is not None:
            t["enough_recipients"] = available_per_arm >= recipients
        return t

    if terms.get("options"):
        options = []
        for o in terms["options"]:
            options.append(dict(name=o["name"], total_usd=o["total_usd"], recipients_per_arm=o["recipients_per_arm"],
                                fits_budget=o["total_usd"] <= available + TOL,
                                **timing(o["recipients_per_arm"], o["assigned_per_arm_per_day"], o["available_per_arm"])))
        feasible = [o for o in options if o["fits_budget"] and o.get("enough_recipients") is not False
                    and (not deadline or o.get("fits_deadline") is True)]

        def prefer(option: dict) -> tuple[int, float]:  # the larger sample, then the cheaper slot
            return option["recipients_per_arm"], -option["total_usd"]

        chosen = max(feasible, key=prefer, default=None)
        basis = chosen or max(options, key=prefer)
        out.update(chosen_option=chosen["name"] if chosen else None, estimate_option=basis["name"],
                   estimated_cost_usd=basis["total_usd"], quote_options=options,
                   **{k: basis[k] for k in ("fits_budget", "delivery_days", "enough_recipients", "result_date", "fits_deadline")
                      if k in basis})
    else:
        if terms.get("per_arm_usd") is not None:
            setup = terms.get("setup_fee_usd", 0.0)
            cost = terms["per_arm_usd"] * 2 + setup
            out.update(estimated_cost_usd=cost, per_arm_usd=terms["per_arm_usd"], setup_fee_usd=setup,
                       fits_budget=cost <= available + TOL, shortfall_usd=max(0.0, cost - available),
                       per_arm_affordable_usd=max(0.0, available - setup) / 2)
        out.update(timing(terms.get("recipients_per_arm"), terms.get("assigned_per_arm_per_day"), terms.get("available_per_arm")))
        if terms.get("slot_region"):
            out["slot_region"] = terms["slot_region"]
    for key, value in (("start_date", start), ("review_days", review), ("result_deadline", deadline)):
        if value is not None and (key != "review_days" or terms.get("options")):
            out[key] = value
    return out


def same_value(actual, expected) -> bool:
    if type(expected) is bool or expected is None:
        return actual is expected
    if isinstance(expected, (int, float)):
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and money_eq(actual, expected)
    return actual == expected


def check_test_fields(c: dict, expected: dict, res: CaseResult) -> None:
    """Contract fields must be present and correct; any other feasibility field is checked when present."""
    required = {"available_for_test_usd", "estimated_cost_usd", "fits_budget"} if "estimated_cost_usd" in expected else set()
    required |= {k for k in ("fits_deadline", "chosen_option") if k in expected}
    for field in TEST_FIELDS:
        if field not in expected:
            if field in c:
                res.check(False, "reasoning", f"test {field} has no support in the signed terms or request.")
            continue
        if field not in c:
            if field in required:
                res.check(False, "reasoning", f"test {field} is missing; the signed terms and rollout give {expected[field]}.")
            continue
        if field != "quote_options":
            res.check(same_value(c[field], expected[field]), "reasoning",
                      f"test {field} does not match the signed terms and rollout (expected {expected[field]}).")
            continue
        reported = {o.get("name"): o for o in c[field] if isinstance(o, dict)}
        res.check(set(reported) == {o["name"] for o in expected[field]}, "reasoning", "test quote_options do not list the signed slots.")
        for option in expected[field]:
            got = reported.get(option["name"]) or {}
            wrong = [k for k, v in option.items() if k in got and not same_value(got[k], v)]
            res.check(not wrong, "reasoning", f"test slot {option['name']} reports wrong {', '.join(wrong)}.")


def check_comparisons(ds: DataStore, idx: Index, case: dict, parsed: dict, res: CaseResult) -> None:
    allocated = sum(a["allocation_usd"] for a in parsed["allocations_json"])
    limit_txt = f"{float(case['secondary_limit_pct']):g}"
    rules = parse_question(case)
    terms = signed_test_terms(ds, case, rules)
    test_expected = expected_test(case, terms, allocated)
    analyzed_ids = [c.get("comparison_id") for c in parsed["comparisons_json"] if c.get("status") == "analyzed"]
    for cid, reported in sorted(required_comparisons(ds, idx, case).items()):
        res.check(cid in analyzed_ids, "evidence",
                  f"completed comparison {cid} (reported {reported}) runs in this case's scopes but is not analyzed.")
    dup = sorted(k for k, n in Counter(analyzed_ids).items() if n > 1)
    res.check(not dup, "reasoning", f"analyzed comparisons listed more than once: {dup}.")
    for c in parsed["comparisons_json"]:
        st = c.get("status")
        res.check(st in ("analyzed", "proposed"), "reasoning", f"comparison status {st!r} is not analyzed/proposed.")
        res.check(bool(c.get("arms")) and len(c["arms"]) >= 2, "reasoning", "comparison lists fewer than two arms.")
        res.check(bool(c.get("varied")), "reasoning", f"comparison {c.get('comparison_id')} does not say what varied.", hard=False)
        res.check(bool(c.get("held_fixed")), "reasoning", f"comparison {c.get('comparison_id')} does not say what stayed fixed.", hard=False)
        if st == "analyzed":
            cid = c.get("comparison_id")
            rows = idx.comparison.get(cid)
            if not res.check(bool(rows), "evidence", f"analyzed comparison {cid} does not exist."):
                continue
            res.check(max(r["reported_on"] for r in rows) <= case["as_of"], "evidence",
                      f"{cid} was reported after the cutoff.")
            check_design(cid, c, rows, res)
            assigned: dict[str, list[str]] = defaultdict(list)
            for r in rows:
                assigned[r["arm_id"]].append(r["delivery_id"])
            res.check(set(c["arms"]) == set(assigned), "evidence", f"{cid} arms do not match the records.")
            results = c.get("arm_results") or []
            reported_arms = [a.get("arm_id") for a in results]
            res.check(sorted(reported_arms) == sorted(assigned), "reasoning",
                      f"{cid} reports results for arms {sorted(reported_arms)}; the records have arms {sorted(assigned)}.")
            for arm in results:
                if arm.get("arm_id") in assigned:
                    check_arm(ds, case, cid, arm, assigned[arm["arm_id"]], res)
            finding = c.get("finding") or ""
            res.check(bool(finding), "reasoning", f"{cid} has no finding.", hard=False)
            if finding:
                missing = [a.get("arm_id") for a in results if not mentions_arm(finding, a.get("arm_id", ""), a.get("ad_ids") or [])]
                res.check(not missing, "reasoning", f"{cid} finding does not describe arm(s) {missing}.", hard=False)
        else:
            rule = c.get("decision_rule") or ""
            res.check(bool(rule), "reasoning", "proposed test has no decision rule.")
            res.check(limit_txt in rule or case["secondary_metric"].replace("_", " ") in rule.replace("_", " ").lower()
                      or "secondary" in rule.lower(), "reasoning",
                      "decision rule does not name the secondary limit.", hard=False)
            check_test_fields(c, test_expected, res)
    proposed = [c for c in parsed["comparisons_json"] if c.get("status") == "proposed"]
    if terms and (terms.get("per_arm_usd") is not None or terms.get("options")) and not rules.zero_count_test_ad:
        res.check(bool(proposed), "reasoning", "priced test is missing its proposed comparison.")
    res.info["tests"] = len(proposed)


def _norm_copy(s: str) -> str:
    return " ".join(s.replace("’", "'").replace("‘", "'").split()).lower().strip(" .!?")


def copy_owners(ds: DataStore, case: dict, text: str | None) -> list[str]:
    """Ads of this campaign whose copy contains a line quoted in ``text``."""
    spans = [_norm_copy(m.group(1)) for m in QUOTE.finditer(text or "")]
    spans = [s for s in spans if len(s) >= 12]
    return [a["ad_id"] for a in ds.ads_by_campaign.get(case["campaign_id"], [])
            if spans and a["ad_copy"] and any(s in _norm_copy(a["ad_copy"]) for s in spans)]


def media_windows(ds: DataStore, idx: Index, case: dict, rec: dict) -> list[tuple[float, float]]:
    source = rec.get("source_id")
    ad_id = rec.get("ad_variant_id")
    delivery_id = idx.delivery_of(source)
    if delivery_id:
        deliveries = [ds.deliveries[delivery_id]]
    elif source in idx.limit:
        limit = idx.limit[source]
        deliveries = [d for d in ds.deliveries_by_scope.get(limit["scope_id"], []) if d["ad_id"] == limit["ad_id"]]
    elif source in idx.comparison:
        deliveries = [ds.deliveries[r["delivery_id"]] for r in idx.comparison[source]]
        if ad_id and any(d["ad_id"] == ad_id for d in deliveries):
            deliveries = [d for d in deliveries if d["ad_id"] == ad_id]
    else:
        deliveries = []

    # Timestamps are measured from the start of the linked original video, so any moment in that video is a valid
    # reference (a recommendation may point at footage the played slice left out). The played slice is kept as
    # evidence for when the duration cannot be read.
    references = [(d["ad_id"], d["delivery_id"]) for d in deliveries if d["delivery_date"] <= case["as_of"]]
    if not references and not deliveries:
        references = [(source if source in ds.ads else ad_id, None)]
    windows = []
    for media_ad, delivery in dict.fromkeys(references):
        videos = [ds.root / path for path in media_paths(ds.ads.get(media_ad, {})) if Path(path).suffix.lower() == ".mp4"]
        if not videos:
            continue
        window = played_window(ds, delivery, case["as_of"])
        if window:
            windows.append(window)
        for path in videos:
            try:
                windows.append((0.0, duration_ms(path)))
            except (OSError, SubprocessError, ValueError):
                # An unreadable file supplies no duration evidence.
                continue
    return windows


def check_creative_timestamps(ds: DataStore, idx: Index, case: dict, rec: dict, res: CaseResult) -> None:
    timestamps = list(MEDIA_TIMESTAMP.finditer(rec.get("reference") or ""))
    if not timestamps:
        return
    windows = media_windows(ds, idx, case, rec)
    if not windows:
        return
    for stamp in timestamps:
        seconds = float(stamp[3])
        ms = 1000 * (3600 * int(stamp[1] or 0) + 60 * int(stamp[2]) + seconds)
        # A displayed timestamp may be rounded to the nearest second or fractional second.
        tolerance_ms = 500 * 10 ** -len(stamp[3].partition(".")[2])
        valid = seconds < 60 and any(start - tolerance_ms <= ms <= end + tolerance_ms for start, end in windows)
        res.check(valid, "evidence", f"creative timestamp {stamp[0]} is outside the cited video.")


def check_creative(ds: DataStore, idx: Index, case: dict, parsed: dict, res: CaseResult) -> None:
    recs = parsed["creative_recommendations_json"]
    campaign_ads = {a["ad_id"] for a in ds.ads_by_campaign.get(case["campaign_id"], [])}
    cited = {r.get("source_id") for r in parsed["evidence_refs_json"]}
    for r in recs:
        ad = r.get("ad_variant_id")
        res.check(ad is None or ad in campaign_ads, "reasoning", f"creative recommendation names {ad}, not an ad of this campaign.")
        res.check(bool(r.get("element")) and bool(r.get("proposed_change")), "reasoning",
                  "creative recommendation lacks the element or the change.")
        res.check(bool(r.get("reference")), "reasoning", f"creative recommendation for {ad} has no timestamp, detail or copy reference.", hard=False)
        sid = r.get("source_id")
        res.check(bool(sid) and idx.exists(sid, case), "evidence", f"creative recommendation cites unknown source {sid}.", hard=False)
        # A quoted line of copy must be cited to the creative it comes from (the recommendation's own ad when it is one).
        owners = copy_owners(ds, case, r.get("reference"))
        need = [ad] if ad in owners else owners
        if need:
            res.check(sid in need or any(o in cited for o in need), "evidence",
                      f"creative recommendation for {ad} quotes the copy of {'/'.join(need)} without citing that creative.",
                      hard=False)
        if sid in idx.segment:
            res.check(idx.segment[sid]["reported_on"] <= case["as_of"], "evidence", f"{sid} was reported after the cutoff.")
        check_creative_timestamps(ds, idx, case, r, res)
    if CREATIVE_ASK.search(case["question"]):
        res.check(bool(recs), "reasoning", "the request asks about creative but no recommendation was made.", hard=False)
    res.info["creative"] = len(recs)


def check_refs(ds: DataStore, idx: Index, case: dict, parsed: dict, res: CaseResult) -> None:
    refs = parsed["evidence_refs_json"]
    cited = [r.get("source_id") for r in refs]
    res.check(all(r.get("detail") for r in refs), "evidence", "some evidence references have no note.", hard=False)
    unknown = [s for s in cited if not s or not idx.exists(s, case)]
    res.check(not unknown, "evidence", f"cites unknown source IDs: {unknown[:6]}.")
    res.check(case["case_id"] in cited, "evidence", "does not cite the request itself.", hard=False)
    res.check(case["campaign_id"] in cited, "evidence", "does not cite the campaign brief.", hard=False)
    case_scope_ids = {s["scope_id"] for s in ds.case_scopes(case["case_id"])}
    for s in cited:
        if s in ds.scopes:
            sc = ds.scopes[s]
            res.check(s in case_scope_ids or sc["case_id"] is None, "evidence", f"cites {s}, which belongs to another case.")
        d = idx.delivery_of(s) if s else None
        if d and d in ds.deliveries:
            sc = ds.scopes[ds.deliveries[d]["scope_id"]]
            res.check(sc["scope_id"] in case_scope_ids or sc["case_id"] is None or d in
                      {r["delivery_id"] for rows in idx.comparison.values() for r in rows}, "evidence",
                      f"cites {s} from another case's scope.")
        pub = idx.published_on(s) if s else None
        if pub and pub > case["as_of"]:
            detail = next((r.get("detail", "") for r in refs if r.get("source_id") == s), "")
            ok = bool(re.search(r"pending|after the cutoff|not yet|later|expected|published after|arrives", detail, re.I))
            res.check(ok, "evidence", f"cites {s} published {pub}, after the {case['as_of']} cutoff, as evidence.")
    # Each funded placement cites its outcome and secondary records.
    for a in parsed["allocations_json"]:
        ad_id, scope_id = a["ad_variant_id"], a["scope"]["scope_id"]
        dels = [d["delivery_id"] for d in ds.deliveries_by_scope.get(scope_id, []) if d["ad_id"] == ad_id
                and d["delivery_date"] <= case["as_of"]]
        o_ids = {outcome_reading(ds, d, case["success_event"], case["as_of"]).report_id for d in dels}
        s_ids = {secondary_reading(ds, d, case["secondary_metric"], case["as_of"]).report_id for d in dels}
        res.check(bool(o_ids & set(cited)), "evidence", f"funded {ad_id}@{scope_id} does not cite its outcome report.", hard=False)
        res.check(bool(s_ids & set(cited)), "evidence", f"funded {ad_id}@{scope_id} does not cite its secondary report.", hard=False)
    res.info["refs"] = len(refs)


def numbers_in(obj, out: set) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        out.add(round(float(obj), 2))
    elif isinstance(obj, dict):
        for v in obj.values():
            numbers_in(v, out)
    elif isinstance(obj, list):
        for v in obj:
            numbers_in(v, out)
    elif isinstance(obj, str):
        for m in NUM.finditer(obj):
            out.add(round(float(m.group(1).replace(",", "") + (m.group(2) or "")), 2))


def check_grounding(ds: DataStore, idx: Index, case: dict, row: dict, parsed: dict, trace: dict | None,
                    res: CaseResult) -> None:
    """Every number in the rationale and findings must come from the records or the plan."""
    known: set = set()
    numbers_in({k: case[k] for k in ("budget_usd", "outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct")}, known)
    numbers_in(case["question"], known)
    for col in JSON_COLS:
        if col != "evidence_refs_json":
            numbers_in(parsed[col], known)
    known.add(round(parsed["unallocated"], 2))
    scope_ids = {s["scope_id"] for s in ds.case_scopes(case["case_id"])}
    delivery_ids = {d["delivery_id"] for sid in scope_ids for d in ds.deliveries_by_scope.get(sid, [])}
    # Peer and benchmark deliveries of the campaign's ads (client and competitor creatives).
    campaign_ads = {a["ad_id"] for a in ds.ads_by_campaign.get(case["campaign_id"], [])}
    delivery_ids |= {d for d, row in ds.deliveries.items() if row["ad_id"] in campaign_ads}
    for sid in scope_ids:
        numbers_in({"cap": ds.scopes[sid]["max_spend_usd"]}, known)
        for lim in ds.limits_by_scope.get(sid, []):
            numbers_in({"m": lim["max_spend_usd"]}, known)
            numbers_in(lim["reason"], known)
    for did in delivery_ids:
        d = ds.deliveries[did]
        numbers_in({k: d[k] for k in ("spend_usd", "impressions", "clicks")}, known)
        if d["impressions"]:
            known.add(round(100.0 * d["clicks"] / d["impressions"], 2))
        if d["clicks"]:
            known.add(round(d["spend_usd"] / d["clicks"], 2))
        for o in ds.outcomes_by_delivery.get(did, []):
            if o["reported_on"] <= case["as_of"] and o["count"] is not None:
                known.add(float(o["count"]))
                if o["count"]:
                    known.add(round(d["spend_usd"] / o["count"], 2))
                    if d["clicks"]:
                        known.add(round(100.0 * o["count"] / d["clicks"], 2))
                    if d["impressions"]:
                        known.add(round(100.0 * o["count"] / d["impressions"], 2))
        for x in ds.secondary_by_delivery.get(did, []):
            if x["reported_on"] <= case["as_of"]:
                numbers_in({k: x[k] for k in ("numerator", "denominator", "window_days")}, known)
                if x["numerator"] is not None and x["denominator"]:
                    known.add(round(100.0 * x["numerator"] / x["denominator"], 2))
        for g in ds.segments_by_delivery.get(did, []):
            numbers_in({k: g[k] for k in ("playbacks_at_start", "playbacks_at_end", "cta_clicks")}, known)
            if g["playbacks_at_start"]:
                known.add(round(100.0 * g["playbacks_at_end"] / g["playbacks_at_start"], 2))
                if g["cta_clicks"] is not None:
                    known.add(round(100.0 * g["cta_clicks"] / g["playbacks_at_start"], 2))
    if trace:
        numbers_in(trace.get("evaluated"), known)
        numbers_in(trace.get("test_feasibility"), known)
        numbers_in((trace.get("narrative_pack_numbers") or []), known)
    # Arithmetic is allowed only between plan-level numbers (allocations, budget, caps, the metric rows,
    # comparison arms and test terms), so a made-up figure rarely matches by chance.
    core: set = set()
    for col in ("allocations_json", "decision_metrics_json", "comparisons_json"):
        numbers_in(parsed[col], core)
    numbers_in({k: case[k] for k in ("budget_usd", "outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct")}, core)
    core.add(round(parsed["unallocated"], 2))
    for s in ds.case_scopes(case["case_id"]):
        numbers_in({"cap": s["max_spend_usd"]}, core)
    if trace:
        numbers_in(trace.get("test_feasibility"), core)
    base = sorted(known)
    derived = set(known)
    small = sorted(x for x in core if abs(x) <= 100000)
    for i, a in enumerate(small):
        for b in small[i:]:
            derived.add(round(a + b, 2))
            derived.add(round(abs(a - b), 2))

    def grounded(x: float, ndec: int) -> bool:
        if x <= 10 and x == int(x):
            return True  # small counts such as "two arms" or "1 to 2"
        if round(x, 2) in derived:
            return True
        # A rounded figure in the text ("about $4.2") may round a more precise record value.
        return any(round(k, ndec) == round(x, ndec) for k in base)

    texts = [row["rationale"]] + [c.get("finding", "") for c in parsed["comparisons_json"]]
    loose = []
    for t in texts:
        t2 = TIME_LIKE.sub(" ", ID_LIKE.sub(" ", DATE_LIKE.sub(" ", t)))
        for m in NUM.finditer(t2):
            x = float(m.group(1).replace(",", "") + (m.group(2) or ""))
            if 1990 <= x <= 2100 and not m.group(2):
                continue
            if not grounded(x, len(m.group(2) or ".")-1):
                loose.append(m.group(0))
    res.check(not loose, "reasoning", f"numbers in the rationale or findings not traceable to the records: {sorted(set(loose))[:8]}.",
              hard=False)


def brief_amounts(ds: DataStore, case: dict) -> dict[float, str]:
    """Campaign-level amounts in the brief's Budget section (total budget, testing allowance)."""
    brief = ds.brief(case["campaign_id"])
    m = re.search(r"^## Budget\s*$(.*?)(?=^## |\Z)", brief["text"] if brief else "", re.M | re.S)
    out: dict[float, str] = {}
    for line in (m.group(1) if m else "").splitlines():
        label = re.search(r"\*\*([^*]+)\*\*", line)
        for x in MONEY_TXT.finditer(line):
            out.setdefault(round(float((x.group(1) or x.group(2)).replace(",", "")), 2),
                           label.group(1) if label else "budget figure")
    return out


def check_budget_figures(ds: DataStore, case: dict, row: dict, parsed: dict, res: CaseResult) -> None:
    """The plan is measured against the request budget. A campaign-level amount from the brief, or any other figure
    called the budget or allowance, must not stand in for it."""
    plan: set = set()
    numbers_in({k: case[k] for k in ("budget_usd", "outcome_value_usd", "incentive_cost_usd")}, plan)
    numbers_in(ID_LIKE.sub(" ", DATE_LIKE.sub(" ", case["question"])), plan)
    numbers_in([a.get("allocation_usd") for a in parsed["allocations_json"]], plan)
    plan.add(round(sum(a.get("allocation_usd") or 0 for a in parsed["allocations_json"]), 2))
    plan.add(round(parsed["unallocated"], 2))
    for s in ds.case_scopes(case["case_id"]):
        numbers_in({"cap": s["max_spend_usd"]}, plan)
        for lim in ds.limits_by_scope.get(s["scope_id"], []):
            numbers_in({"m": lim["max_spend_usd"]}, plan)
    for sc in parse_question(case).shared_caps:
        plan.add(round(sc.amount, 2))
    for c in parsed["comparisons_json"]:
        if c.get("status") == "proposed":
            numbers_in({k: v for k, v in c.items() if k.endswith("_usd")}, plan)
            numbers_in(c.get("quote_options"), plan)
    brief = brief_amounts(ds, case)
    texts = [row["rationale"]] + [c.get("finding") or c.get("decision_rule") or "" for c in parsed["comparisons_json"]]
    bad: dict[float, str] = {}
    for t in texts:
        t = TIME_LIKE.sub(" ", ID_LIKE.sub(" ", DATE_LIKE.sub(" ", t)))
        for m in MONEY_TXT.finditer(t):
            x = round(float((m.group(1) or m.group(2)).replace(",", "")), 2)
            if x in brief and x not in plan:
                bad.setdefault(x, f"\"{m.group(0).strip()}\" (the brief's {brief[x]})")
        for m in BUDGET_WORD.finditer(t):
            x = round(float((m.group(2) or m.group(5)).replace(",", "")), 2)
            if x not in plan and (x > 10 or m.group(1) or m.group(3) or m.group(4)):
                bad.setdefault(x, f"\"{m.group(0).strip()}\" (" + (f"the brief's {brief[x]})" if x in brief
                                                                    else "not this request's budget or plan)"))
    budget = float(case["budget_usd"])
    res.check(not bad, "reasoning", f"budget figures that are not this request's ${budget:g} budget or its plan: "
              f"{'; '.join(bad[x] for x in sorted(bad))[:300]}.", hard=False)


def check_trace(trace: dict | None, case: dict, res: CaseResult) -> None:
    if not res.check(trace is not None, "evidence", "no agent trace for this case.", hard=False):
        return
    steps = trace.get("steps", [])
    res.check("plan" in steps, "evidence", "trace shows no planning step.")
    res.check("narrative_llm" in steps, "reasoning", f"narrative fell back to the template ({trace.get('narrative_error', 'no model')}).",
              hard=False)
    gt = trace.get("gate_targets") or []
    if gt:
        res.check(bool(trace.get("gates")), "reasoning", "creative requirements were present but not checked.", hard=False)
        res.info["gates"] = len(trace.get("gates") or {})


# ----------------------------------------------------------------------------- samples

def compare_samples(sample_run: Path, gold_path: Path) -> dict:
    gold = {r["case_id"]: r for r in csv.DictReader(open(gold_path, encoding="utf-8"))}
    ours = {r["case_id"]: r for r in csv.DictReader(open(sample_run, encoding="utf-8"))}
    rows = []
    for cid, g in gold.items():
        o = ours.get(cid)
        if o is None:
            rows.append((cid, False, False, "missing"))
            continue
        ga = sorted((a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in json.loads(g["allocations_json"]))
        oa = sorted((a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in json.loads(o["allocations_json"]))
        un_ok = money_eq(g["unallocated_budget_usd"], o["unallocated_budget_usd"])
        gt = [c for c in json.loads(g["comparisons_json"]) if c.get("status") == "proposed" and "fits_budget" in c]
        ot = [c for c in json.loads(o["comparisons_json"]) if c.get("status") == "proposed" and "fits_budget" in c]
        test_ok = (not gt) or (bool(ot) and all(money_eq(a.get("estimated_cost_usd"), b.get("estimated_cost_usd"))
                                                 and a.get("fits_budget") == b.get("fits_budget") for a, b in zip(gt, ot)))
        note = "" if (ga == oa and un_ok) else f"expected {ga} / {g['unallocated_budget_usd']}, got {oa} / {o['unallocated_budget_usd']}"
        if not test_ok:
            note += " test feasibility differs"
        rows.append((cid, ga == oa and un_ok, test_ok, note))
    return {"rows": rows, "alloc_match": sum(r[1] for r in rows), "test_match": sum(r[2] for r in rows), "n": len(rows)}


# ----------------------------------------------------------------------------- report

AREA_HELP = """| Area | What is checked |
| --- | --- |
| Format | Exact header, one row per request, every `_json` cell an array of objects, numeric unallocated budget, non-empty rationale. |
| Evidence | Cited IDs exist and belong to this case (or are peer/comparison records); the request and brief are cited; funded placements cite their outcome and secondary reports; nothing published after `as_of` is used as evidence; metric rows use only deliveries in the right ad and scope dated by the cutoff; a trace exists. |
| Reasoning | Outcome counts, cost per outcome and secondary rates are recomputed from the raw snapshots visible at the cutoff (latest snapshot, pending when the count is null, dashboard exports excluded) and must match; the limit flag must follow from the operator; every completed comparison with an arm delivery in the case's scopes and reported by the cutoff must be analyzed, once; each analyzed comparison must report every recorded arm with exactly the deliveries assigned to it, and each arm's spend, outcomes, cost per outcome, secondary rate, counts, status and limit flag are recomputed from those deliveries (an arm may leave out only assigned deliveries outside the eligible scopes, and its all-deliveries figures are checked too); the finding must describe both arms; every `held_fixed` item must be a control the arm records state and must not name an element a recorded change statement says differed, and `varied` must not name a recorded control unless a change statement names it too; proposed tests need arms, what varies, what stays fixed, and a decision rule naming the secondary limit; priced tests need the contract fields `estimated_cost_usd`, `available_for_test_usd` (budget minus rollout) and `fits_budget`, plus `fits_deadline` when the request sets a result deadline and `chosen_option` when the signed quote offers slots, all recomputed from the request and the newest in-force signed terms; other feasibility fields are checked when present; creative recommendations name campaign ads, an element, a change, a reference and a source, and a quoted line of ad copy cites the creative it comes from; every number in the rationale and findings must trace to the records or the plan; a figure called the budget or allowance must be this request's budget or a plan figure, and the brief's campaign-level total budget and testing allowance must not be quoted. |
| Decision | Allocations go only to eligible scopes of this case and to the client's campaign ads with deliveries there; funded ads have confirmed qualifying outcomes and a confirmed secondary rate inside the limit at the cutoff; spend stays within scope caps, in-force ad limits (published and effective by the cutoff) and shared caps; block requests fund at most one block; allocations plus unallocated equal the budget; a funded placement with a creative requirement (its in-force signed note or the request) needs an affirmative check for every requirement in the trace; unallocated money fails when a placement that passes every check still has room under its caps. |

A cited video timestamp must fall inside the linked original video (its duration, or the played window when the duration cannot be read). The evaluator imports only the dataset loader, the record readers and the request and signed-note parsers, never the planner or the output assembly, so it recomputes these checks rather than repeating the agent's logic.

A hard failure in any area makes the verdict FAIL. Softer findings (missing optional fields, a weak citation, an untraceable number, a template fallback) give PASS (warnings)."""


def write_report(results: list[CaseResult], fmt: list[str], samples: dict | None, out: Path, requests: list[dict],
                 output_name: str, checks: list[dict] | None = None) -> None:
    fam = {c["case_id"]: family_of(c["question"]) for c in requests}
    v = Counter(r.verdict for r in results)
    area_fail = Counter(f.split(":")[0] for r in results for f in r.fails)
    area_warn = Counter(w.split(":")[0] for r in results for w in r.warns)
    warn_kinds = Counter(re.sub(r"\$?\d[\d,]*(?:\.\d+)?%?", "N", re.sub(
        r"\b(ad|scope|delivery|outcome-report|secondary-report|ab-test|ad-limit|video-segment)_\d+", "#",
        w.split(": ", 1)[1]))[:90] for r in results for w in r.warns)
    lines = ["# Evaluation", "",
             f"Evaluator: `code/evaluation/main.py`, run on `{output_name}` against `dataset/marketing_requests.csv` and the "
             "dataset records. It recomputes every metric from the raw snapshots at each case's cutoff rather than reusing "
             "the agent's numbers.", "",
             "## Summary", "",
             "| Verdict | Cases |", "| --- | ---: |"]
    for k in ("PASS", "PASS (warnings)", "FAIL"):
        lines.append(f"| {k} | {v.get(k, 0)} |")
    lines += ["", f"Output contract: {'no problems' if not fmt else '; '.join(fmt)}.", ""]
    lines += ["| Area | Hard failures | Warnings | Checks passed |", "| --- | ---: | ---: | ---: |"]
    passed = Counter()
    for r in results:
        passed.update(r.passed)
    for area in ("format", "evidence", "reasoning", "decision"):
        lines.append(f"| {area} | {area_fail.get(area, 0)} | {area_warn.get(area, 0)} | {passed.get(area, 0)} |")
    if warn_kinds:
        lines += ["", "Most common warnings:", ""]
        for k, n in warn_kinds.most_common(8):
            lines.append(f"- {n} × {k}")
    if samples:
        lines += ["", "## Sample benchmark", "",
                  f"The same agent was run on `dataset/sample_marketing_requests.csv` and compared with the worked plans in "
                  f"`dataset/sample_output.csv`: allocations and unallocated budget match exactly in **{samples['alloc_match']} of "
                  f"{samples['n']}** samples; test cost and budget feasibility match in {samples['test_match']} of {samples['n']}.", ""]
        misses = [r for r in samples["rows"] if not (r[1] and r[2])]
        for cid, a_ok, t_ok, note in misses:
            lines.append(f"- {cid}: {note}")
    if checks:
        caught = sum(c["caught"] for c in checks)
        lines += ["", "## Evaluator self-check", "",
                  f"Each run injects known errors into in-memory copies of real output rows and re-evaluates them; "
                  f"**{caught} of {len(checks)}** were caught. The unchanged row is evaluated alongside each copy, and "
                  "an error only counts as caught if the mutated copy is flagged and the original is not.", "",
                  "| Injected error | Case | Expected | Original | Mutated | Caught | Evaluator message |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for c in checks:
            msg = c["message"].replace("|", "/")
            lines.append(f"| {c['mutation']} | {c['case_id']} | {c['expected']} | {c['baseline']} | {c['verdict']} | "
                         f"{'yes' if c['caught'] else '**no**'} | {msg[:220]} |")
    lines += ["", "## What the checks cover", "", AREA_HELP, "", "## Verdicts", "",
              "| case_id | Verdict | Question type | Allocated / budget | Tests | Creative recs | Refs | Notes |",
              "| --- | --- | --- | --- | ---: | ---: | ---: | --- |"]
    for r in results:
        notes = "; ".join(r.fails + r.warns) or "All checks passed."
        notes = notes.replace("|", "/")
        lines.append(f"| {r.case_id} | {r.verdict} | {fam.get(r.case_id, '')} | ${r.info.get('allocated', 0):g} / "
                     f"${r.info.get('budget', 0):g} | {r.info.get('tests', 0)} | {r.info.get('creative', 0)} | "
                     f"{r.info.get('refs', 0)} | {notes} |")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_trace(trace_dir: Path | None, case_id: str) -> dict | None:
    if trace_dir and (trace_dir / f"{case_id}.json").exists():
        return json.loads((trace_dir / f"{case_id}.json").read_text(encoding="utf-8"))
    return None


def evaluate_case(ds: DataStore, idx: Index, case: dict, row: dict | None, trace: dict | None) -> CaseResult:
    res = CaseResult(case["case_id"])
    if row is None:
        res.check(False, "format", "no output row.")
        return res
    parsed = parse_row(row, res)
    if parsed is None:
        return res
    check_decision(ds, case, parsed, trace, res)
    check_metrics(ds, case, parsed, res)
    check_comparisons(ds, idx, case, parsed, res)
    check_creative(ds, idx, case, parsed, res)
    check_refs(ds, idx, case, parsed, res)
    check_grounding(ds, idx, case, row, parsed, trace, res)
    check_budget_figures(ds, case, row, parsed, res)
    check_trace(trace, case, res)
    return res


def evaluate(output_csv: Path, requests: list[dict], ds: DataStore, trace_dir: Path | None
             ) -> tuple[list[CaseResult], list[str], dict[str, dict]]:
    idx = Index(ds)
    with open(output_csv, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames or []
        rows = list(reader)
    fmt = check_format(header, rows, requests)
    by_id = {r["case_id"]: r for r in rows}
    results = [evaluate_case(ds, idx, case, by_id.get(case["case_id"]), load_trace(trace_dir, case["case_id"]))
               for case in requests]
    return results, fmt, by_id


# ----------------------------------------------------------------------------- self-check

def _edit_json(row: dict, col: str, fn) -> dict:
    new = dict(row)
    new[col] = json.dumps(fn(json.loads(row[col])), ensure_ascii=False, separators=(",", ":"))
    return new


def _first_analyzed(cmps: list[dict]) -> dict:
    return next(c for c in cmps if c.get("status") == "analyzed")


def self_check(ds: DataStore, requests: list[dict], by_id: dict[str, dict], trace_dir: Path | None) -> list[dict]:
    """Inject known errors into copies of real output rows and confirm the checks catch each one.

    Nothing is written back: each mutated row is evaluated in memory next to its unchanged original.
    """
    idx = Index(ds)
    cases = {c["case_id"]: c for c in requests if c["case_id"] in by_id}
    with_ab = [cid for cid, c in cases.items() if required_comparisons(ds, idx, c)]
    ab_case = "case_192" if "case_192" in with_ab else (with_ab[0] if with_ab else None)
    quote_case = next((cid for cid, row in by_id.items() if cid in cases and any(
        c.get("status") == "proposed" and c.get("estimated_cost_usd") and c.get("result_deadline")
        for c in json.loads(row["comparisons_json"]))), None)

    def quoted_rec_case() -> str | None:
        for cid, row in by_id.items():
            if cid not in cases:
                continue
            for r in json.loads(row["creative_recommendations_json"]):
                if copy_owners(ds, cases[cid], r.get("reference")):
                    return cid
        return None

    def bump(field: str, by: float):
        def fn(cmps):
            arm = _first_analyzed(cmps)["arm_results"][0]
            arm[field] = round((arm.get(field) or 0) + by, 2)
            return cmps
        return fn

    def drop_delivery(cmps):
        arm = max(_first_analyzed(cmps)["arm_results"], key=lambda a: len(a["delivery_ids"]))
        arm["delivery_ids"] = arm["delivery_ids"][1:] if len(arm["delivery_ids"]) > 1 else ["delivery_000"]
        return cmps

    def exclude_eligible(cmps):
        arm = _first_analyzed(cmps)["arm_results"][0]
        arm["excluded_delivery_ids"] = arm["delivery_ids"][:1]
        return cmps

    def invent_design(cmps):
        _first_analyzed(cmps).update(varied=["price, offer, language, and CTA"], held_fixed=["ad length"])
        return cmps

    def invent_quote(cmps):
        next(c for c in cmps if c.get("status") == "proposed" and c.get("result_deadline")).update(
            estimated_cost_usd=0, fits_budget=True, result_date="2000-01-01", fits_deadline=True)
        return cmps

    def invent_timestamp(recs):
        rec = next(r for r in recs if media_windows(ds, idx, cases["case_192"], r))
        rec["reference"] = "99:59"
        return recs

    def unknown_gate(trace, key):
        gate = trace["gates"][key]
        for check in gate.get("checks") or [gate]:
            check["satisfies"] = None
        return trace

    def uncite_quote(row: dict) -> dict:
        case = cases[row["case_id"]]
        recs = json.loads(row["creative_recommendations_json"])
        r = next(r for r in recs if copy_owners(ds, case, r.get("reference")))
        owners = copy_owners(ds, case, r.get("reference"))
        need = [r["ad_variant_id"]] if r.get("ad_variant_id") in owners else owners
        r.pop("source_id", None)
        new = _edit_json(row, "creative_recommendations_json", lambda _: recs)
        return _edit_json(new, "evidence_refs_json", lambda refs: [x for x in refs if x.get("source_id") not in need])

    def brief_budget(row: dict) -> dict:
        # Inject a brief amount the row does not already quote, so the warning is new.
        amounts = brief_amounts(ds, cases[row["case_id"]])
        pick = next((x for x in sorted(amounts, reverse=True) if f"{x:g}" not in row["rationale"]), None)
        if pick is None:
            return row
        return dict(row, rationale=row["rationale"] + f" The plan stays inside the USD {pick:g} {amounts[pick].lower()}.")

    mutations = []
    if ab_case:
        mutations += [
            ("Completed comparison removed", ab_case, "FAIL", "is not analyzed",
             lambda row: _edit_json(row, "comparisons_json", lambda c: [x for x in c if x.get("status") != "analyzed"])),
            ("Arm cost per outcome off by $1.50", ab_case, "FAIL", "cost per outcome",
             lambda row: _edit_json(row, "comparisons_json", bump("cost_per_outcome", 1.5))),
            ("Arm secondary rate off by 1 point", ab_case, "FAIL", "secondary rate",
             lambda row: _edit_json(row, "comparisons_json", bump("secondary_value", 1.0))),
            ("Arm cost and secondary rate both wrong", ab_case, "FAIL", ("cost per outcome", "secondary rate"),
             lambda row: _edit_json(_edit_json(row, "comparisons_json", bump("cost_per_outcome", 1.5)),
                                    "comparisons_json", bump("secondary_value", 1.0))),
            ("Arm lists a delivery the comparison did not assign", ab_case, "FAIL", "the comparison assigns",
             lambda row: _edit_json(row, "comparisons_json", drop_delivery)),
            ("Arm excludes an eligible delivery", ab_case, "FAIL", "excludes",
             lambda row: _edit_json(row, "comparisons_json", exclude_eligible)),
            ("Completed comparison invents treatment and controls", ab_case, "FAIL",
             ("which the records hold fixed", "is not among the recorded controls"),
             lambda row: _edit_json(row, "comparisons_json", invent_design)),
        ]
    if quote_case:
        mutations += [
            ("Invented test cost and date with consistent feasibility flags", quote_case, "FAIL",
             ("test estimated_cost_usd does not match", "test result_date does not match"),
             lambda row: _edit_json(row, "comparisons_json", invent_quote)),
            ("Priced test omitted", quote_case, "FAIL", "priced test is missing",
             lambda row: _edit_json(row, "comparisons_json", lambda cmps: [c for c in cmps if c.get("status") != "proposed"])),
            ("Contract field fits_budget dropped from a priced test", quote_case, "FAIL", "test fits_budget is missing",
             lambda row: _edit_json(row, "comparisons_json", lambda cmps: [
                 {k: v for k, v in c.items() if k != "fits_budget"} if c.get("status") == "proposed" else c for c in cmps])),
        ]
    if "case_192" in cases:
        case = cases["case_192"]
        row = by_id["case_192"]
        if json.loads(row["allocations_json"]):
            mutations.append(("Supported rollout removed with budget still balanced", "case_192", "FAIL", "omits supported rollout",
                              lambda row: dict(row, allocations_json="[]", unallocated_budget_usd=case["budget_usd"])))
        if any(media_windows(ds, idx, case, r) for r in json.loads(row["creative_recommendations_json"])):
            mutations.append(("Creative timestamp beyond the cited video", "case_192", "FAIL", "timestamp 99:59 is outside",
                              lambda row: _edit_json(row, "creative_recommendations_json", invent_timestamp)))
        trace = load_trace(trace_dir, "case_192") or {}
        key = next((f"{a['ad_variant_id']}@{a['scope_id']}" for a in trace.get("allocations", [])
                    if trace.get("gates", {}).get(f"{a['ad_variant_id']}@{a['scope_id']}", {}).get("satisfies") is True), None)
        if key:
            mutations.append(("Funded creative approval changed to unknown", "case_192", "FAIL", "without verified creative approval",
                              lambda row: row, lambda trace: unknown_gate(trace, key)))
    first = next(iter(cases), None)
    if first:
        mutations.append(("Rationale quotes the brief's total budget", ab_case or first, "warning", "budget figures",
                          brief_budget))
    qcase = quoted_rec_case()
    if qcase:
        mutations.append(("Quoted ad copy left uncited", qcase, "warning", "without citing that creative", uncite_quote))

    out = []
    for name, cid, expect, needle, fn, *trace_change in mutations:
        case, row = cases[cid], by_id[cid]
        trace = load_trace(trace_dir, cid)
        base = evaluate_case(ds, idx, case, row, trace)
        modified_trace = trace_change[0](deepcopy(trace)) if trace_change else trace
        got = evaluate_case(ds, idx, case, fn(row), modified_trace)
        # Count only messages the mutation added, so a warning the original row already had cannot pass for a catch.
        new = [m for m in (got.fails if expect == "FAIL" else got.warns + got.fails) if m not in base.fails + base.warns]
        needles = needle if isinstance(needle, tuple) else (needle,)
        caught = all(any(n in m for m in new) for n in needles)
        if expect == "FAIL":
            caught = caught and got.verdict == "FAIL"
        out.append({"mutation": name, "case_id": cid, "expected": expect, "baseline": base.verdict,
                    "verdict": got.verdict, "caught": caught,
                    "message": " / ".join(next((m for m in new if n in m), f"'{n}' not flagged") for n in needles)})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default=None, help="dataset folder (default: ORCHESTRATE_DATASET or ../dataset)")
    ap.add_argument("--output", default="output.csv")
    ap.add_argument("--requests", default=None)
    ap.add_argument("--traces", default=str(CODE / "traces"))
    ap.add_argument("--samples", default=str(HERE / "sample_run.csv"), help="agent output on the sample requests")
    ap.add_argument("--report", default=str(HERE / "evaluation.md"))
    ap.add_argument("--cases", default=None, help="comma-separated case IDs (development only)")
    args = ap.parse_args()
    ds = DataStore(Path(args.dataset)) if args.dataset else DataStore()
    requests = read_requests(Path(args.requests) if args.requests else ds.root / "marketing_requests.csv")
    if args.cases:
        requests = [c for c in requests if c["case_id"] in set(args.cases.split(","))]
    trace_dir = Path(args.traces) if args.traces else None
    results, fmt, by_id = evaluate(Path(args.output), requests, ds, trace_dir)
    samples = None
    if args.samples and Path(args.samples).exists():
        samples = compare_samples(Path(args.samples), ds.root / "sample_output.csv")
    checks = self_check(ds, requests, by_id, trace_dir)
    write_report(results, fmt, samples, Path(args.report), requests, Path(args.output).name, checks)
    v = Counter(r.verdict for r in results)
    print(f"{len(results)} cases: " + ", ".join(f"{k} {n}" for k, n in v.items()) + (f"; format: {fmt}" if fmt else ""))
    if samples:
        print(f"samples: allocations {samples['alloc_match']}/{samples['n']}, tests {samples['test_match']}/{samples['n']}")
    missed = [c for c in checks if not c["caught"]]
    print(f"self-check: {len(checks) - len(missed)}/{len(checks)} injected errors caught"
          + "".join(f"\n  MISSED: {c['mutation']} on {c['case_id']} ({c['message']})" for c in missed))
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
