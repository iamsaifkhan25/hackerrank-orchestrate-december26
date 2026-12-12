"""Cutoff-aware metric calculations.

The one rule for every report table: a record is visible only when its
``reported_on`` is on or before ``as_of``. When a series has several visible
snapshots, the latest one wins. A visible snapshot with a null count and a
``settles_on`` date is a pending result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .data import DataStore

CONFIRMED = "confirmed"
PENDING = "pending"
UNAVAILABLE = "unavailable"


def visible(rows: list[dict], as_of: str, date_key: str = "reported_on") -> list[dict]:
    return [r for r in rows if r[date_key] <= as_of]


def latest(rows: list[dict], as_of: str) -> dict | None:
    rows = visible(rows, as_of)
    if not rows:
        return None
    return max(rows, key=lambda r: (r["reported_on"], r.get("report_id") or ""))


@dataclass
class Reading:
    """One visible value with its provenance."""

    status: str
    value: float | int | None = None
    numerator: int | None = None
    denominator: int | None = None
    report_id: str | None = None
    reported_on: str | None = None
    settles_on: str | None = None
    later_report_ids: list[str] = field(default_factory=list)  # snapshots after the cutoff (never used for decisions)


NON_QUALIFYING_DEFINITION = re.compile(r"^Operational dashboard export|Dashboard placeholder", re.I)


def is_qualifying_report(row: dict) -> bool:
    """Operational exports and placeholders share event names but never count."""
    return not NON_QUALIFYING_DEFINITION.search(row.get("measurement_definition") or "")


def outcome_reading(ds: DataStore, delivery_id: str, event: str, as_of: str) -> Reading:
    rows = [o for o in ds.outcomes_by_delivery.get(delivery_id, [])
            if o["event"] == event and is_qualifying_report(o)]
    later = sorted(o["report_id"] for o in rows if o["reported_on"] > as_of)
    rec = latest(rows, as_of)
    if rec is None:
        return Reading(UNAVAILABLE, later_report_ids=later)
    if rec["count"] is None:
        return Reading(PENDING, report_id=rec["report_id"], reported_on=rec["reported_on"],
                       settles_on=rec["settles_on"], later_report_ids=later)
    return Reading(CONFIRMED, value=rec["count"], report_id=rec["report_id"],
                   reported_on=rec["reported_on"], later_report_ids=later)


def secondary_reading(ds: DataStore, delivery_id: str, metric: str, as_of: str) -> Reading:
    rows = [s for s in ds.secondary_by_delivery.get(delivery_id, []) if s["metric"] == metric]
    later = sorted(s["report_id"] for s in rows if s["reported_on"] > as_of)
    rec = latest(rows, as_of)
    if rec is None:
        return Reading(UNAVAILABLE, later_report_ids=later)
    if rec["numerator"] is None:
        return Reading(PENDING, denominator=rec["denominator"], report_id=rec["report_id"],
                       reported_on=rec["reported_on"], settles_on=rec["settles_on"], later_report_ids=later)
    if not rec["denominator"]:
        return Reading(UNAVAILABLE, numerator=rec["numerator"], denominator=rec["denominator"],
                       report_id=rec["report_id"], reported_on=rec["reported_on"], later_report_ids=later)
    pct = 100.0 * rec["numerator"] / rec["denominator"]
    return Reading(CONFIRMED, value=pct, numerator=rec["numerator"], denominator=rec["denominator"],
                   report_id=rec["report_id"], reported_on=rec["reported_on"], later_report_ids=later)


def meets(value: float | None, operator: str, limit: float) -> bool | None:
    if value is None:
        return None
    v, lim = round(value, 6), round(limit, 6)
    return {"<=": v <= lim, "<": v < lim, ">=": v >= lim, ">": v > lim}.get(operator)


def limit_history(ds: DataStore, scope_id: str, ad_id: str) -> list[dict]:
    rows = [lim for lim in ds.limits_by_scope.get(scope_id, []) if lim["ad_id"] == ad_id]
    return sorted(rows, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))


def ad_limit(ds: DataStore, scope_id: str, ad_id: str, as_of: str) -> dict | None:
    """The limit in force at the cutoff: published and effective on or before ``as_of``.

    A later publication supersedes an earlier one. Notes published by the cutoff
    but effective afterwards (the next allocation window) are not in force.
    """
    rows = [lim for lim in limit_history(ds, scope_id, ad_id)
            if lim["reported_on"] <= as_of and lim["effective_on"] <= as_of]
    if not rows:
        return None
    return max(rows, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))


@dataclass
class Candidate:
    """Pooled evidence for one ad in one scope at the cutoff."""

    ad_id: str
    scope_id: str
    delivery_ids: list[str]
    spend_usd: float
    impressions: int
    clicks: int
    outcomes: Reading
    secondary: Reading
    limit: dict | None

    @property
    def cost_per_outcome(self) -> float | None:
        if self.outcomes.status != CONFIRMED or not self.outcomes.value:
            return None
        return self.spend_usd / self.outcomes.value


def _pool(readings: list[Reading]) -> Reading:
    """Combine one reading per delivery into a pooled reading."""
    if len(readings) == 1:
        return readings[0]
    if any(r.status == PENDING for r in readings):
        pend = next(r for r in readings if r.status == PENDING)
        return Reading(PENDING, report_id=pend.report_id, settles_on=max(r.settles_on or "" for r in readings if r.status == PENDING))
    if any(r.status == UNAVAILABLE for r in readings):
        return Reading(UNAVAILABLE)
    num = sum(r.numerator or 0 for r in readings) if readings[0].denominator is not None else None
    if num is not None:
        den = sum(r.denominator or 0 for r in readings)
        return Reading(CONFIRMED, value=(100.0 * num / den) if den else None, numerator=num, denominator=den,
                       report_id=",".join(r.report_id for r in readings))
    return Reading(CONFIRMED, value=sum(r.value or 0 for r in readings), report_id=",".join(r.report_id for r in readings))


def candidates(ds: DataStore, case: dict, scope_id: str) -> list[Candidate]:
    as_of = case["as_of"]
    by_ad: dict[str, list[dict]] = {}
    for d in ds.deliveries_by_scope.get(scope_id, []):
        if d["delivery_date"] > as_of:
            continue
        if ds.ads[d["ad_id"]]["ad_source"] != "campaign":
            continue
        by_ad.setdefault(d["ad_id"], []).append(d)
    out = []
    for ad_id, dels in sorted(by_ad.items()):
        dels.sort(key=lambda d: d["delivery_id"])
        outs = [outcome_reading(ds, d["delivery_id"], case["success_event"], as_of) for d in dels]
        secs = [secondary_reading(ds, d["delivery_id"], case["secondary_metric"], as_of) for d in dels]
        out.append(Candidate(
            ad_id=ad_id, scope_id=scope_id, delivery_ids=[d["delivery_id"] for d in dels],
            spend_usd=sum(d["spend_usd"] for d in dels), impressions=sum(d["impressions"] for d in dels),
            clicks=sum(d["clicks"] for d in dels), outcomes=_pool(outs), secondary=_pool(secs),
            limit=ad_limit(ds, scope_id, ad_id, as_of),
        ))
    return out
