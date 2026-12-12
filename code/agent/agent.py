"""Per-case orchestration: retrieve, gate creatives, plan, explain, assemble."""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from subprocess import SubprocessError

from . import narrative
from .creative import check_requirement_group, describe, is_video, played_window
from .data import DataStore
from .evidence import (ab_analysis, base_refs, comparison_entry, decision_metrics, known_source_ids, r2,
                       reference_delivery_info, segment_table)
from .llm import OpenAIClient
from .metrics import CONFIRMED, limit_history
from .planner import Plan, build_plan, requirement_targets, test_output_fields
from .rules import parse_question

CREATIVE_ASK = re.compile(
    r"creative|edit|keep visible|should stay|should remain|remain in the artwork|carry over|refresh|idea|brief for|"
    r"opening|timestamp|image detail|line of copy|caption|what should a|what should the ad say|cut\b|thumbnail|cover",
    re.I)


QUOTED = re.compile(r"[\"“”]([^\"“”]{12,})[\"“”]")


def _norm(s: str) -> str:
    return " ".join(s.replace("’", "'").replace("‘", "'").split()).lower().strip(" .!?")


def money(x: float):
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class CaseAgent:
    def __init__(self, ds: DataStore, client: OpenAIClient | None, use_llm: bool = True) -> None:
        self.ds = ds
        self.client = client
        self.use_llm = bool(use_llm and client and client.available)
        self.known_ids = known_source_ids(ds)

    # ------------------------------------------------------------------ steps
    def gates(self, case: dict, rules, trace: dict) -> dict:
        targets = [t for t in requirement_targets(self.ds, case, rules)]
        # A $0 limit already blocks the ad; no need to inspect it.
        live = []
        for t in targets:
            lim = next((l for l in self.ds.limits if l["limit_id"] == t["source_id"]), None)
            if lim is not None and lim["max_spend_usd"] == 0:
                continue
            live.append(t)
        trace["gate_targets"] = live
        if not live:
            return {}
        if not self.use_llm:
            trace["gate_note"] = "No model available. Placements requiring creative approval cannot be funded."
            return {}
        groups = defaultdict(list)
        for t in live:
            groups[(t["scope_id"], t["requirement"])].append(t)
        assessments = defaultdict(list)
        for (scope_id, req), ts in groups.items():
            try:
                results = check_requirement_group(self.client, self.ds, case, req, ts)
            except (OSError, RuntimeError, SubprocessError, ValueError) as exc:
                trace.setdefault("gate_errors", []).append({"scope_id": scope_id, "error": str(exc)[:200]})
                results = {}
            for target in ts:
                ad_id = target["ad_id"]
                result = results.get(ad_id) or {"satisfies": None, "reason": "Creative approval could not be verified."}
                assessment = dict(result, source_id=target["source_id"], requirement=req)
                assessments[(ad_id, scope_id)].append(assessment)
        out = {}
        for key, checks in assessments.items():
            if len(checks) == 1:
                out[key] = checks[0]
                continue
            verdicts = [c["satisfies"] for c in checks]
            verdict = False if False in verdicts else (True if all(v is True for v in verdicts) else None)
            representative = next(c for c in checks if c["satisfies"] is verdict)
            out[key] = dict(representative, checks=checks)
        trace["gates"] = {f"{a}@{s}": v for (a, s), v in out.items()}
        return out

    def relevant_ads(self, case: dict, rules, plan: Plan, abs_: list[dict], ref_info: dict | None) -> list[tuple[str, str | None]]:
        """(ad_id, delivery_id) pairs worth describing for the narrative, most important first."""
        picks: list[tuple[str, str | None]] = []
        funded = {(a["ad_variant_id"], a["scope_id"]) for a in plan.allocations}
        for e in plan.evaluated:
            if e.key in funded:
                picks.append((e.cand.ad_id, e.cand.delivery_ids[0]))
        for ab in abs_:
            if ab["visible_at_cutoff"]:
                for a in ab["arms"]:
                    for d in a["deliveries"]:
                        picks.append((d["ad_id"], d["delivery_id"]))
        if ref_info:
            picks.append((ref_info["ad_id"], ref_info["delivery_id"]))
        q = case["question"]
        for a in self.ds.ads_by_campaign[case["campaign_id"]]:
            if a["ad_source"] == "peer" and (rules.family in ("engagement_target", "peer_benchmark")
                                            or a["brand"].split()[0].lower() in q.lower()):
                picks.append((a["ad_id"], None))
        ranked = sorted([e for e in plan.evaluated if e.rank_value is not None], key=lambda e: -e.rank_value)
        for e in ranked[:2]:
            picks.append((e.cand.ad_id, e.cand.delivery_ids[0]))
        seen, out = set(), []
        for ad_id, did in picks:
            ad = self.ds.ads[ad_id]
            window = played_window(self.ds, did, case["as_of"]) if (did and is_video(ad)) else None
            key = (ad_id, window)
            if key in seen:
                continue
            seen.add(key)
            out.append((ad_id, did))
        return out[:6]

    def describe_ads(self, case: dict, pairs, trace: dict) -> dict:
        out = {}
        for ad_id, did in pairs:
            ad = self.ds.ads[ad_id]
            window = played_window(self.ds, did, case["as_of"]) if (did and is_video(ad)) else None
            key = f"{ad_id}" + (f"@{did}" if window else "")
            entry = {"ad_id": ad_id, "brand": ad["brand"], "source": ad["ad_source"], "cta": ad["cta"],
                     "copy": ad["ad_copy"], "media": ad["media_path"].replace("\n", " | ") or None}
            if self.use_llm and ad["media_path"]:
                try:
                    entry["looks"] = describe(self.client, self.ds, ad_id, window, case["case_id"])
                except Exception as exc:  # keep going; the narrative can still use copy
                    entry["looks_error"] = str(exc)[:200]
            out[key] = entry
        trace["creative_descriptions"] = list(out)
        return out

    def test_policy(self, case: dict, rules, plan: Plan) -> dict:
        if rules.zero_count_test_ad:
            outs = [e.cand.outcomes for e in plan.evaluated + plan.ineligible if e.cand.ad_id == rules.zero_count_test_ad
                    and e.scope["eligible"] == 1]
            zero = any(o.status == CONFIRMED and o.value == 0 for o in outs)
            return {"propose_test": zero, "reason": f"Account note allows a follow-up test for {rules.zero_count_test_ad} only if its "
                    f"current cohort has a settled count of zero; settled zero = {zero}."}
        if rules.wants_test:
            return {"propose_test": True, "reason": "The request asks for a test or comparison design."}
        if plan.test and (plan.test.get("estimated_cost_usd") is not None or plan.test.get("options")):
            return {"propose_test": True, "reason": "The signed test quote gives the price or slots requested for this case."}
        return {"propose_test": False, "reason": "The request does not ask for a new test."}

    # ------------------------------------------------------------------ pack
    def pack(self, case, rules, plan, dm, abs_, gates, descriptions, ref_info, policy) -> dict:
        brief = self.ds.brief(case["campaign_id"])
        ineligible_better = []
        best_funded = max([e.rank_value for e in plan.evaluated if (e.cand.ad_id, e.cand.scope_id) in
                           {(a["ad_variant_id"], a["scope_id"]) for a in plan.allocations} and e.rank_value is not None],
                          default=None)
        for e in sorted([e for e in plan.ineligible if e.rank_value is not None], key=lambda e: -e.rank_value)[:4]:
            if best_funded is None or e.rank_value > best_funded:
                ineligible_better.append({"ad_id": e.cand.ad_id, "scope_id": e.scope["scope_id"], "region": e.scope["region"],
                                          "audience": e.scope["audience"], "channel": e.scope["channel"],
                                          "device": e.scope["device"], "os": e.scope["os"], "language": e.scope["language"],
                                          "age_band": e.scope["age_band"], "delivery_ids": e.cand.delivery_ids,
                                          "primary_value": r2(e.primary_value), "secondary": r2(e.cand.secondary.value)})
        limit_notes = []
        for e in plan.evaluated:
            hist = limit_history(self.ds, e.cand.scope_id, e.cand.ad_id)
            for h in hist:
                state = ("in force" if e.cand.limit and h["limit_id"] == e.cand.limit["limit_id"] else
                         "published after cutoff" if h["reported_on"] > case["as_of"] else
                         "not yet effective" if h["effective_on"] > case["as_of"] else "superseded")
                limit_notes.append({"limit_id": h["limit_id"], "ad_id": h["ad_id"], "scope_id": h["scope_id"],
                                    "max_spend_usd": h["max_spend_usd"], "effective_on": h["effective_on"],
                                    "reported_on": h["reported_on"], "state": state, "note": h["reason"]})
        seg_dels = {d for e in plan.evaluated for d in e.cand.delivery_ids}
        seg_dels |= {d["delivery_id"] for ab in abs_ for a in ab["arms"] for d in a["deliveries"]}
        segments = {d: segment_table(self.ds, case, d) for d in sorted(seg_dels) if self.ds.segments_by_delivery.get(d)}
        segments = {k: v for k, v in segments.items() if v}
        compact_dm = []
        for r in dm:
            compact_dm.append({k: v for k, v in r.items() if k not in ("delivery_ids",)} | {"delivery_ids": r["delivery_ids"]})
        return {
            "request": {k: case[k] for k in ("case_id", "campaign_id", "question", "as_of", "decision_deadline", "budget_usd",
                                             "objective", "success_event", "outcome_value_usd", "incentive_cost_usd",
                                             "secondary_metric", "secondary_operator", "secondary_limit_pct")},
            "question_family": rules.family,
            "brief": brief["text"][:2500] if brief else None,
            "plan": {"allocations": plan.allocations, "allocated_usd": money(plan.allocated_usd),
                     "unallocated_usd": money(plan.unallocated_usd),
                     "shared_caps": [sc.__dict__ for sc in rules.shared_caps],
                     "min_outcomes_for_unproven": rules.min_outcomes,
                     "block_mode": rules.block_mode, "unit_values": rules.unit_values or None},
            "candidates_in_eligible_scopes": compact_dm,
            "better_looking_ineligible_deliveries": ineligible_better,
            "scopes": [{k: s[k] for k in ("scope_id", "country", "region", "audience", "platform", "channel", "device", "os",
                                          "language", "age_band", "eligible", "max_spend_usd")}
                       for s in self.ds.case_scopes(case["case_id"])],
            "ad_limit_notes": limit_notes,
            "creative_requirement_checks": {f"{a}@{s}": g for (a, s), g in gates.items()},
            "ab_comparisons": abs_,
            "video_segments": segments,
            "creatives": descriptions,
            "reference_delivery": ref_info,
            "draft_creative_question": rules.draft_question,
            "placement_requirement": rules.placement_requirement,
            "test_policy": policy,
            "test_feasibility": {k: v for k, v in (plan.test or {}).items() if k != "source_ids"} or None,
            "creative_policy": {"expected": bool(policy["propose_test"] or CREATIVE_ASK.search(case["question"]))},
        }

    # ------------------------------------------------------------------ fallback text
    def fallback_test(self, case, plan: Plan) -> dict:
        """Generic test design, used only when the model gives none for a test the policy requires."""
        base = plan.allocations[0]["ad_variant_id"] if plan.allocations else None
        op = {"<=": "at or below", "<": "below", ">=": "at or above", ">": "above"}[case["secondary_operator"]]
        return {
            "base_ad_id": base, "arms": ["current version", "edited version"],
            "varied": ["one creative element named in the request"],
            "held_fixed": ["approved audience", "placement", "offer", "CTA", "spend per arm"],
            "decision_rule": f"Switch to the edited version if it improves {case['objective'].replace('_', ' ')} for "
                             f"{case['success_event'].replace('_', ' ')} and {case['secondary_metric'].replace('_', ' ')} "
                             f"stays {op} {float(case['secondary_limit_pct']):g}% after both arms settle.",
        }

    def test_summary(self, test: dict) -> list[str]:
        available = money(test["available_for_test_usd"])
        if test.get("options"):
            chosen = test["chosen_option"]
            if chosen:
                selected = next(o for o in test["options"] if o["name"] == chosen)
                date = f" and settles on {selected['result_date']}" if selected.get("result_date") else ""
                lead = (f"Use the {chosen} slot with {selected['recipients_per_arm']} recipients per arm. "
                        f"It costs ${money(selected['total_usd'])} of the ${available} available{date}.")
            else:
                lead = f"Neither signed slot is feasible with the ${available} left after rollout and the current timing and roster."
            parts = [lead]
            for option in test["options"]:
                failures = []
                if not option["fits_budget"]:
                    failures.append(f"costs ${money(option['total_usd'])}, above the ${available} available")
                if not option["enough_recipients"]:
                    failures.append(f"has {option['available_per_arm']} of {option['recipients_per_arm']} required recipients per arm")
                if option.get("fits_deadline") is False:
                    failures.append(f"settles on {option['result_date']} after the {test['result_deadline']} deadline")
                if failures:
                    parts.append(f"The {option['name']} slot " + " and ".join(failures) + ".")
            return parts

        parts = []
        if test.get("estimated_cost_usd") is not None:
            status = "fits" if test["fits_budget"] else "exceeds"
            parts.append(f"The proposed test costs ${money(test['estimated_cost_usd'])} and {status} the ${available} available.")
        if test.get("result_date"):
            status = " and meets the deadline" if test.get("fits_deadline") is True else ""
            if test.get("fits_deadline") is False:
                status = f" and misses the {test['result_deadline']} deadline"
            parts.append(f"The result settles on {test['result_date']}{status}.")
        return parts

    def fallback_text(self, case, plan: Plan, abs_, policy) -> dict:
        parts = []
        for a in plan.allocations:
            e = next(x for x in plan.evaluated if x.key == (a["ad_variant_id"], a["scope_id"]))
            pv = e.primary_value
            pv_txt = f"${pv:.2f} per outcome" if e.primary_name == "cost_per_outcome" else f"{e.primary_name} {pv:.2f}"
            parts.append(f"Fund {a['ad_variant_id']} in {e.scope['region']} with ${money(a['allocation_usd'])} ({pv_txt}, "
                         f"{case['secondary_metric'].replace('_', ' ')} {e.cand.secondary.value:.2f}% against the "
                         f"{float(case['secondary_limit_pct']):g}% limit).")
        if not plan.allocations:
            parts.append("No placement clears the outcome, secondary metric, and approval requirements, so the budget stays unallocated.")
        if plan.unallocated_usd > 0:
            parts.append(f"${money(plan.unallocated_usd)} stays unallocated because caps or the evidence do not support more spend.")
        analyzed = [{"comparison_id": ab["comparison_id"], "varied": [], "held_fixed": [],
                     "finding": "; ".join(f"{a['arm_id']} {('/'.join(a['ad_ids']))}: {a['pooled']['qualifying_outcomes']} outcomes on "
                                          f"${a['pooled']['spend_usd']}" for a in ab["arms"])}
                    for ab in abs_ if ab["visible_at_cutoff"]]
        proposed = []
        if policy["propose_test"]:
            proposed.append(self.fallback_test(case, plan))
            if plan.test:
                parts.extend(self.test_summary(plan.test))
        return {"creative_recommendations": [], "analyzed_comparisons": analyzed, "proposed_tests": proposed,
                "rationale": " ".join(parts), "extra_evidence": []}

    # ------------------------------------------------------------------ narrative checks
    def check_budget_figures(self, case, plan: Plan, abs_, policy, pack: dict, text: dict, trace: dict) -> dict:
        """Reject budget figures that are not this request's (for example the brief's campaign total).

        One redraft is requested with the problems spelled out. Any field that still quotes a wrong
        budget figure is replaced with the template wording, so a wrong figure never reaches the output.
        """
        brief = self.ds.brief(case["campaign_id"])
        brief_text = brief["text"] if brief else None
        issues = narrative.budget_issues(text, pack, brief_text)
        if not issues:
            return text
        log: dict = {"issues": issues}
        trace["narrative_check"] = log
        try:
            redraft = narrative.write(self.client, pack, case["case_id"],
                                      feedback=narrative.redraft_feedback(issues, pack, text, brief_text))
            trace["steps"].append("narrative_redraft")
            issues = narrative.budget_issues(redraft, pack, brief_text)
            log["redraft_issues"] = issues
            text = redraft
        except Exception as exc:  # keep the first draft and repair it below
            log["redraft_error"] = str(exc)[:300]
        if issues:
            text = self.repair_budget_text(case, plan, abs_, policy, text, issues)
            log["repaired_fields"] = sorted({i["field"] for i in issues})
            trace["steps"].append("narrative_repair")
        return text

    def repair_budget_text(self, case, plan: Plan, abs_, policy, text: dict, issues: list[dict]) -> dict:
        fb = self.fallback_text(case, plan, abs_, policy)
        fields = {i["field"] for i in issues}
        out = dict(text)
        if "rationale" in fields:
            out["rationale"] = fb["rationale"]
        fb_finding = {c["comparison_id"]: c["finding"] for c in fb["analyzed_comparisons"]}
        out["analyzed_comparisons"] = [
            dict(c, finding=fb_finding.get(c["comparison_id"], "")) if f"finding:{c['comparison_id']}" in fields else c
            for c in text.get("analyzed_comparisons", [])]
        fb_rule = fb["proposed_tests"][0]["decision_rule"] if fb["proposed_tests"] else None
        out["proposed_tests"] = [
            dict(p, decision_rule=fb_rule) if (f"decision_rule:{i}" in fields and fb_rule) else p
            for i, p in enumerate(text.get("proposed_tests", []))]
        return out

    def quoted_copy_ads(self, case: dict, *texts: str | None) -> list[str]:
        """Ads of this campaign whose copy contains a line quoted in ``texts`` (client ads first)."""
        spans = [_norm(m.group(1)) for t in texts if t for m in QUOTED.finditer(t)]
        spans = [s for s in spans if len(s) >= 12]
        if not spans:
            return []
        hits = [a for a in self.ds.ads_by_campaign.get(case["campaign_id"], [])
                if a["ad_copy"] and any(s in _norm(a["ad_copy"]) for s in spans)]
        hits.sort(key=lambda a: (a["ad_source"] != "campaign", a["ad_id"]))
        return [a["ad_id"] for a in hits]

    # ------------------------------------------------------------------ run
    def run(self, case: dict) -> tuple[dict, dict]:
        t0 = time.time()
        trace: dict = {"case_id": case["case_id"], "steps": []}
        rules = parse_question(case)
        trace["rules"] = {k: (v.__dict__ if hasattr(v, "__dict__") else v) for k, v in rules.__dict__.items()
                          if k not in ("shared_caps", "test")}
        trace["rules"]["shared_caps"] = [sc.__dict__ for sc in rules.shared_caps]
        trace["rules"]["test"] = rules.test.__dict__ if rules.test else None
        trace["steps"].append("parse_rules")
        gates = self.gates(case, rules, trace)
        trace["steps"].append("creative_gates")
        plan = build_plan(self.ds, case, rules, gates)
        trace["steps"].append("plan")
        trace["evaluated"] = [{"ad_id": e.cand.ad_id, "scope_id": e.cand.scope_id, "deliveries": e.cand.delivery_ids,
                               "primary": r2(e.primary_value), "rank": r2(e.rank_value), "secondary": r2(e.cand.secondary.value),
                               "secondary_status": e.cand.secondary.status, "ad_cap": e.ad_cap_usd,
                               "blockers": e.blockers} for e in plan.evaluated]
        trace["allocations"] = plan.allocations
        trace["unallocated_usd"] = plan.unallocated_usd
        trace["test_feasibility"] = plan.test
        abs_ = ab_analysis(self.ds, plan)
        dm = decision_metrics(plan)
        ref_info = reference_delivery_info(self.ds, case, rules.reference_delivery) if rules.reference_delivery else None
        policy = self.test_policy(case, rules, plan)
        trace["test_policy"] = policy
        descriptions = self.describe_ads(case, self.relevant_ads(case, rules, plan, abs_, ref_info), trace)
        trace["steps"].append("inspect_creatives")
        pack = self.pack(case, rules, plan, dm, abs_, gates, descriptions, ref_info, policy)
        text = None
        if self.use_llm:
            try:
                text = narrative.write(self.client, pack, case["case_id"])
                trace["steps"].append("narrative_llm")
            except Exception as exc:
                trace["narrative_error"] = str(exc)[:500]
        if text is not None:
            text = self.check_budget_figures(case, plan, abs_, policy, pack, text, trace)
        if text is None:
            text = self.fallback_text(case, plan, abs_, policy)
            trace["steps"].append("narrative_fallback")
        elif plan.test and plan.test.get("options"):
            # Keep the model's answer and add the computed slot verdict, so the choice and its reasons are exact.
            summary = " ".join(self.test_summary(plan.test))
            text["rationale"] = f"{text.get('rationale', '').strip()} {summary}".strip()
        text["rationale"] = narrative.clarify_peer_ctr(text["rationale"], ref_info)
        row = self.assemble(case, rules, plan, dm, abs_, gates, text, policy)
        trace["narrative"] = text
        trace["pack_chars"] = len(json.dumps(pack, ensure_ascii=False))
        trace["elapsed_s"] = round(time.time() - t0, 2)
        return row, trace

    def assemble(self, case, rules, plan: Plan, dm, abs_, gates, text: dict, policy) -> dict:
        allocations = [{"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope_id"]},
                        "allocation_usd": money(a["allocation_usd"])} for a in plan.allocations]
        # Completed comparison design and arm numbers come from the records.
        by_id = {c["comparison_id"]: c for c in text.get("analyzed_comparisons", [])}
        comparisons = [comparison_entry(ab, self.ds.ab_by_comparison[ab["comparison_id"]], by_id.get(ab["comparison_id"]))
                       for ab in abs_ if ab["visible_at_cutoff"]]
        proposed = text.get("proposed_tests", []) if policy["propose_test"] else []
        if policy["propose_test"] and not proposed and plan.test and (
            plan.test.get("estimated_cost_usd") is not None or plan.test.get("options")
        ):
            proposed = [self.fallback_test(case, plan)]
        feasibility = test_output_fields(plan.test)
        for p in proposed[:2]:
            item = {"status": "proposed", "comparison_id": None, "arms": p["arms"], "varied": p["varied"],
                    "held_fixed": p["held_fixed"], "decision_rule": p["decision_rule"]}
            if p.get("base_ad_id"):
                item["base_ad_id"] = p["base_ad_id"]
            item.update({k: money(v) if isinstance(v, float) else v for k, v in feasibility.items()})
            comparisons.append(item)
        # Creative recommendations: keep only real ad IDs. A quoted line of ad copy is cited to the ad it
        # comes from: it becomes the source when the model gave none, and is always added to the evidence.
        recs, quoted = [], []
        for r in text.get("creative_recommendations", []):
            if r["ad_variant_id"] and r["ad_variant_id"] not in self.ds.ads:
                continue
            item = {"ad_variant_id": r["ad_variant_id"], "action": r["action"], "element": r["element"],
                    "proposed_change": r["proposed_change"]}
            if r.get("reference"):
                item["reference"] = r["reference"]
            item["reason"] = r["reason"]
            ref_ads = self.quoted_copy_ads(case, r.get("reference"))
            if r["ad_variant_id"] in ref_ads:
                ref_ads.remove(r["ad_variant_id"])
                ref_ads.insert(0, r["ad_variant_id"])
            source = r.get("source_id") if r.get("source_id") in self.known_ids else None
            if source is None and ref_ads:
                source = ref_ads[0]
            if source:
                item["source_id"] = source
            recs.append(item)
            quoted.append(ref_ads + self.quoted_copy_ads(case, r.get("proposed_change")))
        refs = base_refs(self.ds, plan, abs_, gates)
        for r, ads in zip(recs, quoted):
            if r.get("source_id"):
                refs.add(r["source_id"], f"Creative evidence for {r['element']}: {r.get('reference') or r['proposed_change']}"[:220])
            for ad_id in ads:
                line = " ".join(self.ds.ads[ad_id]["ad_copy"].split())
                refs.add(ad_id, f"Copy of {ad_id} quoted in a creative recommendation: \"{line}\""[:220])
        for x in text.get("extra_evidence", []):
            if x["source_id"] in self.known_ids:
                refs.add(x["source_id"], x["detail"][:240])
        return {
            "case_id": case["case_id"],
            "allocations_json": dumps(allocations),
            "unallocated_budget_usd": money(plan.unallocated_usd),
            "decision_metrics_json": dumps(dm),
            "creative_recommendations_json": dumps(recs),
            "comparisons_json": dumps(comparisons),
            "evidence_refs_json": dumps(refs.items),
            "rationale": " ".join(text.get("rationale", "").split()),
        }
