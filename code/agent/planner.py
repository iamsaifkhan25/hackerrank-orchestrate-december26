"""Deterministic budget allocation.

Given the evidence visible at ``as_of`` and the parsed rules, decide which
(ad, scope) pairs are fundable and how many dollars each gets. The creative
gate (did the creative that actually ran satisfy the signed placement
requirement?) is supplied by the caller, so this module stays free of model
calls and is fully reproducible.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from .data import DataStore
from .metrics import CONFIRMED, PENDING, Candidate, candidates, limit_history, meets
from .rules import Rules, TestTerms, parse_limit_note, requested_result_deadline

INF = float("inf")
TEST_FEASIBILITY_FIELDS = (
    "estimated_cost_usd", "per_arm_usd", "setup_fee_usd", "available_for_test_usd", "fits_budget",
    "shortfall_usd", "per_arm_affordable_usd", "slot_region", "start_date", "delivery_days", "review_days",
    "enough_recipients", "result_date", "result_deadline", "chosen_option", "estimate_option", "fits_deadline",
    "quote_options",
)


@dataclass
class Evaluated:
    cand: Candidate
    scope: dict
    primary_name: str
    primary_value: float | None
    primary_unit: str
    primary_status: str
    secondary_meets: bool | None
    rank_value: float | None          # higher is better
    ad_cap_usd: float | None          # from the limit in force
    note: dict = field(default_factory=dict)
    unit_value: float | None = None
    block: dict | None = None         # projection for an indivisible block
    gate: dict | None = None          # creative requirement result
    blockers: list[str] = field(default_factory=list)

    @property
    def fundable(self) -> bool:
        return not self.blockers

    @property
    def key(self) -> tuple[str, str]:
        return (self.cand.ad_id, self.cand.scope_id)


@dataclass
class Plan:
    case: dict
    rules: Rules
    evaluated: list[Evaluated]
    ineligible: list[Evaluated]
    allocations: list[dict]
    unallocated_usd: float
    test: dict | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def allocated_usd(self) -> float:
        return sum(a["allocation_usd"] for a in self.allocations)


def _money(x: float) -> float:
    return round(x + 1e-9, 2)


def unit_value_for(ev_note: dict, rules: Rules, case: dict, ad_id: str) -> float | None:
    if ad_id in rules.unit_values:
        return rules.unit_values[ad_id]
    if "contribution_per_unit" in ev_note:
        return ev_note["contribution_per_unit"]
    if case.get("outcome_value_usd"):
        return float(case["outcome_value_usd"])
    return None


def creative_requirements(case: dict, rules: Rules, limit: dict | None, note: dict) -> list[tuple[str, str, str]]:
    requirements = []
    if limit and note.get("requirement"):
        requirements.append(("limit", limit["limit_id"], note["requirement"]))
    if rules.placement_requirement:
        text = f"Placement approval requires the shipped creative to use {rules.placement_requirement}."
        requirements.append(("request", case["case_id"], text))
    return requirements


def creative_verdict(gate: dict | None, requirements: list[tuple[str, str, str]]) -> bool | None:
    """A placement must have an affirmative result for every applicable requirement."""
    checks = (gate.get("checks") or [gate]) if gate else []
    passed = {(c.get("source_id"), c.get("requirement")) for c in checks if c.get("satisfies") is True}
    rejected = {(c.get("source_id"), c.get("requirement")) for c in checks if c.get("satisfies") is False}
    required = {(source_id, text) for _, source_id, text in requirements}
    if required & rejected:
        return False
    if required <= passed:
        return True
    return None


def evaluate(ds: DataStore, case: dict, rules: Rules, scope: dict, gates: dict | None = None) -> list[Evaluated]:
    obj = case["objective"]
    limit = float(case["secondary_limit_pct"])
    op = case["secondary_operator"]
    incentive = float(case["incentive_cost_usd"]) if case.get("incentive_cost_usd") else 0.0
    year = int(case["as_of"][:4])
    out = []
    for c in candidates(ds, case, scope["scope_id"]):
        note = parse_limit_note(c.limit["reason"], year) if c.limit else {}
        sec_ok = meets(c.secondary.value, op, limit) if c.secondary.status == CONFIRMED else None
        n = c.outcomes.value if c.outcomes.status == CONFIRMED else None
        cpo = c.cost_per_outcome
        uv = unit_value_for(note, rules, case, c.ad_id)
        block = None
        if obj == "net_value" and uv is not None and n is not None:
            name, unit = "net_value", "USD"
            pval = n * (uv - incentive) - c.spend_usd
            rank = pval / c.spend_usd if c.spend_usd else None
        elif obj == "max_confirmed_outcomes":
            name, unit = "max_confirmed_outcomes", "count"
            pval = n
            rank = (n / c.spend_usd) if (n is not None and c.spend_usd) else None
        else:
            name, unit = "cost_per_outcome", "USD"
            pval = cpo
            rank = (-cpo) if cpo is not None else None
        if rules.block_mode and c.limit and c.limit["max_spend_usd"] and n is not None and c.spend_usd:
            price = c.limit["max_spend_usd"]
            projected = math.floor(price * n / c.spend_usd + 1e-9)
            block = {"price_usd": price, "projected_outcomes": projected, "limit_id": c.limit["limit_id"]}
            if obj == "net_value" and uv is not None:
                block["projected_net_usd"] = _money(projected * (uv - incentive) - price)
                block["unit_value_usd"] = uv
                block["incentive_usd"] = incentive
        ev = Evaluated(cand=c, scope=scope, primary_name=name, primary_value=pval, primary_unit=unit,
                       primary_status=c.outcomes.status, secondary_meets=sec_ok, rank_value=rank,
                       ad_cap_usd=None, note=note, unit_value=uv, block=block)
        # Spend room for this ad from the limit in force.
        if c.limit:
            cap = c.limit["max_spend_usd"] if c.limit["max_spend_usd"] is not None else INF
            if c.limit["remaining_capacity"] is not None and cpo:
                cap = min(cap, c.limit["remaining_capacity"] * cpo)
            ev.ad_cap_usd = cap
        # Blockers, in the order a reviewer would check them.
        if scope["eligible"] != 1:
            ev.blockers.append("scope not eligible")
        if scope["max_spend_usd"] is not None and scope["max_spend_usd"] <= 0:
            ev.blockers.append("scope cap is $0")
        if c.outcomes.status != CONFIRMED:
            ev.blockers.append(f"qualifying outcomes {c.outcomes.status}")
        elif not n:
            ev.blockers.append("zero confirmed qualifying outcomes")
        elif rules.min_outcomes and n < rules.min_outcomes:
            ev.blockers.append(f"only {n} confirmed outcomes; at least {rules.min_outcomes} required")
        if c.secondary.status == PENDING:
            ev.blockers.append(f"secondary metric pending until {c.secondary.settles_on}")
        elif c.secondary.status != CONFIRMED:
            ev.blockers.append("secondary metric unavailable")
        elif sec_ok is False:
            ev.blockers.append("secondary metric misses the limit")
        if ev.ad_cap_usd is not None and ev.ad_cap_usd <= 0:
            ev.blockers.append(f"ad limit {c.limit['limit_id']} allows $0")
        if note.get("not_current"):
            ev.blockers.append("signed terms not approved for the current booking")
        requirements = creative_requirements(case, rules, c.limit, note) if scope["eligible"] == 1 else []
        if requirements:
            gate = (gates or {}).get(ev.key)
            ev.gate = gate
            verdict = creative_verdict(gate, requirements)
            # A $0 limit already blocks the placement, so its creative is not inspected (see CaseAgent.gates).
            zero_limit = c.limit is not None and c.limit["max_spend_usd"] == 0
            if verdict is False:
                ev.blockers.append("creative does not meet the signed placement requirement")
            elif verdict is None and not zero_limit:
                ev.blockers.append("creative approval is unverified for the placement")
        if rules.block_mode and obj == "net_value" and rules.require_positive_net and block and block.get("projected_net_usd", 0) <= 0:
            ev.blockers.append("projected net value is not positive")
        out.append(ev)
    return out


def _shared_room(rules: Rules, allocated: dict[tuple[str, str], float], ad_id: str) -> float:
    room = INF
    for sc in rules.shared_caps:
        if ad_id in sc.ads:
            used = sum(v for (a, _), v in allocated.items() if a in sc.ads)
            room = min(room, sc.amount - used)
    return room


def spend_room(e: Evaluated, rules: Rules, allocated: dict[tuple[str, str], float], scope_used: dict[str, float],
               remaining: float) -> float:
    scope_cap = e.scope["max_spend_usd"] if e.scope["max_spend_usd"] is not None else INF
    ad_cap = e.ad_cap_usd if e.ad_cap_usd is not None else INF
    return min(remaining, scope_cap - scope_used.get(e.cand.scope_id, 0.0), ad_cap - allocated.get(e.key, 0.0),
               _shared_room(rules, allocated, e.cand.ad_id))


def allocate(case: dict, rules: Rules, evaluated: list[Evaluated]) -> tuple[list[dict], float]:
    budget = float(case["budget_usd"])
    fundable = [e for e in evaluated if e.fundable and e.rank_value is not None]
    if rules.block_mode:
        best = None
        for e in fundable:
            if not e.block or e.block["price_usd"] > budget:
                continue
            cap = e.scope["max_spend_usd"]
            if cap is not None and e.block["price_usd"] > cap + 1e-9:
                continue
            score = (e.block.get("projected_net_usd", e.block["projected_outcomes"]), e.rank_value)
            if best is None or score > best[0]:
                best = (score, e)
        if best is None:
            return [], _money(budget)
        e = best[1]
        amt = _money(e.block["price_usd"])
        return [{"ad_variant_id": e.cand.ad_id, "scope_id": e.cand.scope_id, "allocation_usd": amt}], _money(budget - amt)

    fundable.sort(key=lambda e: (-e.rank_value, e.cand.scope_id, e.cand.ad_id))
    allocated: dict[tuple[str, str], float] = {}
    scope_used: dict[str, float] = {}
    remaining = budget
    for e in fundable:
        if remaining <= 1e-9:
            break
        room = spend_room(e, rules, allocated, scope_used, remaining)
        if room == INF or room <= 1e-9:
            continue
        amt = _money(room)
        allocated[e.key] = amt
        scope_used[e.cand.scope_id] = scope_used.get(e.cand.scope_id, 0.0) + amt
        remaining -= amt
    allocs = [{"ad_variant_id": a, "scope_id": s, "allocation_usd": v} for (a, s), v in allocated.items()]
    return allocs, _money(budget - sum(allocated.values()))


def collect_test_terms(ds: DataStore, case: dict, rules: Rules) -> TestTerms | None:
    """Merge test pricing from the request with any signed note visible at the cutoff."""
    tt = replace(rules.test, source_ids=list(rules.test.source_ids)) if rules.test else TestTerms()
    found = rules.test is not None
    year = int(case["as_of"][:4])
    cutoff = case["as_of"]
    limits = [lim for s in ds.case_scopes(case["case_id"]) for lim in ds.limits_by_scope.get(s["scope_id"], [])
              if lim["reported_on"] <= cutoff and lim["effective_on"] <= cutoff]
    limits.sort(key=lambda lim: (lim["effective_on"], lim["reported_on"], lim["limit_id"]), reverse=True)
    supplied = set()
    for lim in limits:
        note = parse_limit_note(lim["reason"], year).get("test")
        if not note:
            continue
        found = True
        for key, value in note.items():
            if key not in supplied and (key == "options" or getattr(tt, key) in (None, 0.0)):
                setattr(tt, key, value)
                supplied.add(key)
                if lim["limit_id"] not in tt.source_ids:
                    tt.source_ids.append(lim["limit_id"])
    if found and not tt.result_deadline:
        tt.result_deadline = requested_result_deadline(case["question"], year)
    return tt if found else None


def _larger_sample_first(option: dict) -> tuple[int, float]:
    return (-option["recipients_per_arm"], option["total_usd"])


def test_feasibility(case: dict, plan_alloc_usd: float, tt: TestTerms | None) -> dict | None:
    if tt is None:
        return None
    budget = float(case["budget_usd"])
    available = _money(budget - plan_alloc_usd)
    out: dict = {"available_for_test_usd": available, "source_ids": list(dict.fromkeys(tt.source_ids))}
    if tt.options:
        evaluated = []
        for opt in tt.options:
            o = dict(opt)
            o["delivery_days"] = math.ceil(o["recipients_per_arm"] / o["assigned_per_arm_per_day"])
            o["enough_recipients"] = o["available_per_arm"] >= o["recipients_per_arm"]
            o["fits_budget"] = o["total_usd"] <= available + 1e-9
            if tt.start_date and tt.review_days is not None:
                o["result_date"] = (date.fromisoformat(tt.start_date) + timedelta(days=o["delivery_days"] + tt.review_days)).isoformat()
                if tt.result_deadline:
                    o["fits_deadline"] = o["result_date"] <= tt.result_deadline
            evaluated.append(o)
        out["options"] = evaluated
        if tt.start_date:
            out["start_date"] = tt.start_date
        if tt.result_deadline:
            out["result_deadline"] = tt.result_deadline
        if tt.review_days is not None:
            out["review_days"] = tt.review_days
        viable = [o for o in evaluated if o["fits_budget"] and o["enough_recipients"]
                  and (not tt.result_deadline or o.get("fits_deadline") is True)]
        pick = min(viable, key=_larger_sample_first, default=None)
        out["chosen_option"] = pick["name"] if pick else None
        # The top-level estimate describes the chosen slot. When no slot is feasible it describes the slot the
        # selection rule prefers, so cost and feasibility are still reported; chosen_option stays null.
        basis = pick or min(evaluated, key=_larger_sample_first)
        out["estimate_option"] = basis["name"]
        out["estimated_cost_usd"] = basis["total_usd"]
        for key in ("fits_budget", "delivery_days", "enough_recipients", "result_date", "fits_deadline"):
            if key in basis:
                out[key] = basis[key]
        return out
    cost = tt.estimated_cost_usd
    if cost is not None:
        out.update(estimated_cost_usd=_money(cost), per_arm_usd=tt.per_arm_usd, setup_fee_usd=tt.setup_fee_usd,
                   fits_budget=cost <= available + 1e-9, shortfall_usd=_money(max(0.0, cost - available)),
                   per_arm_affordable_usd=_money(max(0.0, available - (tt.setup_fee_usd or 0.0)) / tt.arms))
    timing = tt.timing()
    out.update({k: v for k, v in timing.items()})
    if tt.start_date:
        out["start_date"] = tt.start_date
    if tt.result_deadline:
        out["result_deadline"] = tt.result_deadline
    if tt.slot_region:
        out["slot_region"] = tt.slot_region
    return out


def test_output_fields(feasibility: dict | None) -> dict:
    """Serialize computed feasibility fields, including the available slot choices."""
    if not feasibility:
        return {}
    fields = {key: feasibility[key] for key in TEST_FEASIBILITY_FIELDS if key in feasibility}
    if feasibility.get("options"):
        fields["quote_options"] = feasibility["options"]
    return fields


def build_plan(ds: DataStore, case: dict, rules: Rules, gates: dict | None = None) -> Plan:
    evaluated, ineligible = [], []
    for s in ds.case_scopes(case["case_id"]):
        evs = evaluate(ds, case, rules, s, gates)
        (evaluated if s["eligible"] == 1 else ineligible).extend(evs)
    allocs, unalloc = allocate(case, rules, evaluated)
    plan = Plan(case=case, rules=rules, evaluated=evaluated, ineligible=ineligible,
                allocations=allocs, unallocated_usd=unalloc)
    tt = collect_test_terms(ds, case, rules)
    plan.test = test_feasibility(case, plan.allocated_usd, tt)
    return plan


def requirement_targets(ds: DataStore, case: dict, rules: Rules) -> list[dict]:
    """(ad, scope, requirement) triples that need a creative check before funding."""
    year = int(case["as_of"][:4])
    out = []
    for s in ds.case_scopes(case["case_id"]):
        if s["eligible"] != 1:
            continue
        for c in candidates(ds, case, s["scope_id"]):
            note = parse_limit_note(c.limit["reason"], year) if c.limit else {}
            reqs = creative_requirements(case, rules, c.limit, note)
            for kind, src, text in reqs:
                out.append({"ad_id": c.ad_id, "scope_id": s["scope_id"], "source": kind, "source_id": src,
                            "requirement": text, "delivery_ids": c.delivery_ids,
                            "history": [h["limit_id"] for h in limit_history(ds, s["scope_id"], c.ad_id)]})
    return out
