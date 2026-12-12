# Campaign budget agent: "Are the campaigns working?"

For each client request, the agent reads the brief and the campaign records available at the request's cutoff (`as_of`). It checks the creatives that could change the decision and writes one allocation plan per request to `output.csv`. An evaluator then re-checks every plan against the raw records.

## Setup

- Python 3.11 or newer. The code uses only the standard library, so `requirements.txt` lists no packages.
- `ffmpeg` and `ffprobe` on `PATH`. They pull frames from the played window of video ads for the vision checks.
- An OpenAI API key in the environment: `OPENAI_API_KEY`. See `.env.example` for the optional model settings. The key is read from the environment only. It is never written to traces, the cache or any report.
- The kickoff `dataset/` folder. By default the code looks for `dataset/` beside the `code/` folder, then for `./dataset`. Set `ORCHESTRATE_DATASET` or pass `--dataset` to point elsewhere.

## Reproduce `output.csv`

Run this from the repository root, where `code/` and `dataset/` sit side by side:

```
python code/main.py
```

This writes `output.csv` (UTF-8, LF line endings, the published header). It also writes one trace per case to `code/traces/` and the token and cost report to `code/evaluation/usage_report.md`. From an extracted `code.zip`, run `python main.py --dataset <path to dataset>` instead.

Other commands:

| Command | What it does |
| --- | --- |
| `python code/main.py --input dataset/sample_marketing_requests.csv --output code/evaluation/sample_run.csv --traces code/traces_samples` | Runs the agent on the 37 sample requests that have worked plans. |
| `python code/evaluation/main.py` | Evaluates `output.csv` and the sample run, and writes `code/evaluation/evaluation.md`. |
| `python code/main.py --no-llm` | Deterministic plan with template text and no model calls. Placements requiring creative verification stay unfunded. |
| `python code/main.py --fresh` | Ignores cached model responses, so every call is made live. |
| `python code/main.py --cases case_36,case_37` | Runs only the listed cases. |

## How it works

`agent/agent.py` handles each case in six steps. Every number in the output comes from deterministic code. The model writes only the words.

