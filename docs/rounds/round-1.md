# Round 1: the full first version

Goal: everything in the PRD's v1 scope, tested locally and on the live site.

## Work items
1. **Data sources on Vercel:** a lighter Overpass query on more mirrors, raced; Firecrawl with a longer timeout behind a soft deadline. Acceptance: on the live site, places come from the map and event search returns results, or the trace shows a clear fallback.
2. **Router call (understand + guardrails):** one model call returns safety, scope, intent, preference changes, occasion and a reply. A rule pre-check for injection runs first. Acceptance: the guardrail evals pass.
3. **Help and chat answers:** no tools run. The first answer in a chat is an intro; later ones are short and fit what came before.
4. **Follow-up edits:** the request carries `previous_plan` and the last 2 turns. "Make it cheaper", "swap X" and "start later" re-plan with that one change.
5. **Any day, any length:** parse days ("tomorrow", "Sunday", "15 Dec"), plan dates and weather for that date; Saturday is the default.
6. **Occasion:** an optional chip row (date, friends, family, solo reset, visitor) and text detection; the occasion shapes the picks and the tone.
7. **UI:** a cleaner landing page with rotating examples and loader lines from `config.json`; the chat thread keeps earlier turns; no tokens or latency shown; the plan date is shown; share and copy; phone fit with no zoom and safe areas.
8. **Voice:** the plan speaks to "you".
9. **Evals:** `benchmarks/` with plan and guardrail cases and a runner; tests for each new path.
10. **Config:** every limit is an env var, plus per-IP daily and per-minute limits.

## Out of round 1
Multi-day trips, saved plans and rounds 2 to 4 ideas.

## Test plan
Local pytest (fake internet and fake LLM) for every branch, then a push, then one live run each: a plan, a follow-up edit, a help question and an injection attempt.

## Added during planning (his ideas)
- **Your location:** the browser's own geolocation (free, no key, needs the user's permission). The backend finds the nearest known city in code and searches places around the user instead of the city centre.
- **Agentic search:** the router writes the search query. Firecrawl searches the listing sites and reads the top 3 pages (`scrapeOptions` markdown), and the planner gets a short evidence excerpt from each page (lines with dates, times, prices or the venue). Results are cached for 6 hours by city, day and query to save credits (about 4 per fresh search).
- **Date logic:** if Saturday has passed, plan the next one; "tomorrow", a weekday or a date also work.

Queued for round 2: best day in a date range (compare the weather and events for each day, suggest one, and respect the user's choice).

## What testing changed

- Evals found two bugs before launch: "hours 120 pounds" was read as ₹120 (the word "hours" ends in "rs"), and the
  rule fallback could ship an over-budget plan. Both fixed, with tests.
- Live, Overpass mirrors were at capacity or returned HTML errors from Vercel. Places now fall back to Nominatim,
  searched by OSM tag ("[shop=books]"), one call a second.
- The first live plan for "books, food and a long walk" was three cafes. The checker now sends back a plan that
  misses an interest with options nearby, or that is mostly food.
- Event listing pages ("events in Pune this weekend") are shown as leads, never placed in the plan as a stop.
- Web context is the model's call: 0 to 3 pages per search (EVENTS_RESULTS caps it), cached for six hours.
