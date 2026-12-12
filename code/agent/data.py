"""Read-only access to the kickoff dataset.

Every table is loaded into memory once. Each case owns its own scopes, so most
lookups start from ``case_id`` and fan out through ``scope_id`` and
``delivery_id``. Nothing here applies the ``as_of`` cutoff; callers do that in
``metrics.py`` so the filtering rule lives in one place.
"""

from __future__ import annotations

import csv
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

def _default_dataset() -> Path:
    """ORCHESTRATE_DATASET, else ``dataset/`` beside the code folder, else ``./dataset``."""
    if os.environ.get("ORCHESTRATE_DATASET"):
        return Path(os.environ["ORCHESTRATE_DATASET"])
    beside = Path(__file__).resolve().parents[2] / "dataset"
    return beside if beside.exists() else Path.cwd() / "dataset"


def _rows(db_path: Path, table: str) -> list[dict]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = con.execute(f'SELECT * FROM "{table}"')
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        con.close()


def read_requests(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


@dataclass
class DataStore:
    root: Path = field(default_factory=_default_dataset)

    def __post_init__(self) -> None:
        r = self.root
        self.scopes = {s["scope_id"]: s for s in _rows(r / "case_scopes.sqlite", "case_scopes")}
        self.ads = {a["ad_id"]: a for a in _rows(r / "ads.sqlite", "ads")}
        self.deliveries = {d["delivery_id"]: d for d in _rows(r / "delivery_report.sqlite", "delivery_report")}
        self.outcomes = _rows(r / "outcome_reports.sqlite", "outcome_reports")
        self.secondary = _rows(r / "secondary_reports.sqlite", "secondary_reports")
        self.limits = _rows(r / "ad_limits.sqlite", "ad_limits")
        self.ab_rows = _rows(r / "ab_tests.sqlite", "ab_tests")
        self.segments = _rows(r / "video_segment_metrics.sqlite", "video_segment_metrics")

        self.scopes_by_case: dict[str, list[dict]] = defaultdict(list)
        for s in self.scopes.values():
            if s["case_id"]:
                self.scopes_by_case[s["case_id"]].append(s)
        self.deliveries_by_scope: dict[str, list[dict]] = defaultdict(list)
        for d in self.deliveries.values():
            self.deliveries_by_scope[d["scope_id"]].append(d)
        self.outcomes_by_delivery: dict[str, list[dict]] = defaultdict(list)
        for o in self.outcomes:
            self.outcomes_by_delivery[o["delivery_id"]].append(o)
        self.secondary_by_delivery: dict[str, list[dict]] = defaultdict(list)
        for s in self.secondary:
            self.secondary_by_delivery[s["delivery_id"]].append(s)
        self.limits_by_scope: dict[str, list[dict]] = defaultdict(list)
        for lim in self.limits:
            self.limits_by_scope[lim["scope_id"]].append(lim)
        self.ab_by_delivery: dict[str, list[dict]] = defaultdict(list)
        self.ab_by_comparison: dict[str, list[dict]] = defaultdict(list)
        for row in self.ab_rows:
            self.ab_by_delivery[row["delivery_id"]].append(row)
            self.ab_by_comparison[row["comparison_id"]].append(row)
        self.segments_by_delivery: dict[str, list[dict]] = defaultdict(list)
        for seg in self.segments:
            self.segments_by_delivery[seg["delivery_id"]].append(seg)
        for segs in self.segments_by_delivery.values():
            segs.sort(key=lambda s: s["segment_start_ms"])
        self.ads_by_campaign: dict[str, list[dict]] = defaultdict(list)
        for a in self.ads.values():
            self.ads_by_campaign[a["campaign_id"]].append(a)
        self._briefs = self._load_briefs()

    def _load_briefs(self) -> dict[str, dict]:
        briefs = {}
        for path in sorted((self.root / "campaign_briefs").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            cid = None
            for line in text.splitlines():
                if "Campaign ID" in line and "`" in line:
                    cid = line.split("`")[1]
                    break
            if cid:
                briefs[cid] = {"campaign_id": cid, "path": f"campaign_briefs/{path.name}", "text": text}
        return briefs

    def brief(self, campaign_id: str) -> dict | None:
        return self._briefs.get(campaign_id)

    def case_scopes(self, case_id: str) -> list[dict]:
        return sorted(self.scopes_by_case.get(case_id, []), key=lambda s: s["scope_id"])

    def media_file(self, media_path: str) -> Path | None:
        if not media_path:
            return None
        p = self.root / media_path
        return p if p.exists() else None
