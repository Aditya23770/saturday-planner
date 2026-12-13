# Model benchmark (Together AI, 13 Dec 2026)

A golden set of 10 requests (`app/data/golden.json`) was run through a gated preview endpoint, one layer at a time, with the other layers fixed. The endpoint is off in production.

## Reading the request (preferences layer)

| Model | Score | Typical latency | Notes |
|---|---|---|---|
| MiniMax-M3.1-Flash | 0.98 | ~1.9 s | chosen |
| GLM-5.3-Flash | 0.98 | ~1.1 s | |
| Qwen3.5-9B | 0.97 | ~9.7 s | needed contract retries |

Both misses for MiniMax and GLM were the same case (an end time lost behind a clarifying question). That was a code bug and is fixed.

## Planner

GLM-5.3-Flash scored 1.0 on 9 of 10 cases, including two trips away (Goa from Delhi, London from Mumbai) once their clarifying questions were answered. DeepSeek-V4.1-Flash, MiniMax-M3.1-Flash and GLM-5.3 tied with it on the first three cases. The one hard case, a movie for 3 people on ₹1,500 in Bangalore, came from the budget and an interest the model added on its own; the fixes are in the planner checks and the rule fallback. Benchmarking stopped there so the build could ship.

Not usable on this account: the Qwen Plus and Max models (passthrough models refused under zero data retention) and Kimi K3.1 Pro (no calls served). Together lists no GPT-OSS models.

## Writer

Not benchmarked. It stays on GLM-5.3-Flash, the model it has run on since launch.
