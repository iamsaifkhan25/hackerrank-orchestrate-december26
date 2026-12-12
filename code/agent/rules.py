"""Deterministic extraction of planning rules from request text and signed limit notes.

The kickoff questions and ad-limit reasons are written from a fixed set of
sentence templates. Parsing them with regular expressions keeps every number
that drives an allocation reproducible; the language model never invents a cap,
a price or a threshold. Anything unrecognised is left for the narrative layer.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], start=1)}
NUM = r"(\d+(?:\.\d+)?)"
DATE = r"(\d{4}-\d{2}-\d{2})"


def _f(x: str | None) -> float | None:
    return float(x) if x is not None else None


def month_day(text: str, year: int) -> str | None:
    m = re.search(r"\b(" + "|".join(MONTHS) + r") (\d{1,2})\b", text)
    if not m:
        return None
    return date(year, MONTHS[m.group(1)], int(m.group(2))).isoformat()


def requested_result_deadline(question: str, year: int) -> str | None:
    date_text = "(?:" + "|".join(MONTHS) + r") \d{1,2}\b"
    match = re.search(
        rf"({date_text}) (?:result deadline|readout)|"
        rf"(?:report by|settle by|settled result by|review is on|result by) ({date_text})",
        question,
    )
    return month_day(match[1] or match[2], year) if match else None


@dataclass
class SharedCap:
    ads: list[str]
    amount: float
    effective_on: str
    history: list[tuple[str, float]] = field(default_factory=list)


@dataclass
class TestTerms:
    """Price and timing of a proposed comparison, from the request or a signed note."""

    per_arm_usd: float | None = None
    setup_fee_usd: float = 0.0
    arms: int = 2
    slot_region: str | None = None
    start_date: str | None = None
    result_deadline: str | None = None
    recipients_per_arm: int | None = None
    available_per_arm: int | None = None
    assigned_per_arm_per_day: int | None = None
    review_days: int | None = None
    source_ids: list[str] = field(default_factory=list)
    options: list[dict] = field(default_factory=list)  # mutually exclusive quotes (standard vs accelerated)

    @property
    def estimated_cost_usd(self) -> float | None:
        if self.per_arm_usd is None:
            return None
        return self.per_arm_usd * self.arms + (self.setup_fee_usd or 0.0)

    def timing(self) -> dict:
        """Delivery days, result date and capacity check. The start date is day zero."""
        out: dict = {}
        if self.recipients_per_arm and self.assigned_per_arm_per_day:
            out["delivery_days"] = math.ceil(self.recipients_per_arm / self.assigned_per_arm_per_day)
        if self.recipients_per_arm and self.available_per_arm is not None:
            out["enough_recipients"] = self.available_per_arm >= self.recipients_per_arm
        if self.start_date and "delivery_days" in out and self.review_days is not None:
            d = date.fromisoformat(self.start_date) + timedelta(days=out["delivery_days"] + self.review_days)
            out["result_date"] = d.isoformat()
            if self.result_deadline:
                out["fits_deadline"] = out["result_date"] <= self.result_deadline
        return out


@dataclass
class Rules:
    family: str = "general"
    min_outcomes: int | None = None
    shared_caps: list[SharedCap] = field(default_factory=list)
    unit_values: dict[str, float] = field(default_factory=dict)  # signed contribution per qualifying unit
    unit_values_effective: str | None = None
    block_mode: bool = False             # book one indivisible block at its signed price
    require_positive_net: bool = False
    test: TestTerms | None = None
    wants_test: bool = False
    reference_delivery: str | None = None
    draft_question: str | None = None
    zero_count_test_ad: str | None = None
    placement_requirement: str | None = None
    excluded_regions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


FAMILIES = [
    ("breakdown", r"most efficient qualified delivery"),
    ("peer_benchmark", r"A past campaign report looks stronger"),
    ("ab_credit_edit", r"credits a single creative edit"),
    ("revise_after_launch", r"revise the next creative after a disappointing launch"),
    ("placement_review", r"under the placement review"),
    ("next_week_budget", r"next week.s budget"),
    ("split_two_markets", r"split \$\d+ across the two approved markets"),
    ("creative_earns", r"Which creative earns the next"),
    ("deck_credits", r"latest performance deck credits one creative"),
    ("commit_last", r"Can we commit the last"),
    ("one_more_block", r"one more \$\d+ block"),
    ("test_slot", r"Assess a separate test slot"),
    ("engagement_target", r"to set an engagement target"),
    ("ab_report", r"Review the A/B report"),
    ("two_blocks", r"Review the two delivery blocks"),
    ("reservations", r"reservations are full-budget alternatives|For each block, divide"),
    ("additional_spend", r"additional spend can we actually use"),
    ("where_next", r"Where should the next \$\d+ go"),
]

TEST_WORDS = re.compile(
    r"\b(test|A/B|experiment|comparison|follow-up|trial)\b", re.I)


def family_of(question: str) -> str:
    for name, pat in FAMILIES:
        if re.search(pat, question):
            return name
    return "general"


def parse_question(case: dict) -> Rules:
    q = case["question"]
    r = Rules(family=family_of(q))

    m = re.search(r"Require at least (\d+) confirmed outcomes", q)
    if m:
        r.min_outcomes = int(m.group(1))

    m = re.search(r"The shared cap covers (ad_\d+) and (ad_\d+) together", q)
    if m:
        history = [(d, float(v)) for d, v in re.findall(
            r"The shared cap published and effective on " + DATE + r" (?:is|was) \$" + NUM, q)]
        visible = sorted([h for h in history if h[0] <= case["as_of"]])
        if visible:
            r.shared_caps.append(SharedCap(ads=[m.group(1), m.group(2)], amount=visible[-1][1],
                                           effective_on=visible[-1][0], history=sorted(history)))

    m = re.search(r"contribution terms published and effective on " + DATE + r" are \$" + NUM +
                  r" per qualifying unit for (ad_\d+) and \$" + NUM + r" for (ad_\d+)", q)
    if m and m.group(1) <= case["as_of"]:
        r.unit_values = {m.group(3): float(m.group(2)), m.group(5): float(m.group(4))}
        r.unit_values_effective = m.group(1)

    if re.search(r"Book at most one complete block|No partial blocks|full-budget alternatives", q):
        r.block_mode = True
    if re.search(r"positive net value", q):
        r.require_positive_net = True

    m = re.search(r"Use (delivery_\d+) as the reference extract", q)
    if m:
        r.reference_delivery = m.group(1)
    m = re.search(r"The draft creative question is [‘'\"](.+?)[’'\"]\s", q + " ")
    if m:
        r.draft_question = m.group(1)
    m = re.search(r"follow-up creative test for (ad_\d+) only if the current cohort has a settled count of zero", q)
    if m:
        r.zero_count_test_ad = m.group(1)
    m = re.search(r"Placement approval requires the shipped creative to use (.+?)\.(?:\s|$)", q)
    if m:
        r.placement_requirement = m.group(1)

    # Test pricing stated in the request.
    tt = TestTerms()
    m = re.search(r"at least \$" + NUM + r" of media per arm(?: plus a one-time \$" + NUM + r" setup fee)?", q)
    if m:
        tt.per_arm_usd = float(m.group(1))
        tt.setup_fee_usd = _f(m.group(2)) or 0.0
    m = re.search(r"experiment at \$" + NUM + r" of media for each arm", q)
    if m:
        tt.per_arm_usd = float(m.group(1))
    m = re.search(r"\$" + NUM + r"-per-arm minimum", q)
    if m:
        tt.per_arm_usd = float(m.group(1))
    m = re.search(r"Assess a separate test slot in (.+?) using the balance", q)
    if m:
        tt.slot_region = m.group(1)
    year = int(case["as_of"][:4])
    m = re.search(r"(\w+ \d{1,2}) result deadline", q)
    if m:
        tt.result_deadline = month_day(m.group(1), year)
    if tt.per_arm_usd is not None or tt.slot_region or tt.result_deadline:
        r.test = tt
    r.wants_test = bool(r.test or r.draft_question or r.zero_count_test_ad or re.search(
        r"\b(propose|recommend|design|draft|sketch|suggest)\b[^.?]*\b(test|comparison|experiment|edit)\b"
        r"|what to test next|how would you test|next test|follow-up", q, re.I))
    return r


# ----------------------------------------------------------------------------- limit notes

REQUIREMENT_HINT = re.compile(
    r"requires|needs|must|only if|cleared only|cleared for|Reserve only|reserved for|excluded|cannot|"
    r"is the version cleared|is approved for this slot|only approved presentation|is outside|insufficient|"
    r"Use the |Keep |Show |Start on|Match the visible|does not count|alone|not approved|is enough",
    re.I)
ADMIN_ONLY = re.compile(
    r"^(Placement approval for this variant and segment\.|Current signed spend clearance for this placement\.|"
    r"Current approved ceiling for this delivery line\.|Approved local backup capacity\.|"
    r"Earlier provisional allocation limit\.|Provisional clearance before the placement review\.|"
    r"Signed placement clearance for the current rollout\.)$")


def parse_limit_note(reason: str, year: int) -> dict:
    """Pull structured terms out of one signed limit note."""
    out: dict = {}
    m = re.search(r"Contribution is \$" + NUM + r" per qualifying order", reason)
    if m:
        out["contribution_per_unit"] = float(m.group(1))
    if re.search(r"Signed indivisible booking|No partial placement", reason):
        out["indivisible"] = True
    if re.search(r"Not approved for the current booking|too late to use as an approved quote", reason):
        out["not_current"] = True
    test: dict = {}
    m = re.search(r"media floor is \$" + NUM + r" for each arm and the experiment readout setup is \$" + NUM + r" once", reason)
    if m:
        test.update(per_arm_usd=float(m.group(1)), setup_fee_usd=float(m.group(2)))
    m = re.search(r"Media is \$" + NUM + r" per arm with no setup charge", reason)
    if m:
        test.update(per_arm_usd=float(m.group(1)), setup_fee_usd=0.0)
    m = re.search(r"Each arm must book (\d+) distinct eligible recipients, with (\d+) available per arm in total and (\d+) assigned per arm per day", reason)
    if m:
        test.update(recipients_per_arm=int(m.group(1)), available_per_arm=int(m.group(2)), assigned_per_arm_per_day=int(m.group(3)))
    m = re.search(r"takes (\d+) unique eligible people per arm, with (\d+) available per arm and room to assign (\d+) per arm each day", reason)
    if m:
        test.update(recipients_per_arm=int(m.group(1)), available_per_arm=int(m.group(2)), assigned_per_arm_per_day=int(m.group(3)))
    m = re.search(r"\ballow (two|three|one|\d+) (?:more )?days? after delivery", reason, re.I)
    if m:
        words = {"one": 1, "two": 2, "three": 3}
        count = m.group(1).lower()
        test["review_days"] = words[count] if count in words else int(count)
    m = re.search(r"test slot is (\w+ \d{1,2})", reason)
    if m:
        test["start_date"] = month_day(m.group(1), year)
    m = re.search(r"Start (\w+ \d{1,2}) and allow", reason)
    if m:
        test["start_date"] = month_day(m.group(1), year)
    m = re.search(r"clearance for the new overlay begins " + DATE, reason)
    if m:
        test["start_date"] = m.group(1)
    opts = []
    m = re.search(r"Standard costs \$" + NUM + r" total, needs (\d+) assigned users per arm, has (\d+) available per arm in total, and delivers (\d+) per arm per day", reason)
    if m:
        opts.append(dict(name="standard", total_usd=float(m.group(1)), recipients_per_arm=int(m.group(2)),
                         available_per_arm=int(m.group(3)), assigned_per_arm_per_day=int(m.group(4))))
    m = re.search(r"Accelerated costs \$" + NUM + r" total, needs (\d+) per arm, can deliver (\d+) per arm per day, and has (\d+) approved unique users per arm", reason)
    if m:
        opts.append(dict(name="accelerated", total_usd=float(m.group(1)), recipients_per_arm=int(m.group(2)),
                         assigned_per_arm_per_day=int(m.group(3)), available_per_arm=int(m.group(4))))
    m = re.search(r"Provisional accelerated quote: \$" + NUM + r" and (\d+) available per arm", reason)
    if m:
        out["superseded_quote"] = dict(total_usd=float(m.group(1)), available_per_arm=int(m.group(2)))
    if opts:
        test["options"] = opts
    if test:
        out["test"] = test
    sentences = [s for s in re.split(r"(?<=[.])\s+", reason.strip()) if s]
    req = [s for s in sentences if CREATIVE_WORDS.search(s) and not NON_CREATIVE.search(s) and not ADMIN_ONLY.match(s)]
    if req:
        out["requirement"] = " ".join(req)
    return out


CREATIVE_WORDS = re.compile(
    r"visible|visibly|\bshow|image|artwork|\bart\b|footage|\bcut\b|caption|copy|button|cover|render|\bstill\b|"
    r"opening|screen|legible|readable|shot|frame|played|playback|video|graphic|gallery|tile|photo|hero|finish|"
    r"SKU|wrapper|card|presentation|excerpt|framing|headline|edition|PDF|Telugu|English|destination|"
    r"Learn More|Book Now|Request a demo|Install Now|selector|title|label|cup|drinks?\b|dresser|shoe|"
    r"Swoosh|device|talent|performer|booth|overlay|introduction|presenter|laptop|sweater|schedule|dialog|"
    r"modal|draft|checkout|trim|proposition|qualifier|Quick Share|group-chat|uncropped|height|address|"
    r"names the other market|sequence|meal table|side-on|side profile|prompt|wording|provider|ownership",
    re.I)
NON_CREATIVE = re.compile(
    r"per arm|recipients|days after delivery|result date|start date|day zero|quote|roster|mutually exclusive|"
    r"Availability is local|Standard costs|Accelerated costs|unique users|test slot is|media floor|setup charge|"
    r"unique eligible people|preview master is available|booking cap applies|next review adds|next week adds|"
    r"Different slot requirements after|Preliminary slot spec superseded|Check the media as served|"
    r"Cross-check this unit|full block price|Capacity is already|Contribution is|finance terms|"
    r"Signed indivisible booking|later creative review|returns at the|restores the|after the next handoff|"
    r"next placement is|Next roster|^Provisional allocation before review|^Updated operations approval|"
    r"^Next release for|initially|^Preliminary|initial (request|order)|provisional layout|unsigned version|"
    r"working draft|later assignment replaces|replaces the|after this revision|withdrawn in the next|"
    r"Both slots attach|clearance for the new overlay|earlier pickup brief", re.I)
