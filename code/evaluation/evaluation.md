# Evaluation

Evaluator: `code/evaluation/main.py`, run on `output.csv` against `dataset/marketing_requests.csv` and the dataset records. It recomputes every metric from the raw snapshots at each case's cutoff rather than reusing the agent's numbers.

## Summary

| Verdict | Cases |
| --- | ---: |
| PASS | 500 |
| PASS (warnings) | 0 |
| FAIL | 0 |

Output contract: no problems.

| Area | Hard failures | Warnings | Checks passed |
| --- | ---: | ---: | ---: |
| format | 0 | 0 | 1000 |
| evidence | 0 | 0 | 10789 |
| reasoning | 0 | 0 | 15849 |
| decision | 0 | 0 | 6585 |

## Sample benchmark

The same agent was run on `dataset/sample_marketing_requests.csv` and compared with the worked plans in `dataset/sample_output.csv`: allocations and unallocated budget match exactly in **37 of 37** samples; test cost and budget feasibility match in 37 of 37.


## Evaluator self-check

Each run injects known errors into in-memory copies of real output rows and re-evaluates them; **15 of 15** were caught. The unchanged row is evaluated alongside each copy, and an error only counts as caught if the mutated copy is flagged and the original is not.

| Injected error | Case | Expected | Original | Mutated | Caught | Evaluator message |
| --- | --- | --- | --- | --- | --- | --- |
| Completed comparison removed | case_192 | FAIL | PASS | FAIL | yes | evidence: completed comparison ab-test_192 (reported 2026-07-15) runs in this case's scopes but is not analyzed. |
| Arm cost per outcome off by $1.50 | case_192 | FAIL | PASS | FAIL | yes | reasoning: ab-test_192 arm_01 (delivery_2073) cost per outcome 11.44 != 9.94 from its assigned deliveries. |
| Arm secondary rate off by 1 point | case_192 | FAIL | PASS | FAIL | yes | reasoning: ab-test_192 arm_01 (delivery_2073) secondary rate 7.35 != 6.35 from its assigned deliveries. |
| Arm cost and secondary rate both wrong | case_192 | FAIL | PASS | FAIL | yes | reasoning: ab-test_192 arm_01 (delivery_2073) cost per outcome 11.44 != 9.94 from its assigned deliveries. / reasoning: ab-test_192 arm_01 (delivery_2073) secondary rate 7.35 != 6.35 from its assigned deliveries. |
| Arm lists a delivery the comparison did not assign | case_192 | FAIL | PASS | FAIL | yes | evidence: ab-test_192 arm_01 lists deliveries ['delivery_000']; the comparison assigns ['delivery_2073']. |
| Arm excludes an eligible delivery | case_192 | FAIL | PASS | FAIL | yes | reasoning: ab-test_192 arm_01 excludes ['delivery_2073'], which are not assigned deliveries outside the eligible scopes. |
| Completed comparison invents treatment and controls | case_192 | FAIL | PASS | FAIL | yes | reasoning: ab-test_192 varied names offer, which the records hold fixed. / reasoning: ab-test_192 held_fixed item 'ad length' is not among the recorded controls. |
| Invented test cost and date with consistent feasibility flags | case_50 | FAIL | PASS | FAIL | yes | reasoning: test estimated_cost_usd does not match the signed terms and rollout (expected 50.0). / reasoning: test result_date does not match the signed terms and rollout (expected 2026-01-31). |
| Priced test omitted | case_50 | FAIL | PASS | FAIL | yes | reasoning: priced test is missing its proposed comparison. |
| Contract field fits_budget dropped from a priced test | case_50 | FAIL | PASS | FAIL | yes | reasoning: test fits_budget is missing; the signed terms and rollout give True. |
| Supported rollout removed with budget still balanced | case_192 | FAIL | PASS | FAIL | yes | decision: plan omits supported rollout: $150.00 could still go to ad_201@scope_1161. |
| Creative timestamp beyond the cited video | case_192 | FAIL | PASS | FAIL | yes | evidence: creative timestamp 99:59 is outside the cited video. |
| Funded creative approval changed to unknown | case_192 | FAIL | PASS | FAIL | yes | decision: ad_201@scope_1161 is funded without verified creative approval for every applicable requirement. |
| Rationale quotes the brief's total budget | case_192 | warning | PASS | PASS (warnings) | yes | reasoning: budget figures that are not this request's $150 budget or its plan: "USD 570" (the brief's Total budget). |
| Quoted ad copy left uncited | case_38 | warning | PASS | PASS (warnings) | yes | evidence: creative recommendation for ad_67 quotes the copy of ad_67 without citing that creative. |

## What the checks cover

| Area | What is checked |
| --- | --- |
| Format | Exact header, one row per request, every `_json` cell an array of objects, numeric unallocated budget, non-empty rationale. |
| Evidence | Cited IDs exist and belong to this case (or are peer/comparison records); the request and brief are cited; funded placements cite their outcome and secondary reports; nothing published after `as_of` is used as evidence; metric rows use only deliveries in the right ad and scope dated by the cutoff; a trace exists. |
| Reasoning | Outcome counts, cost per outcome and secondary rates are recomputed from the raw snapshots visible at the cutoff (latest snapshot, pending when the count is null, dashboard exports excluded) and must match; the limit flag must follow from the operator; every completed comparison with an arm delivery in the case's scopes and reported by the cutoff must be analyzed, once; each analyzed comparison must report every recorded arm with exactly the deliveries assigned to it, and each arm's spend, outcomes, cost per outcome, secondary rate, counts, status and limit flag are recomputed from those deliveries (an arm may leave out only assigned deliveries outside the eligible scopes, and its all-deliveries figures are checked too); the finding must describe both arms; every `held_fixed` item must be a control the arm records state and must not name an element a recorded change statement says differed, and `varied` must not name a recorded control unless a change statement names it too; proposed tests need arms, what varies, what stays fixed, and a decision rule naming the secondary limit; priced tests need the contract fields `estimated_cost_usd`, `available_for_test_usd` (budget minus rollout) and `fits_budget`, plus `fits_deadline` when the request sets a result deadline and `chosen_option` when the signed quote offers slots, all recomputed from the request and the newest in-force signed terms; other feasibility fields are checked when present; creative recommendations name campaign ads, an element, a change, a reference and a source, and a quoted line of ad copy cites the creative it comes from; every number in the rationale and findings must trace to the records or the plan; a figure called the budget or allowance must be this request's budget or a plan figure, and the brief's campaign-level total budget and testing allowance must not be quoted. |
| Decision | Allocations go only to eligible scopes of this case and to the client's campaign ads with deliveries there; funded ads have confirmed qualifying outcomes and a confirmed secondary rate inside the limit at the cutoff; spend stays within scope caps, in-force ad limits (published and effective by the cutoff) and shared caps; block requests fund at most one block; allocations plus unallocated equal the budget; a funded placement with a creative requirement (its in-force signed note or the request) needs an affirmative check for every requirement in the trace; unallocated money fails when a placement that passes every check still has room under its caps. |

A cited video timestamp must fall inside the linked original video (its duration, or the played window when the duration cannot be read). The evaluator imports only the dataset loader, the record readers and the request and signed-note parsers, never the planner or the output assembly, so it recomputes these checks rather than repeating the agent's logic.

A hard failure in any area makes the verdict FAIL. Softer findings (missing optional fields, a weak citation, an untraceable number, a template fallback) give PASS (warnings).

## Verdicts

| case_id | Verdict | Question type | Allocated / budget | Tests | Creative recs | Refs | Notes |
| --- | --- | --- | --- | ---: | ---: | ---: | --- |
| case_36 | PASS | one_more_block | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_37 | PASS | deck_credits | $100 / $130 | 0 | 1 | 16 | All checks passed. |
| case_38 | PASS | creative_earns | $145 / $145 | 0 | 1 | 11 | All checks passed. |
| case_41 | PASS | ab_credit_edit | $135 / $135 | 0 | 2 | 10 | All checks passed. |
| case_43 | PASS | commit_last | $160 / $160 | 0 | 0 | 11 | All checks passed. |
| case_44 | PASS | one_more_block | $125 / $125 | 0 | 1 | 11 | All checks passed. |
| case_46 | PASS | peer_benchmark | $135 / $135 | 0 | 0 | 10 | All checks passed. |
| case_47 | PASS | ab_credit_edit | $135 / $135 | 0 | 2 | 12 | All checks passed. |
| case_48 | PASS | ab_credit_edit | $130 / $130 | 0 | 2 | 11 | All checks passed. |
| case_49 | PASS | breakdown | $150 / $150 | 0 | 0 | 10 | All checks passed. |
| case_50 | PASS | general | $115 / $166 | 1 | 2 | 16 | All checks passed. |
| case_52 | PASS | general | $0 / $150 | 0 | 2 | 14 | All checks passed. |
| case_54 | PASS | reservations | $150 / $160 | 0 | 0 | 11 | All checks passed. |
| case_55 | PASS | revise_after_launch | $60 / $120 | 1 | 2 | 11 | All checks passed. |
| case_57 | PASS | peer_benchmark | $145 / $145 | 0 | 1 | 11 | All checks passed. |
| case_58 | PASS | general | $120 / $120 | 0 | 2 | 13 | All checks passed. |
| case_59 | PASS | reservations | $135 / $135 | 0 | 0 | 10 | All checks passed. |
| case_60 | PASS | creative_earns | $150 / $150 | 0 | 2 | 12 | All checks passed. |
| case_61 | PASS | placement_review | $140 / $140 | 0 | 1 | 10 | All checks passed. |
| case_62 | PASS | additional_spend | $62 / $125 | 0 | 2 | 14 | All checks passed. |
| case_63 | PASS | reservations | $131 / $145 | 0 | 1 | 11 | All checks passed. |
| case_64 | PASS | placement_review | $120 / $120 | 0 | 1 | 10 | All checks passed. |
| case_65 | PASS | where_next | $135 / $135 | 0 | 0 | 12 | All checks passed. |
| case_67 | PASS | where_next | $155 / $155 | 0 | 0 | 9 | All checks passed. |
| case_68 | PASS | engagement_target | $125 / $125 | 0 | 2 | 13 | All checks passed. |
| case_70 | PASS | commit_last | $125 / $125 | 0 | 0 | 11 | All checks passed. |
| case_71 | PASS | general | $150 / $150 | 1 | 2 | 12 | All checks passed. |
| case_72 | PASS | engagement_target | $120 / $120 | 0 | 2 | 17 | All checks passed. |
| case_73 | PASS | peer_benchmark | $125 / $125 | 0 | 1 | 12 | All checks passed. |
| case_74 | PASS | commit_last | $160 / $160 | 0 | 0 | 11 | All checks passed. |
| case_75 | PASS | general | $130 / $130 | 0 | 1 | 11 | All checks passed. |
| case_76 | PASS | general | $135 / $135 | 0 | 0 | 11 | All checks passed. |
| case_77 | PASS | ab_credit_edit | $120 / $120 | 0 | 2 | 13 | All checks passed. |
| case_78 | PASS | general | $125 / $125 | 1 | 2 | 13 | All checks passed. |
| case_80 | PASS | ab_credit_edit | $140 / $140 | 0 | 1 | 11 | All checks passed. |
| case_81 | PASS | commit_last | $155 / $155 | 0 | 0 | 11 | All checks passed. |
| case_82 | PASS | next_week_budget | $110 / $125 | 1 | 2 | 14 | All checks passed. |
| case_83 | PASS | revise_after_launch | $77 / $155 | 0 | 1 | 11 | All checks passed. |
| case_85 | PASS | ab_report | $130 / $130 | 0 | 1 | 11 | All checks passed. |
| case_86 | PASS | general | $160 / $160 | 1 | 2 | 13 | All checks passed. |
| case_87 | PASS | commit_last | $65 / $130 | 0 | 0 | 11 | All checks passed. |
| case_88 | PASS | general | $149 / $166 | 1 | 2 | 15 | All checks passed. |
| case_89 | PASS | ab_report | $150 / $150 | 0 | 1 | 10 | All checks passed. |
| case_90 | PASS | breakdown | $125 / $125 | 0 | 0 | 12 | All checks passed. |
| case_91 | PASS | test_slot | $147 / $174 | 1 | 2 | 15 | All checks passed. |
| case_93 | PASS | general | $155 / $155 | 1 | 2 | 12 | All checks passed. |
| case_94 | PASS | breakdown | $150 / $150 | 0 | 0 | 11 | All checks passed. |
| case_99 | PASS | peer_benchmark | $145 / $145 | 0 | 0 | 11 | All checks passed. |
| case_100 | PASS | split_two_markets | $160 / $160 | 1 | 2 | 18 | All checks passed. |
| case_101 | PASS | general | $135 / $135 | 0 | 1 | 11 | All checks passed. |
| case_102 | PASS | commit_last | $130 / $130 | 0 | 0 | 11 | All checks passed. |
| case_103 | PASS | general | $108 / $130 | 0 | 2 | 11 | All checks passed. |
| case_106 | PASS | engagement_target | $150 / $150 | 0 | 2 | 14 | All checks passed. |
| case_107 | PASS | general | $160 / $160 | 0 | 2 | 15 | All checks passed. |
| case_109 | PASS | revise_after_launch | $67 / $135 | 1 | 2 | 11 | All checks passed. |
| case_111 | PASS | creative_earns | $130 / $130 | 0 | 1 | 10 | All checks passed. |
| case_112 | PASS | ab_credit_edit | $120 / $120 | 0 | 1 | 11 | All checks passed. |
| case_113 | PASS | test_slot | $109 / $174 | 1 | 2 | 15 | All checks passed. |
| case_114 | PASS | commit_last | $160 / $160 | 0 | 0 | 11 | All checks passed. |
| case_115 | PASS | additional_spend | $125 / $125 | 0 | 0 | 13 | All checks passed. |
| case_116 | PASS | creative_earns | $150 / $150 | 0 | 1 | 11 | All checks passed. |
| case_117 | PASS | breakdown | $135 / $135 | 0 | 0 | 16 | All checks passed. |
| case_118 | PASS | commit_last | $77 / $155 | 0 | 0 | 12 | All checks passed. |
| case_119 | PASS | revise_after_launch | $65 / $130 | 1 | 2 | 12 | All checks passed. |
| case_121 | PASS | test_slot | $122 / $184 | 1 | 1 | 14 | All checks passed. |
| case_122 | PASS | test_slot | $139 / $176 | 1 | 1 | 15 | All checks passed. |
| case_123 | PASS | ab_credit_edit | $135 / $135 | 0 | 1 | 13 | All checks passed. |
| case_124 | PASS | revise_after_launch | $72 / $145 | 1 | 2 | 11 | All checks passed. |
| case_126 | PASS | general | $145 / $145 | 1 | 2 | 14 | All checks passed. |
| case_127 | PASS | general | $145 / $145 | 1 | 2 | 14 | All checks passed. |
| case_128 | PASS | ab_report | $125 / $125 | 0 | 1 | 11 | All checks passed. |
| case_129 | PASS | commit_last | $70 / $140 | 0 | 2 | 11 | All checks passed. |
| case_131 | PASS | engagement_target | $125 / $125 | 0 | 2 | 10 | All checks passed. |
| case_132 | PASS | placement_review | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_133 | PASS | peer_benchmark | $130 / $130 | 0 | 0 | 12 | All checks passed. |
| case_134 | PASS | ab_credit_edit | $135 / $135 | 0 | 2 | 11 | All checks passed. |
| case_135 | PASS | where_next | $135 / $135 | 0 | 0 | 11 | All checks passed. |
| case_138 | PASS | general | $135 / $181 | 1 | 2 | 14 | All checks passed. |
| case_139 | PASS | commit_last | $80 / $160 | 0 | 0 | 11 | All checks passed. |
| case_140 | PASS | peer_benchmark | $145 / $145 | 0 | 0 | 11 | All checks passed. |
| case_141 | PASS | creative_earns | $135 / $135 | 0 | 1 | 10 | All checks passed. |
| case_142 | PASS | peer_benchmark | $160 / $160 | 0 | 0 | 10 | All checks passed. |
| case_143 | PASS | next_week_budget | $145 / $145 | 1 | 2 | 14 | All checks passed. |
| case_145 | PASS | reservations | $125 / $125 | 0 | 0 | 12 | All checks passed. |
| case_147 | PASS | creative_earns | $130 / $130 | 0 | 2 | 10 | All checks passed. |
| case_148 | PASS | additional_spend | $60 / $120 | 0 | 1 | 12 | All checks passed. |
| case_149 | PASS | commit_last | $120 / $120 | 0 | 0 | 11 | All checks passed. |
| case_150 | PASS | deck_credits | $97 / $125 | 0 | 2 | 17 | All checks passed. |
| case_151 | PASS | creative_earns | $155 / $155 | 0 | 1 | 11 | All checks passed. |
| case_152 | PASS | peer_benchmark | $150 / $150 | 0 | 0 | 12 | All checks passed. |
| case_153 | PASS | test_slot | $153 / $196 | 1 | 2 | 16 | All checks passed. |
| case_155 | PASS | where_next | $155 / $155 | 0 | 0 | 10 | All checks passed. |
| case_156 | PASS | deck_credits | $97 / $125 | 0 | 2 | 16 | All checks passed. |
| case_157 | PASS | placement_review | $130 / $130 | 0 | 2 | 11 | All checks passed. |
| case_158 | PASS | one_more_block | $155 / $155 | 0 | 2 | 13 | All checks passed. |
| case_160 | PASS | engagement_target | $135 / $135 | 0 | 2 | 14 | All checks passed. |
| case_161 | PASS | general | $125 / $125 | 1 | 2 | 13 | All checks passed. |
| case_162 | PASS | general | $155 / $155 | 0 | 1 | 13 | All checks passed. |
| case_164 | PASS | general | $120 / $120 | 0 | 1 | 10 | All checks passed. |
| case_165 | PASS | next_week_budget | $125 / $125 | 1 | 1 | 15 | All checks passed. |
| case_166 | PASS | ab_credit_edit | $145 / $145 | 0 | 2 | 12 | All checks passed. |
| case_168 | PASS | revise_after_launch | $72 / $145 | 1 | 2 | 13 | All checks passed. |
| case_169 | PASS | breakdown | $120 / $120 | 0 | 1 | 15 | All checks passed. |
| case_170 | PASS | engagement_target | $140 / $140 | 0 | 1 | 10 | All checks passed. |
| case_171 | PASS | placement_review | $145 / $145 | 0 | 1 | 10 | All checks passed. |
| case_172 | PASS | revise_after_launch | $77 / $155 | 1 | 2 | 11 | All checks passed. |
| case_173 | PASS | breakdown | $145 / $145 | 0 | 0 | 11 | All checks passed. |
| case_175 | PASS | breakdown | $130 / $130 | 0 | 0 | 11 | All checks passed. |
| case_176 | PASS | engagement_target | $160 / $160 | 0 | 2 | 13 | All checks passed. |
| case_177 | PASS | commit_last | $125 / $125 | 0 | 0 | 11 | All checks passed. |
| case_178 | PASS | breakdown | $120 / $120 | 0 | 2 | 15 | All checks passed. |
| case_179 | PASS | creative_earns | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_180 | PASS | creative_earns | $125 / $125 | 0 | 1 | 11 | All checks passed. |
| case_182 | PASS | test_slot | $133 / $196 | 1 | 1 | 14 | All checks passed. |
| case_183 | PASS | breakdown | $125 / $125 | 0 | 0 | 14 | All checks passed. |
| case_184 | PASS | ab_credit_edit | $155 / $155 | 0 | 1 | 11 | All checks passed. |
| case_188 | PASS | general | $118 / $150 | 0 | 1 | 11 | All checks passed. |
| case_189 | PASS | general | $130 / $130 | 0 | 0 | 9 | All checks passed. |
| case_190 | PASS | engagement_target | $135 / $135 | 0 | 2 | 17 | All checks passed. |
| case_191 | PASS | additional_spend | $75 / $150 | 0 | 0 | 14 | All checks passed. |
| case_192 | PASS | general | $150 / $150 | 1 | 2 | 13 | All checks passed. |
| case_193 | PASS | engagement_target | $135 / $135 | 0 | 1 | 11 | All checks passed. |
| case_195 | PASS | split_two_markets | $150 / $160 | 1 | 2 | 17 | All checks passed. |
| case_196 | PASS | ab_report | $160 / $160 | 0 | 1 | 12 | All checks passed. |
| case_197 | PASS | reservations | $142 / $155 | 0 | 0 | 11 | All checks passed. |
| case_198 | PASS | peer_benchmark | $160 / $160 | 0 | 0 | 11 | All checks passed. |
| case_199 | PASS | where_next | $125 / $125 | 0 | 0 | 11 | All checks passed. |
| case_200 | PASS | ab_report | $160 / $160 | 0 | 2 | 11 | All checks passed. |
| case_201 | PASS | deck_credits | $115 / $160 | 0 | 2 | 16 | All checks passed. |
| case_202 | PASS | where_next | $125 / $125 | 0 | 0 | 10 | All checks passed. |
| case_205 | PASS | split_two_markets | $140 / $140 | 1 | 2 | 18 | All checks passed. |
| case_207 | PASS | next_week_budget | $105 / $120 | 1 | 1 | 15 | All checks passed. |
| case_208 | PASS | breakdown | $145 / $145 | 0 | 2 | 16 | All checks passed. |
| case_209 | PASS | general | $130 / $130 | 0 | 0 | 9 | All checks passed. |
| case_210 | PASS | revise_after_launch | $62 / $125 | 0 | 1 | 11 | All checks passed. |
| case_211 | PASS | breakdown | $125 / $125 | 0 | 0 | 15 | All checks passed. |
| case_212 | PASS | deck_credits | $112 / $155 | 0 | 2 | 18 | All checks passed. |
| case_213 | PASS | breakdown | $135 / $135 | 0 | 0 | 11 | All checks passed. |
| case_214 | PASS | breakdown | $120 / $120 | 0 | 0 | 12 | All checks passed. |
| case_215 | PASS | breakdown | $160 / $160 | 0 | 1 | 10 | All checks passed. |
| case_216 | PASS | general | $160 / $160 | 1 | 1 | 13 | All checks passed. |
| case_217 | PASS | peer_benchmark | $120 / $120 | 0 | 0 | 9 | All checks passed. |
| case_218 | PASS | creative_earns | $160 / $160 | 0 | 1 | 11 | All checks passed. |
| case_219 | PASS | two_blocks | $130 / $130 | 1 | 2 | 14 | All checks passed. |
| case_221 | PASS | next_week_budget | $115 / $130 | 1 | 2 | 14 | All checks passed. |
| case_222 | PASS | ab_report | $125 / $125 | 0 | 2 | 11 | All checks passed. |
| case_224 | PASS | split_two_markets | $120 / $130 | 1 | 2 | 17 | All checks passed. |
| case_225 | PASS | commit_last | $75 / $150 | 0 | 0 | 12 | All checks passed. |
| case_226 | PASS | creative_earns | $155 / $155 | 0 | 2 | 11 | All checks passed. |
| case_227 | PASS | commit_last | $77 / $155 | 0 | 0 | 10 | All checks passed. |
| case_228 | PASS | general | $145 / $145 | 1 | 2 | 15 | All checks passed. |
| case_229 | PASS | engagement_target | $135 / $135 | 0 | 1 | 11 | All checks passed. |
| case_231 | PASS | creative_earns | $140 / $140 | 0 | 1 | 10 | All checks passed. |
| case_232 | PASS | revise_after_launch | $67 / $135 | 0 | 1 | 11 | All checks passed. |
| case_233 | PASS | test_slot | $171 / $215 | 1 | 2 | 14 | All checks passed. |
| case_234 | PASS | breakdown | $145 / $145 | 0 | 0 | 15 | All checks passed. |
| case_235 | PASS | revise_after_launch | $65 / $130 | 0 | 1 | 11 | All checks passed. |
| case_236 | PASS | general | $105 / $130 | 1 | 2 | 14 | All checks passed. |
| case_237 | PASS | general | $135 / $135 | 0 | 0 | 12 | All checks passed. |
| case_238 | PASS | commit_last | $130 / $130 | 0 | 0 | 10 | All checks passed. |
| case_240 | PASS | peer_benchmark | $125 / $125 | 0 | 1 | 12 | All checks passed. |
| case_241 | PASS | general | $140 / $140 | 1 | 2 | 11 | All checks passed. |
| case_242 | PASS | placement_review | $130 / $130 | 0 | 1 | 10 | All checks passed. |
| case_243 | PASS | creative_earns | $155 / $155 | 0 | 1 | 12 | All checks passed. |
| case_244 | PASS | ab_credit_edit | $140 / $140 | 0 | 2 | 12 | All checks passed. |
| case_245 | PASS | reservations | $150 / $150 | 0 | 2 | 11 | All checks passed. |
| case_246 | PASS | general | $125 / $125 | 1 | 1 | 14 | All checks passed. |
| case_247 | PASS | reservations | $107 / $120 | 0 | 0 | 11 | All checks passed. |
| case_249 | PASS | general | $130 / $130 | 1 | 2 | 15 | All checks passed. |
| case_250 | PASS | ab_credit_edit | $130 / $130 | 0 | 2 | 12 | All checks passed. |
| case_251 | PASS | ab_report | $160 / $160 | 0 | 1 | 10 | All checks passed. |
| case_253 | PASS | commit_last | $145 / $145 | 0 | 0 | 12 | All checks passed. |
| case_254 | PASS | commit_last | $80 / $160 | 0 | 0 | 10 | All checks passed. |
| case_255 | PASS | breakdown | $135 / $135 | 0 | 0 | 11 | All checks passed. |
| case_256 | PASS | deck_credits | $95 / $120 | 0 | 1 | 15 | All checks passed. |
| case_257 | PASS | placement_review | $140 / $140 | 0 | 1 | 13 | All checks passed. |
| case_258 | PASS | deck_credits | $105 / $140 | 0 | 1 | 15 | All checks passed. |
| case_260 | PASS | revise_after_launch | $60 / $120 | 0 | 1 | 12 | All checks passed. |
| case_261 | PASS | deck_credits | $95 / $120 | 0 | 1 | 15 | All checks passed. |
| case_263 | PASS | revise_after_launch | $67 / $135 | 0 | 1 | 11 | All checks passed. |
| case_264 | PASS | next_week_budget | $140 / $140 | 1 | 1 | 14 | All checks passed. |
| case_265 | PASS | deck_credits | $110 / $150 | 0 | 2 | 17 | All checks passed. |
| case_266 | PASS | deck_credits | $100 / $130 | 0 | 2 | 16 | All checks passed. |
| case_267 | PASS | placement_review | $120 / $120 | 0 | 2 | 12 | All checks passed. |
| case_268 | PASS | general | $130 / $130 | 1 | 2 | 14 | All checks passed. |
| case_270 | PASS | breakdown | $135 / $135 | 0 | 0 | 15 | All checks passed. |
| case_272 | PASS | where_next | $125 / $125 | 0 | 0 | 11 | All checks passed. |
| case_273 | PASS | peer_benchmark | $125 / $125 | 0 | 0 | 11 | All checks passed. |
| case_274 | PASS | peer_benchmark | $120 / $120 | 0 | 0 | 12 | All checks passed. |
| case_275 | PASS | general | $130 / $155 | 0 | 2 | 11 | All checks passed. |
| case_276 | PASS | placement_review | $120 / $120 | 0 | 2 | 12 | All checks passed. |
| case_277 | PASS | peer_benchmark | $130 / $130 | 0 | 0 | 10 | All checks passed. |
| case_281 | PASS | revise_after_launch | $62 / $125 | 1 | 2 | 11 | All checks passed. |
| case_282 | PASS | reservations | $150 / $150 | 0 | 2 | 12 | All checks passed. |
| case_283 | PASS | engagement_target | $160 / $160 | 0 | 2 | 12 | All checks passed. |
| case_285 | PASS | peer_benchmark | $155 / $155 | 0 | 0 | 11 | All checks passed. |
| case_287 | PASS | peer_benchmark | $150 / $150 | 0 | 0 | 12 | All checks passed. |
| case_288 | PASS | peer_benchmark | $145 / $145 | 0 | 2 | 13 | All checks passed. |
| case_289 | PASS | breakdown | $125 / $125 | 0 | 2 | 18 | All checks passed. |
| case_290 | PASS | additional_spend | $80 / $160 | 0 | 0 | 14 | All checks passed. |
| case_291 | PASS | reservations | $160 / $160 | 0 | 1 | 11 | All checks passed. |
| case_293 | PASS | general | $120 / $120 | 0 | 0 | 13 | All checks passed. |
| case_294 | PASS | ab_credit_edit | $145 / $145 | 0 | 2 | 13 | All checks passed. |
| case_295 | PASS | breakdown | $120 / $120 | 0 | 0 | 11 | All checks passed. |
| case_296 | PASS | one_more_block | $155 / $155 | 0 | 1 | 10 | All checks passed. |
| case_297 | PASS | breakdown | $160 / $160 | 0 | 0 | 16 | All checks passed. |
| case_298 | PASS | commit_last | $75 / $150 | 0 | 0 | 10 | All checks passed. |
| case_299 | PASS | creative_earns | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_300 | PASS | engagement_target | $140 / $140 | 0 | 2 | 13 | All checks passed. |
| case_302 | PASS | ab_report | $150 / $150 | 0 | 2 | 11 | All checks passed. |
| case_303 | PASS | general | $150 / $150 | 0 | 1 | 12 | All checks passed. |
| case_304 | PASS | placement_review | $155 / $155 | 0 | 1 | 11 | All checks passed. |
| case_305 | PASS | general | $120 / $120 | 1 | 2 | 12 | All checks passed. |
| case_306 | PASS | peer_benchmark | $140 / $140 | 0 | 0 | 11 | All checks passed. |
| case_307 | PASS | reservations | $151 / $160 | 0 | 1 | 12 | All checks passed. |
| case_308 | PASS | reservations | $112 / $120 | 0 | 1 | 11 | All checks passed. |
| case_309 | PASS | creative_earns | $155 / $155 | 0 | 1 | 10 | All checks passed. |
| case_311 | PASS | commit_last | $60 / $120 | 0 | 0 | 10 | All checks passed. |
| case_312 | PASS | additional_spend | $145 / $145 | 0 | 0 | 11 | All checks passed. |
| case_313 | PASS | split_two_markets | $160 / $160 | 1 | 2 | 17 | All checks passed. |
| case_314 | PASS | peer_benchmark | $130 / $130 | 0 | 0 | 12 | All checks passed. |
| case_315 | PASS | commit_last | $150 / $150 | 0 | 0 | 11 | All checks passed. |
| case_316 | PASS | breakdown | $140 / $140 | 0 | 2 | 15 | All checks passed. |
| case_317 | PASS | ab_credit_edit | $145 / $145 | 0 | 2 | 10 | All checks passed. |
| case_318 | PASS | ab_credit_edit | $155 / $155 | 0 | 1 | 13 | All checks passed. |
| case_319 | PASS | split_two_markets | $155 / $155 | 1 | 2 | 17 | All checks passed. |
| case_320 | PASS | split_two_markets | $140 / $150 | 1 | 2 | 17 | All checks passed. |
| case_322 | PASS | creative_earns | $135 / $135 | 0 | 2 | 11 | All checks passed. |
| case_323 | PASS | general | $120 / $120 | 0 | 1 | 10 | All checks passed. |
| case_325 | PASS | peer_benchmark | $120 / $120 | 0 | 1 | 13 | All checks passed. |
| case_326 | PASS | placement_review | $135 / $135 | 0 | 2 | 14 | All checks passed. |
| case_327 | PASS | commit_last | $60 / $120 | 0 | 0 | 10 | All checks passed. |
| case_328 | PASS | split_two_markets | $150 / $150 | 1 | 2 | 16 | All checks passed. |
| case_329 | PASS | where_next | $150 / $150 | 0 | 0 | 11 | All checks passed. |
| case_330 | PASS | deck_credits | $102 / $135 | 0 | 2 | 17 | All checks passed. |
| case_331 | PASS | engagement_target | $120 / $120 | 0 | 2 | 12 | All checks passed. |
| case_332 | PASS | next_week_budget | $105 / $120 | 1 | 2 | 16 | All checks passed. |
| case_333 | PASS | next_week_budget | $135 / $150 | 1 | 2 | 16 | All checks passed. |
| case_334 | PASS | deck_credits | $102 / $135 | 0 | 1 | 16 | All checks passed. |
| case_335 | PASS | additional_spend | $75 / $150 | 0 | 0 | 13 | All checks passed. |
| case_336 | PASS | peer_benchmark | $140 / $140 | 0 | 0 | 11 | All checks passed. |
| case_337 | PASS | ab_credit_edit | $140 / $140 | 0 | 1 | 11 | All checks passed. |
| case_339 | PASS | where_next | $125 / $125 | 0 | 0 | 11 | All checks passed. |
| case_340 | PASS | breakdown | $145 / $145 | 0 | 0 | 15 | All checks passed. |
| case_342 | PASS | breakdown | $135 / $135 | 0 | 0 | 16 | All checks passed. |
| case_343 | PASS | reservations | $160 / $160 | 0 | 1 | 11 | All checks passed. |
| case_346 | PASS | reservations | $125 / $125 | 0 | 1 | 12 | All checks passed. |
| case_347 | PASS | ab_credit_edit | $155 / $155 | 0 | 2 | 12 | All checks passed. |
| case_348 | PASS | commit_last | $150 / $150 | 0 | 0 | 10 | All checks passed. |
| case_349 | PASS | general | $140 / $140 | 0 | 2 | 11 | All checks passed. |
| case_350 | PASS | peer_benchmark | $160 / $160 | 0 | 0 | 11 | All checks passed. |
| case_351 | PASS | breakdown | $155 / $155 | 0 | 0 | 9 | All checks passed. |
| case_352 | PASS | test_slot | $144 / $215 | 1 | 2 | 15 | All checks passed. |
| case_353 | PASS | deck_credits | $105 / $140 | 0 | 2 | 17 | All checks passed. |
| case_354 | PASS | peer_benchmark | $130 / $130 | 0 | 0 | 10 | All checks passed. |
| case_355 | PASS | general | $130 / $130 | 0 | 1 | 13 | All checks passed. |
| case_358 | PASS | general | $130 / $130 | 0 | 1 | 10 | All checks passed. |
| case_359 | PASS | engagement_target | $150 / $150 | 0 | 2 | 14 | All checks passed. |
| case_360 | PASS | creative_earns | $145 / $145 | 0 | 1 | 10 | All checks passed. |
| case_361 | PASS | creative_earns | $120 / $120 | 0 | 1 | 10 | All checks passed. |
| case_362 | PASS | breakdown | $155 / $155 | 0 | 0 | 10 | All checks passed. |
| case_364 | PASS | peer_benchmark | $155 / $155 | 0 | 0 | 13 | All checks passed. |
| case_365 | PASS | additional_spend | $160 / $160 | 0 | 0 | 12 | All checks passed. |
| case_366 | PASS | revise_after_launch | $72 / $145 | 0 | 1 | 13 | All checks passed. |
| case_367 | PASS | additional_spend | $65 / $130 | 0 | 0 | 14 | All checks passed. |
| case_370 | PASS | additional_spend | $80 / $160 | 0 | 0 | 13 | All checks passed. |
| case_371 | PASS | engagement_target | $155 / $155 | 0 | 1 | 12 | All checks passed. |
| case_372 | PASS | breakdown | $150 / $150 | 0 | 0 | 10 | All checks passed. |
| case_374 | PASS | test_slot | $170 / $207 | 1 | 2 | 17 | All checks passed. |
| case_375 | PASS | next_week_budget | $130 / $145 | 1 | 2 | 16 | All checks passed. |
| case_376 | PASS | general | $140 / $140 | 1 | 1 | 15 | All checks passed. |
| case_377 | PASS | engagement_target | $130 / $130 | 0 | 2 | 13 | All checks passed. |
| case_378 | PASS | ab_credit_edit | $135 / $135 | 0 | 1 | 12 | All checks passed. |
| case_379 | PASS | general | $125 / $125 | 1 | 2 | 12 | All checks passed. |
| case_380 | PASS | general | $135 / $135 | 0 | 1 | 10 | All checks passed. |
| case_382 | PASS | general | $140 / $140 | 0 | 0 | 10 | All checks passed. |
| case_383 | PASS | next_week_budget | $120 / $120 | 1 | 2 | 14 | All checks passed. |
| case_384 | PASS | engagement_target | $125 / $125 | 0 | 2 | 12 | All checks passed. |
| case_385 | PASS | additional_spend | $65 / $130 | 0 | 0 | 14 | All checks passed. |
| case_386 | PASS | next_week_budget | $140 / $140 | 1 | 2 | 16 | All checks passed. |
| case_387 | PASS | breakdown | $160 / $160 | 0 | 0 | 11 | All checks passed. |
| case_388 | PASS | general | $120 / $120 | 1 | 2 | 20 | All checks passed. |
| case_389 | PASS | general | $130 / $130 | 0 | 0 | 10 | All checks passed. |
| case_390 | PASS | commit_last | $75 / $150 | 0 | 0 | 10 | All checks passed. |
| case_391 | PASS | general | $160 / $160 | 1 | 2 | 13 | All checks passed. |
| case_392 | PASS | next_week_budget | $125 / $140 | 1 | 2 | 14 | All checks passed. |
| case_393 | PASS | ab_credit_edit | $120 / $120 | 0 | 1 | 13 | All checks passed. |
| case_394 | PASS | general | $130 / $130 | 1 | 2 | 14 | All checks passed. |
| case_395 | PASS | creative_earns | $120 / $120 | 0 | 2 | 10 | All checks passed. |
| case_396 | PASS | deck_credits | $95 / $120 | 0 | 2 | 17 | All checks passed. |
| case_397 | PASS | general | $160 / $160 | 1 | 1 | 12 | All checks passed. |
| case_398 | PASS | additional_spend | $125 / $125 | 0 | 1 | 17 | All checks passed. |
| case_399 | PASS | ab_report | $155 / $155 | 0 | 2 | 12 | All checks passed. |
| case_400 | PASS | additional_spend | $120 / $120 | 0 | 1 | 15 | All checks passed. |
| case_401 | PASS | next_week_budget | $120 / $120 | 1 | 2 | 16 | All checks passed. |
| case_402 | PASS | split_two_markets | $135 / $145 | 1 | 2 | 17 | All checks passed. |
| case_404 | PASS | split_two_markets | $145 / $145 | 1 | 2 | 16 | All checks passed. |
| case_406 | PASS | revise_after_launch | $72 / $145 | 0 | 1 | 11 | All checks passed. |
| case_407 | PASS | placement_review | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_408 | PASS | creative_earns | $145 / $145 | 0 | 1 | 10 | All checks passed. |
| case_409 | PASS | general | $120 / $120 | 1 | 2 | 14 | All checks passed. |
| case_411 | PASS | ab_credit_edit | $120 / $120 | 0 | 1 | 12 | All checks passed. |
| case_412 | PASS | two_blocks | $130 / $130 | 1 | 1 | 13 | All checks passed. |
| case_413 | PASS | peer_benchmark | $160 / $160 | 0 | 0 | 12 | All checks passed. |
| case_414 | PASS | test_slot | $143 / $184 | 1 | 2 | 15 | All checks passed. |
| case_415 | PASS | ab_report | $145 / $145 | 0 | 1 | 11 | All checks passed. |
| case_416 | PASS | next_week_budget | $125 / $140 | 1 | 2 | 16 | All checks passed. |
| case_417 | PASS | creative_earns | $140 / $140 | 0 | 1 | 10 | All checks passed. |
| case_418 | PASS | commit_last | $150 / $150 | 0 | 0 | 12 | All checks passed. |
| case_419 | PASS | deck_credits | $95 / $120 | 0 | 2 | 17 | All checks passed. |
| case_421 | PASS | commit_last | $140 / $140 | 0 | 2 | 11 | All checks passed. |
| case_422 | PASS | commit_last | $120 / $120 | 0 | 0 | 10 | All checks passed. |
| case_423 | PASS | additional_spend | $70 / $140 | 0 | 0 | 11 | All checks passed. |
| case_424 | PASS | ab_credit_edit | $120 / $120 | 0 | 1 | 13 | All checks passed. |
| case_425 | PASS | peer_benchmark | $130 / $130 | 0 | 0 | 12 | All checks passed. |
| case_426 | PASS | general | $135 / $181 | 1 | 2 | 15 | All checks passed. |
| case_427 | PASS | ab_credit_edit | $125 / $125 | 0 | 1 | 13 | All checks passed. |
| case_429 | PASS | general | $0 / $140 | 0 | 0 | 9 | All checks passed. |
| case_430 | PASS | deck_credits | $107 / $145 | 0 | 2 | 17 | All checks passed. |
| case_431 | PASS | general | $140 / $140 | 0 | 0 | 10 | All checks passed. |
| case_432 | PASS | revise_after_launch | $67 / $135 | 0 | 1 | 11 | All checks passed. |
| case_433 | PASS | general | $110 / $140 | 1 | 2 | 8 | All checks passed. |
| case_434 | PASS | breakdown | $140 / $140 | 0 | 0 | 11 | All checks passed. |
| case_435 | PASS | general | $160 / $160 | 1 | 2 | 16 | All checks passed. |
| case_436 | PASS | additional_spend | $72 / $145 | 0 | 0 | 12 | All checks passed. |
| case_437 | PASS | ab_report | $160 / $160 | 0 | 1 | 11 | All checks passed. |
| case_438 | PASS | ab_credit_edit | $135 / $135 | 0 | 1 | 11 | All checks passed. |
| case_440 | PASS | reservations | $138 / $145 | 0 | 0 | 12 | All checks passed. |
| case_441 | PASS | deck_credits | $95 / $120 | 0 | 1 | 15 | All checks passed. |
| case_442 | PASS | general | $120 / $120 | 0 | 0 | 13 | All checks passed. |
| case_443 | PASS | additional_spend | $140 / $140 | 0 | 0 | 13 | All checks passed. |
| case_444 | PASS | deck_credits | $95 / $120 | 0 | 2 | 17 | All checks passed. |
| case_446 | PASS | test_slot | $122 / $176 | 1 | 2 | 18 | All checks passed. |
| case_447 | PASS | breakdown | $120 / $120 | 0 | 0 | 9 | All checks passed. |
| case_448 | PASS | peer_benchmark | $130 / $130 | 0 | 0 | 10 | All checks passed. |
| case_449 | PASS | general | $125 / $125 | 1 | 2 | 13 | All checks passed. |
| case_450 | PASS | breakdown | $160 / $160 | 0 | 0 | 16 | All checks passed. |
| case_451 | PASS | placement_review | $125 / $125 | 0 | 2 | 11 | All checks passed. |
| case_452 | PASS | placement_review | $150 / $150 | 0 | 1 | 11 | All checks passed. |
| case_453 | PASS | creative_earns | $130 / $130 | 0 | 2 | 10 | All checks passed. |
| case_454 | PASS | general | $155 / $155 | 1 | 2 | 14 | All checks passed. |
| case_455 | PASS | general | $120 / $120 | 1 | 2 | 14 | All checks passed. |
| case_456 | PASS | general | $160 / $160 | 1 | 2 | 12 | All checks passed. |
| case_457 | PASS | general | $0 / $150 | 0 | 1 | 13 | All checks passed. |
| case_458 | PASS | ab_report | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_459 | PASS | general | $110 / $140 | 1 | 2 | 10 | All checks passed. |
| case_460 | PASS | breakdown | $155 / $155 | 0 | 0 | 16 | All checks passed. |
| case_461 | PASS | creative_earns | $130 / $130 | 0 | 2 | 12 | All checks passed. |
| case_462 | PASS | additional_spend | $62 / $125 | 0 | 0 | 11 | All checks passed. |
| case_463 | PASS | deck_credits | $97 / $125 | 0 | 2 | 17 | All checks passed. |
| case_464 | PASS | breakdown | $125 / $125 | 0 | 0 | 10 | All checks passed. |
| case_465 | PASS | split_two_markets | $145 / $155 | 1 | 2 | 17 | All checks passed. |
| case_466 | PASS | creative_earns | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_467 | PASS | additional_spend | $130 / $130 | 0 | 0 | 12 | All checks passed. |
| case_468 | PASS | additional_spend | $155 / $155 | 0 | 0 | 13 | All checks passed. |
| case_469 | PASS | peer_benchmark | $155 / $155 | 0 | 0 | 12 | All checks passed. |
| case_470 | PASS | reservations | $0 / $135 | 0 | 2 | 11 | All checks passed. |
| case_471 | PASS | ab_report | $150 / $150 | 0 | 1 | 10 | All checks passed. |
| case_472 | PASS | deck_credits | $97 / $125 | 0 | 1 | 15 | All checks passed. |
| case_473 | PASS | additional_spend | $77 / $155 | 0 | 0 | 13 | All checks passed. |
| case_474 | PASS | ab_report | $155 / $155 | 0 | 1 | 10 | All checks passed. |
| case_477 | PASS | reservations | $116 / $130 | 0 | 0 | 11 | All checks passed. |
| case_479 | PASS | ab_report | $150 / $150 | 0 | 1 | 11 | All checks passed. |
| case_480 | PASS | additional_spend | $135 / $135 | 0 | 0 | 11 | All checks passed. |
| case_481 | PASS | creative_earns | $140 / $140 | 0 | 1 | 11 | All checks passed. |
| case_482 | PASS | revise_after_launch | $67 / $135 | 1 | 2 | 11 | All checks passed. |
| case_483 | PASS | peer_benchmark | $145 / $145 | 0 | 0 | 11 | All checks passed. |
| case_484 | PASS | breakdown | $140 / $140 | 0 | 0 | 10 | All checks passed. |
| case_485 | PASS | peer_benchmark | $120 / $120 | 0 | 1 | 13 | All checks passed. |
| case_486 | PASS | ab_credit_edit | $140 / $140 | 0 | 2 | 11 | All checks passed. |
| case_487 | PASS | commit_last | $60 / $120 | 0 | 0 | 12 | All checks passed. |
| case_488 | PASS | additional_spend | $155 / $155 | 0 | 0 | 13 | All checks passed. |
| case_490 | PASS | test_slot | $163 / $204 | 1 | 2 | 18 | All checks passed. |
| case_491 | PASS | breakdown | $120 / $120 | 0 | 0 | 12 | All checks passed. |
| case_492 | PASS | additional_spend | $77 / $155 | 0 | 0 | 13 | All checks passed. |
| case_494 | PASS | engagement_target | $125 / $125 | 0 | 2 | 13 | All checks passed. |
| case_495 | PASS | next_week_budget | $120 / $120 | 1 | 2 | 13 | All checks passed. |
| case_497 | PASS | creative_earns | $145 / $145 | 0 | 1 | 10 | All checks passed. |
| case_498 | PASS | commit_last | $72 / $145 | 0 | 0 | 10 | All checks passed. |
| case_499 | PASS | additional_spend | $160 / $160 | 0 | 0 | 13 | All checks passed. |
| case_500 | PASS | next_week_budget | $130 / $130 | 1 | 2 | 14 | All checks passed. |
| case_501 | PASS | ab_credit_edit | $140 / $140 | 0 | 2 | 14 | All checks passed. |
| case_502 | PASS | peer_benchmark | $120 / $120 | 0 | 0 | 11 | All checks passed. |
| case_503 | PASS | ab_credit_edit | $125 / $125 | 0 | 2 | 12 | All checks passed. |
| case_505 | PASS | deck_credits | $110 / $150 | 0 | 2 | 17 | All checks passed. |
| case_507 | PASS | creative_earns | $155 / $155 | 0 | 1 | 10 | All checks passed. |
| case_510 | PASS | creative_earns | $120 / $120 | 0 | 2 | 10 | All checks passed. |
| case_512 | PASS | deck_credits | $97 / $125 | 0 | 1 | 15 | All checks passed. |
| case_513 | PASS | general | $0 / $135 | 0 | 2 | 10 | All checks passed. |
| case_514 | PASS | additional_spend | $62 / $125 | 0 | 0 | 14 | All checks passed. |
| case_515 | PASS | next_week_budget | $150 / $150 | 1 | 2 | 15 | All checks passed. |
| case_516 | PASS | placement_review | $125 / $125 | 0 | 1 | 9 | All checks passed. |
| case_517 | PASS | peer_benchmark | $150 / $150 | 0 | 0 | 13 | All checks passed. |
| case_518 | PASS | reservations | $160 / $160 | 0 | 1 | 12 | All checks passed. |
| case_519 | PASS | breakdown | $140 / $140 | 0 | 2 | 13 | All checks passed. |
| case_520 | PASS | reservations | $123 / $130 | 0 | 0 | 11 | All checks passed. |
| case_521 | PASS | creative_earns | $155 / $155 | 0 | 1 | 12 | All checks passed. |
| case_522 | PASS | commit_last | $62 / $125 | 0 | 0 | 11 | All checks passed. |
| case_523 | PASS | next_week_budget | $105 / $120 | 1 | 2 | 18 | All checks passed. |
| case_525 | PASS | revise_after_launch | $70 / $140 | 0 | 1 | 11 | All checks passed. |
| case_526 | PASS | deck_credits | $100 / $130 | 0 | 2 | 16 | All checks passed. |
| case_528 | PASS | ab_report | $130 / $130 | 0 | 1 | 10 | All checks passed. |
| case_529 | PASS | deck_credits | $97 / $125 | 0 | 1 | 15 | All checks passed. |
| case_531 | PASS | ab_credit_edit | $140 / $140 | 0 | 1 | 13 | All checks passed. |
| case_532 | PASS | one_more_block | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_533 | PASS | split_two_markets | $150 / $160 | 1 | 1 | 16 | All checks passed. |
| case_534 | PASS | peer_benchmark | $120 / $120 | 0 | 0 | 11 | All checks passed. |
| case_535 | PASS | commit_last | $140 / $140 | 0 | 0 | 11 | All checks passed. |
| case_536 | PASS | general | $140 / $140 | 1 | 2 | 14 | All checks passed. |
| case_537 | PASS | deck_credits | $100 / $130 | 0 | 1 | 16 | All checks passed. |
| case_538 | PASS | breakdown | $135 / $135 | 0 | 0 | 15 | All checks passed. |
| case_539 | PASS | ab_credit_edit | $120 / $120 | 0 | 2 | 12 | All checks passed. |
| case_541 | PASS | general | $130 / $130 | 0 | 2 | 15 | All checks passed. |
| case_542 | PASS | creative_earns | $140 / $140 | 0 | 1 | 10 | All checks passed. |
| case_543 | PASS | breakdown | $120 / $120 | 0 | 0 | 11 | All checks passed. |
| case_544 | PASS | additional_spend | $150 / $150 | 0 | 0 | 13 | All checks passed. |
| case_545 | PASS | commit_last | $65 / $130 | 0 | 0 | 11 | All checks passed. |
| case_546 | PASS | deck_credits | $107 / $145 | 0 | 1 | 18 | All checks passed. |
| case_547 | PASS | breakdown | $155 / $155 | 0 | 0 | 15 | All checks passed. |
| case_548 | PASS | where_next | $145 / $145 | 0 | 0 | 11 | All checks passed. |
| case_550 | PASS | ab_report | $125 / $125 | 0 | 1 | 12 | All checks passed. |
| case_551 | PASS | creative_earns | $125 / $125 | 0 | 1 | 11 | All checks passed. |
| case_552 | PASS | deck_credits | $105 / $140 | 0 | 2 | 18 | All checks passed. |
| case_553 | PASS | creative_earns | $130 / $130 | 0 | 1 | 11 | All checks passed. |
| case_554 | PASS | where_next | $145 / $145 | 0 | 0 | 10 | All checks passed. |
| case_555 | PASS | commit_last | $70 / $140 | 0 | 0 | 11 | All checks passed. |
| case_556 | PASS | deck_credits | $107 / $145 | 0 | 2 | 16 | All checks passed. |
| case_557 | PASS | additional_spend | $62 / $125 | 0 | 0 | 11 | All checks passed. |
| case_559 | PASS | commit_last | $62 / $125 | 0 | 0 | 11 | All checks passed. |
| case_561 | PASS | ab_report | $145 / $145 | 0 | 1 | 11 | All checks passed. |
| case_562 | PASS | creative_earns | $130 / $130 | 0 | 1 | 10 | All checks passed. |
| case_565 | PASS | general | $120 / $120 | 0 | 2 | 14 | All checks passed. |
| case_567 | PASS | additional_spend | $155 / $155 | 0 | 0 | 12 | All checks passed. |
| case_568 | PASS | commit_last | $125 / $125 | 0 | 0 | 12 | All checks passed. |
| case_569 | PASS | one_more_block | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_570 | PASS | general | $130 / $130 | 1 | 2 | 15 | All checks passed. |
| case_571 | PASS | revise_after_launch | $67 / $135 | 1 | 2 | 11 | All checks passed. |
| case_572 | PASS | placement_review | $120 / $120 | 0 | 2 | 11 | All checks passed. |
| case_573 | PASS | peer_benchmark | $145 / $145 | 0 | 0 | 11 | All checks passed. |
| case_574 | PASS | additional_spend | $150 / $150 | 0 | 0 | 12 | All checks passed. |
| case_575 | PASS | deck_credits | $110 / $150 | 0 | 1 | 15 | All checks passed. |
| case_576 | PASS | additional_spend | $67 / $135 | 0 | 0 | 11 | All checks passed. |
| case_577 | PASS | creative_earns | $125 / $125 | 0 | 1 | 10 | All checks passed. |
| case_578 | PASS | revise_after_launch | $70 / $140 | 1 | 2 | 12 | All checks passed. |
| case_579 | PASS | general | $140 / $140 | 1 | 2 | 12 | All checks passed. |
| case_580 | PASS | creative_earns | $160 / $160 | 0 | 2 | 11 | All checks passed. |
| case_581 | PASS | placement_review | $145 / $145 | 0 | 1 | 10 | All checks passed. |
| case_582 | PASS | peer_benchmark | $150 / $150 | 0 | 0 | 12 | All checks passed. |
| case_584 | PASS | deck_credits | $115 / $160 | 0 | 1 | 15 | All checks passed. |
| case_585 | PASS | deck_credits | $110 / $150 | 0 | 1 | 16 | All checks passed. |
| case_586 | PASS | reservations | $139 / $155 | 0 | 1 | 14 | All checks passed. |
| case_587 | PASS | peer_benchmark | $135 / $135 | 0 | 0 | 10 | All checks passed. |
| case_588 | PASS | general | $125 / $125 | 1 | 2 | 13 | All checks passed. |
| case_589 | PASS | additional_spend | $125 / $125 | 0 | 0 | 12 | All checks passed. |
| case_590 | PASS | creative_earns | $120 / $120 | 0 | 1 | 10 | All checks passed. |
| case_591 | PASS | deck_credits | $112 / $155 | 0 | 1 | 15 | All checks passed. |
| case_592 | PASS | test_slot | $147 / $204 | 1 | 2 | 15 | All checks passed. |
| case_593 | PASS | breakdown | $130 / $130 | 0 | 0 | 10 | All checks passed. |
| case_595 | PASS | placement_review | $0 / $150 | 0 | 2 | 10 | All checks passed. |
| case_596 | PASS | general | $160 / $160 | 0 | 0 | 13 | All checks passed. |
| case_597 | PASS | commit_last | $62 / $125 | 0 | 0 | 10 | All checks passed. |
| case_598 | PASS | test_slot | $142 / $207 | 1 | 1 | 14 | All checks passed. |
| case_599 | PASS | placement_review | $135 / $135 | 0 | 2 | 10 | All checks passed. |
| case_600 | PASS | split_two_markets | $130 / $140 | 1 | 2 | 19 | All checks passed. |
| case_601 | PASS | engagement_target | $130 / $130 | 0 | 2 | 13 | All checks passed. |
| case_602 | PASS | breakdown | $120 / $120 | 0 | 0 | 12 | All checks passed. |
| case_603 | PASS | breakdown | $145 / $145 | 0 | 0 | 10 | All checks passed. |
| case_604 | PASS | where_next | $150 / $150 | 0 | 0 | 12 | All checks passed. |
| case_605 | PASS | deck_credits | $107 / $145 | 0 | 1 | 16 | All checks passed. |
| case_606 | PASS | peer_benchmark | $125 / $125 | 0 | 0 | 10 | All checks passed. |
| case_607 | PASS | peer_benchmark | $155 / $155 | 0 | 0 | 11 | All checks passed. |
| case_608 | PASS | breakdown | $145 / $145 | 0 | 1 | 14 | All checks passed. |
| case_609 | PASS | commit_last | $65 / $130 | 0 | 0 | 10 | All checks passed. |
| case_610 | PASS | placement_review | $155 / $155 | 0 | 1 | 12 | All checks passed. |
| case_611 | PASS | breakdown | $125 / $125 | 0 | 2 | 21 | All checks passed. |
| case_612 | PASS | general | $145 / $145 | 1 | 2 | 15 | All checks passed. |
| case_613 | PASS | ab_credit_edit | $145 / $145 | 0 | 2 | 11 | All checks passed. |
| case_614 | PASS | general | $116 / $135 | 0 | 2 | 12 | All checks passed. |
| case_617 | PASS | additional_spend | $125 / $125 | 0 | 0 | 13 | All checks passed. |
| case_618 | PASS | split_two_markets | $160 / $160 | 1 | 2 | 16 | All checks passed. |
| case_619 | PASS | commit_last | $80 / $160 | 0 | 0 | 11 | All checks passed. |
| case_620 | PASS | deck_credits | $105 / $140 | 0 | 1 | 19 | All checks passed. |
| case_621 | PASS | commit_last | $120 / $120 | 0 | 0 | 11 | All checks passed. |
| case_622 | PASS | additional_spend | $130 / $130 | 0 | 0 | 12 | All checks passed. |
| case_624 | PASS | breakdown | $150 / $150 | 0 | 0 | 12 | All checks passed. |
| case_625 | PASS | general | $128 / $155 | 0 | 2 | 11 | All checks passed. |
| case_626 | PASS | reservations | $160 / $160 | 0 | 1 | 11 | All checks passed. |
| case_627 | PASS | general | $130 / $130 | 1 | 2 | 14 | All checks passed. |
| case_628 | PASS | split_two_markets | $150 / $160 | 1 | 2 | 17 | All checks passed. |
| case_629 | PASS | additional_spend | $77 / $155 | 0 | 0 | 14 | All checks passed. |
| case_631 | PASS | split_two_markets | $130 / $130 | 1 | 2 | 16 | All checks passed. |
| case_632 | PASS | ab_credit_edit | $155 / $155 | 0 | 2 | 12 | All checks passed. |
| case_634 | PASS | commit_last | $155 / $155 | 0 | 0 | 12 | All checks passed. |
| case_635 | PASS | commit_last | $130 / $130 | 0 | 0 | 11 | All checks passed. |
| case_638 | PASS | general | $150 / $150 | 0 | 2 | 13 | All checks passed. |
| case_639 | PASS | general | $150 / $150 | 0 | 2 | 14 | All checks passed. |
| case_640 | PASS | general | $120 / $120 | 0 | 1 | 12 | All checks passed. |
| case_641 | PASS | general | $120 / $120 | 0 | 2 | 12 | All checks passed. |
| case_642 | PASS | general | $140 / $140 | 0 | 2 | 11 | All checks passed. |
| case_643 | PASS | general | $140 / $140 | 0 | 2 | 11 | All checks passed. |
