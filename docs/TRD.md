# TRD: Saunter

## Stack
- Python 3.12, FastAPI on a Vercel Python function (`api/index.py`, rewrite `/api/*`), static `public/` served by the CDN.
- httpx for every outbound call; Pydantic v2 contracts for every model input and output.
- LLM: any OpenAI-compatible endpoint, set by `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY`. Default is Together `zai-org/GLM-5.3-Flash` in JSON mode, with `reasoning_effort=low` (dropped once if the server rejects it).
- Streaming: NDJSON over a single POST. Each line is one event: `step`, `reply`, `prefs`, `clarify`, `weather`, `leads`, `plan`, `done` or `error`.
- No database. State lives in the browser (the last plan and last 2 turns), sent back with each follow-up.

## Request flow
```
POST /api/plan {text, ..., history[], previous_plan?, day?, occasion?}
  rate limit (per IP: RATE_LIMIT_PER_MINUTE, RATE_LIMIT_PER_DAY)
  1. understand  (LLM call 1, the router)      -> RouterOut
       safety: ok | injection | unsafe
       scope:  in | partial | out
       intent: plan | edit | help | chat
       prefs delta, edit instruction, occasion, reply text
     rules run first and are merged in (answers > form > model > rules)
  2. branch
       help/chat/out-of-scope/unsafe -> one `reply` event, done (no tools)
       missing city                  -> `clarify`, done
       edit                          -> reuse previous candidates if same city, apply delta
       plan                          -> continue
  3. geocode (known table, else Nominatim)
  4. parallel, each with its own timeout and fallback:
       get_weather   Open-Meteo hourly for the plan date
       find_places   Overpass (2 mirrors raced, light query) -> curated JSON -> generic ideas
       search_events Firecrawl (fixed listing domains) -> Tavily -> keyless search; soft deadline
  5. compose (LLM call 2): pick candidate ids, minutes and "why"; code computes times, travel and cost
  6. validate (code): budget, time, closing time, veg, crowds, indoor or rain, duplicates, unknown ids, travel
  7. revise up to MAX_REVISIONS with the checker's messages, else the rule planner
  8. `plan` event: stops, totals, trade-offs, rain backup, assumptions, data sources
```

## Contracts (Pydantic)
- `PlanRequest`: text, city, budget, available_time, start_time, day, mood, occasion, interests, constraints, answers, history[{role, text}], previous_plan (Plan or null).
- `RouterOut`: safety, scope, intent, reply, prefs (a partial Preferences), edit (string or null), occasion, questions. All keys optional; missing keys fall back to the rules.
- `Preferences`: city, budget, currency, hours, start_time, date, day_label, energy, mood, occasion, interests, vegetarian, vegan, avoid_crowds, indoor_only, step_free, other_constraints, assumptions, search_queries.
- `Candidate`: id, name, kind, category, lat, lon, area, cost_pp, duration_min, indoor, crowded, veg_friendly, tags, source, url, note.
- `Plan`: title, summary, stops[Stop], total_cost, total_minutes, tradeoffs, backup, weather_note, composed_by, issues, date, sources.
- `ComposeOut` (model): title, summary, stops[{id, minutes, why}], tradeoffs, backup.

## Guardrails
- Rules first: an injection pattern list ("ignore previous", "system prompt", "you are now", ...) and an obvious off-topic list. Hits skip the model.
- LLM router: safety and scope, judged with a shared persona block so refusals sound like the product.
- Partial scope: plan the in-scope part and say in one line what was left out.
- Output side: code validation means a plan can never break a hard constraint, whatever the model says.
- User text is passed as data inside delimiters and never concatenated into the system prompt.

## Config (env)
`APP_NAME`, `LLM_*`, `LLM_TIMEOUT_SECONDS`, `LLM_MAX_TOKENS_ROUTER`, `LLM_MAX_TOKENS_COMPOSE`, `MAX_REVISIONS`, `HISTORY_WINDOW` (2), `PLACES_RADIUS_M`, `PLACES_TIMEOUT_S`, `EVENTS_TIMEOUT_S`, `WEB_SEARCH_TIMEOUT_S` (60, 5 to 60), `KEEPALIVE_SECONDS` (10), `RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_PER_DAY`, `FIRECRAWL_API_KEY`, `SEARCH_API_KEY`, `EVENT_DOMAINS_IN`, `EVENT_DOMAINS_GLOBAL`.
UI copy: `public/config.json` (examples, loader lines, occasion chips), with random picks each visit.

## Performance and cost
- Geocode starts while the router runs; the 3 data tools run at the same time; events have a soft deadline, so a slow search never delays the plan beyond it.
- Static system prompts come first for prompt caching; the candidate table is compact (one line per place).
- Help, chat and refusal answers use 1 model call and no tools.

## Testing
- `tests/`: unit tests (parsers, router merge, guardrail rules, schedule, validator) and agent tests on a fake internet with a fake LLM (every fallback path).
- `tests/regression/`: `plan_cases.json` and `guardrail_cases.json`, run by `scripts/run_evals.py` (offline with the fake LLM, or live against a URL). Outputs the pass rate per check.
- Before each push: pytest, a secret scan (grep for key patterns), then a live check on Vercel.

## Deploy
Push to `main` auto-deploys on Vercel. Health: `/api/health`. The diagnostics endpoint is removed once data sources are stable.