1. **Read the request** (`rules.py`). Parse the question into terms: minimum confirmed outcomes, shared caps with dated amounts, unit contribution values, block-booking mode, a reference delivery, a placement requirement, and test terms (cost per arm, setup fee, recipients, assignment pace, review days, start date and result deadline). Signed ad-limit notes are parsed the same way.
2. **Retrieve evidence at the cutoff** (`data.py`, `metrics.py`). Load the case's own scopes, then their deliveries and the reports on them. A report counts only if `reported_on <= as_of`, and the latest visible snapshot wins. A null count with a `settles_on` date is *pending*. Dashboard exports and placeholders don't count as outcomes. An ad limit is in force only if it was published *and* took effect by the cutoff.
3. **Check creative requirements** (`creative.py`, vision). Some signed placement notes require a specific creative, for example "forward-facing outdoor running footage with the training caption". For these, `ffmpeg` pulls frames from the window that actually played in that placement, taken from the video segment report. All competing ads go to `gpt-5.5` in one call, and each comes back with a pass or fail verdict, a reference and a reason. An ad that fails can't be funded in that placement.
4. **Plan** (`planner.py`). Only ads in eligible scopes are considered. An ad is fundable only with confirmed outcomes (at least the minimum when one is set), a confirmed secondary rate inside the client's limit, an open ad limit and a passed creative gate. Fundable ads are ranked by the client's objective: cost per outcome, confirmed outcomes per dollar, or net contribution per dollar. The budget is filled greedily, capped by scope caps, in-force ad limits and shared caps. When the best ad is capped, the leftover scope room goes to the next ad. Block requests fund one indivisible block, using projected outcomes and net value. For a proposed test, the planner computes the cost (`per arm × arms + setup`), the money left after the rollout, `fits_budget`, the shortfall, the delivery days, the result date and `fits_deadline`. The result date adds the full delivery days and then the review days to the start date, which counts as day zero. Request terms come first, and each missing term comes from the newest in-force signed note. When the note offers standard and accelerated quotes, each one is checked for budget, recipients and the deadline. The planner picks the feasible option with the larger sample, then the cheaper one. If no option is feasible, `chosen_option` is null, and the top-level estimate describes the option that rule would prefer, named in `estimate_option`.
5. **Comparisons** (`evidence.py`). Every completed A/B comparison that touches the case's deliveries and was reported by the cutoff is analyzed from its arm deliveries. Each arm reports outcomes, cost per outcome and the secondary rate with its counts. When an arm pools a delivery from outside the eligible scope, the eligible-only figures are reported and the excluded delivery IDs are listed. These results feed the narrative. A comparison credits one element only when it isolates that element. Otherwise the finding says the arms compare whole ads. `varied` and `held_fixed` come from the arm records, not the model. `varied` lists the recorded change statements, marked `arm_xx:` when only some arms state them. `held_fixed` lists the controls every arm states, minus anything a change statement names. When the records say only "the planned comparison changed the presentation", the model's reading of the served creatives replaces that phrase, as long as it names nothing the records hold fixed. A new test is proposed when the request asks for one or an in-force signed quote prices one. It changes one element and holds the audience, placement, offer, CTA and per-arm spend fixed. Its price and timing fields come from step 4, never from the model.
6. **Explain** (`narrative.py`). `gpt-5.4-mini` receives a compact evidence pack with the request, brief, plan, metric rows, limit notes, segment tables, comparison results, creative descriptions and test feasibility. It writes, under a strict JSON schema, the creative recommendations, the comparison wording, the decision rule, extra citations and the rationale. It can't change allocations or metrics. Source IDs it cites are kept only if they exist in the dataset. When a recommendation quotes a line of ad copy, the ad that line comes from is cited: it becomes the recommendation's `source_id` if the model gave none, and it is always added to `evidence_refs_json`. The draft is then checked for budget figures. A figure called the budget or allowance must be the request's budget or a plan figure (allocations, unallocated amount, caps, limits or test terms), and the brief's campaign-level total budget and testing allowance must not be quoted. If the check finds a problem, the model gets one redraft with the problems listed. Any field that still fails is replaced with template wording, and the trace records `narrative_check`. When the signed quote offers slots, the computed slot verdict (which slot, or why none fits) is added to the model's rationale. If the call fails, a template rationale is used, the trace records why, and `usage_report.md` counts the failed request and lists the case.

## How the evaluator reviews decisions

`evaluation/main.py` reads `output.csv`, the requests, the dataset and the traces. It recomputes every figure from the raw snapshots at each case's cutoff. It imports only the dataset loader, the record readers and the request and signed-note parsers, never the planner or the output assembly. That way, an error in the agent's logic is not repeated by the check.

