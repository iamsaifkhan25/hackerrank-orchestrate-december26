# Are the Campaigns Working?

I built a Python agent for the December 2026 HackerRank Orchestrate challenge that recommends where to spend a client's remaining ad budget. It takes a campaign request and the records available on its decision date, then recommends which ads to fund, where to run them, and how much to spend. The submitted run produced 500 plans across 30 campaigns using the challenge's synthetic performance data.

## What I built

Each recommendation starts with what the client could have known on the decision date. The agent joins eligible placements to their delivery records and picks the latest reports visible at that cutoff. It keeps pending outcomes separate from confirmed zeroes, applies spending limits in force on that date, and leaves money unallocated when no placement can support the spend.

- **Budget allocation.** Python computes the metrics, ranks eligible ads by the client's objective, and allocates within the request budget, placement caps, and ad limits. It also handles requests for indivisible ad blocks.
- **Creative checks.** When a placement requires specific footage or copy, the agent checks the creative that actually ran. For video, FFmpeg extracts frames from the window that played. A vision model's verdict can affect placement eligibility.
- **A/B comparisons.** The agent recomputes outcomes, cost, and secondary metrics for each arm. It uses the recorded controls to decide whether a result supports a specific creative change or compares two whole ads. For proposed tests with quotes and deadlines, Python calculates cost, delivery time, and reporting time against the budget left after the rollout.
- **Explanations.** The model drafts the rationale and creative recommendations from the evidence pack. The planner owns the allocation amounts and metric calculations. The agent checks cited record IDs and budget figures before writing the final row.

## A decision from the submitted run

In **case_192**, a JBL campaign had $150 left to spend. One cut delivered 69 retained orders at **$9.94 per order** with a **6.35% return rate**, below the client's 10% limit. The other cut cost **$13.45 per retained order** and failed the placement's creative requirement. The plan allocated the full $150 to `ad_201` in `scope_1161` and cited the relevant video window and A/B results. [Submitted output](output.csv)

## How I checked it

I built an evaluator that recomputes metrics and test feasibility from the raw records. It checks the output and per-case traces for cutoff errors, unsupported claims, invalid placements, and budget violations.

| Check | Result |
| --- | --- |
| Full run through my evaluator | 500 passed, 0 warnings, 0 failures |
| Worked examples supplied by HackerRank | Allocations and unallocated budget matched 37 of 37 |
| Deliberately introduced errors | 15 of 15 caught |
| Estimated model usage cost for the full output | $11.20 across 4.46 million tokens |

The cost estimate includes recorded usage from cached responses. Five model calls went to the API during the final run. [Evaluation report](code/evaluation/evaluation.md) · [Usage and cost report](code/evaluation/usage_report.md)

## Run it locally

The project uses Python 3.11+ and the standard library. Model-assisted runs use `OPENAI_API_KEY` from the environment, with `ffmpeg` and `ffprobe` on `PATH` for video frame extraction. See the [environment template](code/.env.example) for model settings.

A one-case run from the repo root needs no API key. It uses template explanations and leaves placements that require vision approval unfunded.

```bash
python code/main.py --no-llm --cases case_36 --output code/traces/smoke.csv --traces code/traces/smoke
```

For a full model-assisted run and evaluation, the commands below write fresh results under `code/traces/` so the checked-in submission and reports stay available.

```bash
python code/main.py --output code/traces/reproduced.csv --usage-report code/traces/reproduced-usage.md
python code/evaluation/main.py --output code/traces/reproduced.csv --report code/traces/reproduced-evaluation.md
```

[Implementation guide](code/README.md) · [Challenge brief](problem_statement.md) · [Dataset](dataset/) · [Submitted code and scored traces](code.zip)
