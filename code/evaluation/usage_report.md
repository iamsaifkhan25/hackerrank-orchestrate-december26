# Token usage and cost report

Run: full scored dataset, 500 requests from `marketing_requests.csv`, generated 2026-12-12 15:22 UTC. This is the run that wrote the submitted `output.csv`.

Provider: OpenAI (Responses API, standard tier). Prices per 1M tokens come from `config/pricing.json` (OpenAI standard (non-batch) API rates per 1M tokens, from developers.openai.com/api/docs/pricing and the GPT-5.4 mini model page, checked 2026-12-12. Update here if rates change.)

Token counts are the `usage` figures returned by the API for each call. Calls served from the local response cache are counted with the token usage recorded when they were first made, so the totals reflect what producing this output costs; the live-call column shows how many hit the API in this run.

## Totals

| Metric | Value |
| --- | --- |
| Requests in run | 500 |
| Model calls | 1537 (live in this run: 5) |
| Input tokens | 2,747,237 (of which cached: 31,488) |
| Output tokens | 1,712,753 (of which reasoning: 1,164,056) |
| Total tokens | 4,459,990 |
| Average tokens per request | 8,920 |
| Estimated total cost | $11.20 |
| Estimated cost per request | $0.0224 |
| Failed model requests (no usage returned, not counted above) | 0 |
| Requests answered with template text | 0 |

## By model

| Model | Calls | Input tokens | Cached input | Output tokens | Total tokens | Est. cost (USD) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| gpt-5.4-mini | 1469 | 2,616,542 | 31,488 | 1,677,528 | 4,294,070 | 9.49 |
| gpt-5.5 | 68 | 130,695 | 0 | 35,225 | 165,920 | 1.71 |

## By model and purpose

| Model | Purpose | Calls | Input tokens | Output tokens | Est. cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: |
| gpt-5.4-mini | creative_describe | 963 | 1,037,522 | 304,446 | 2.15 |
| gpt-5.4-mini | narrative | 500 | 1,552,533 | 1,366,341 | 7.30 |
| gpt-5.4-mini | narrative_redraft | 6 | 26,487 | 6,741 | 0.04 |
| gpt-5.5 | creative_gate | 68 | 130,695 | 35,225 | 1.71 |

Purposes: `creative_gate` checks a creative against a signed placement requirement (vision); `creative_describe` reads an ad's image or video frames (vision, shared across cases); `narrative` writes the recommendations, comparison wording and rationale for one request; `narrative_redraft` is the one rewrite asked for when that text quotes a budget figure that is not the request's (for example the brief's campaign total).