- **Evidence**: cited IDs exist and belong to the case (or are peer or comparison records). The request and brief are cited. Funded placements cite their outcome and secondary reports. Nothing published after `as_of` is used as evidence. Metric rows use only the right ad's deliveries in the right scope.
- **Reasoning**: outcome counts, cost per outcome and secondary rates match the records, and the `meets_limit` flags follow from the operator. Every completed comparison with an arm delivery in the case's scopes and reported by the cutoff must be analyzed. Each analyzed comparison must report every recorded arm with exactly the deliveries assigned to it. Each arm's spend, outcomes, cost per outcome, secondary rate and counts, status and limit flag are recomputed from those deliveries. An arm may leave out only assigned deliveries outside the eligible scopes, and its all-deliveries figures are checked too. The finding must describe both arms. Each `held_fixed` item must be a control the arm records state, and it must not name an element that a recorded change statement says differed. `varied` must not name a recorded control unless a change statement names it too. Proposed tests have arms, what varies, what stays fixed and a decision rule naming the secondary limit. For priced tests, the evaluator collects the terms itself and recomputes the contract fields: `estimated_cost_usd`, `available_for_test_usd` (budget minus rollout) and `fits_budget`. It adds `fits_deadline` when the request sets a deadline and `chosen_option` when the quote offers slots. Other feasibility fields are checked only when present. Creative recommendations name campaign ads, an element, a change, a reference and a source, and quoted ad copy cites the creative it comes from. Every number in the rationale and findings must trace to the records or the plan, with only simple arithmetic allowed. A figure called the budget or allowance must be the request's budget or a plan figure, and the brief's campaign total and testing allowance must not appear.
- **Decision**: money goes only to eligible scopes and the client's campaign ads. Funded ads have confirmed outcomes and a passing secondary rate at the cutoff. Scope caps, in-force ad limits and shared caps hold. Allocations plus unallocated equal the budget. A funded placement with a creative requirement, from its signed note or the request, needs an affirmative check in the trace for every requirement. Unallocated money fails when a placement that passes every check still has room under its caps. A cited video timestamp must fall inside the linked original video.

A hard failure gives FAIL. Softer findings give PASS (warnings). The report also scores the sample run against `dataset/sample_output.csv`. Allocations match the worked plans in all 37 samples.

Each evaluator run also runs a self-check. It injects 15 known errors into in-memory copies of real output rows:

- a removed completed comparison
- a wrong arm cost per outcome, a wrong arm secondary rate, and both together
- a wrong arm delivery list, and an arm that excludes an eligible delivery
- an invented treatment and controls
- an invented test cost and date
- an omitted priced test, and a dropped `fits_budget`
- removed rollout with the budget still balanced
- a timestamp past the video's end
- a funded creative whose approval is unknown
- a quoted brief budget
- uncited quoted copy

It then confirms each one is flagged while the unchanged row is not. The results table is in `evaluation.md`. The evaluator exits with status 1 if any injected error is missed.

## Cost and reproducibility

- Every model call goes through `agent/llm.py`, which uses the OpenAI Responses API with strict JSON-schema output and `store: false`. Each call's token usage is logged and summarized in `evaluation/usage_report.md`. Prices are kept in `config/pricing.json`.
- Responses are cached under `cache/llm/`, keyed by a hash of the full request. Rerunning with the cache reproduces the same text at no cost. Identical requests made at the same time, such as two cases describing the same creative, share one call: the second waits and reads the first one's cached answer. `code.zip` leaves the cache out, so a run from the archive makes live calls. `--fresh` makes every call live. The model text can then differ from run to run, but allocations, metrics and test feasibility are deterministic and don't depend on the model. The one exception is the creative gate's verdict, which decides placement eligibility in about 67 cases.
- A full live run makes about 1,500 model calls and costs about $11–14 at standard rates: about $0.02–0.03 per request, mostly the narrative. It takes about 25 minutes with the default 6 workers.
- Extracted video frames are cached under `cache/frames/`.

## Layout

```
main.py               entry point (writes output.csv, traces, usage report)
agent/data.py         read-only dataset loader and indexes
agent/metrics.py      cutoff-aware readings, ad limits, candidates
agent/rules.py        request and signed-note parsing
agent/planner.py      eligibility, ranking, allocation, test feasibility
agent/creative.py     frame extraction, vision gate, creative descriptions
agent/evidence.py     metric rows, A/B arm results, segment tables, citations
agent/narrative.py    narrative prompt and schema
agent/agent.py        per-case orchestration and output assembly
agent/llm.py          OpenAI client, cache, usage ledger
agent/usage.py        usage_report.md writer
evaluation/main.py    evaluator (writes evaluation.md)
config/pricing.json   model prices used for cost estimates
traces/               one JSON trace per scored case, plus _run.json and _usage.jsonl
```
