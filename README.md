# Saunter

A small agent that plans a realistic day out. You type something like "Pune, Saturday, 4 hours, ₹2000. Tired but want something fun" and it comes back with a timed plan of real places nearby, that day's forecast, events that are on, a budget and time that add up, and a plan B. Then you can keep talking to it: "make it more relaxed", "swap the cafe", "what about Sunday instead".

It started as my take on the "Perfect Saturday Planner" agent brief (plan a Saturday from city, budget, time, mood and constraints, using real tools and showing the reasoning), and I kept building it as a personal project.

Live: https://saturday-planner-pi.vercel.app

## What it does

- **Understands plain messages.** City, budget and currency, hours, start time, the day or a date range, mood and energy, interests, diet, crowds, indoor, step-free access, how many people are going, children, and the occasion. It asks a short question only when the city, or both budget and time, are missing.
- **Uses real data.** Places come from OpenStreetMap (Overpass, with Nominatim as a fallback), the weather from Open-Meteo, and events from a Firecrawl search of listing sites. The model decides how many web pages it needs, from 0 to 3, so a walk in the park costs no search credits.
- **Checks its own plan.** Code works out every time and price, then checks the plan against your budget and time, your diet, crowds, rain, opening hours, children and step-free needs, interests left uncovered and too many food stops. The model gets the problems back and revises. If it still fails, a rule-based planner builds a plan that respects every limit.
- **Picks the best day.** Ask for "next weekend" or "20 to 24 Dec" and it compares rain, temperature and events across the days, picks one and tells you why. You can still pin your own day.
- **Is useful on the day.** Each stop shows when it closes, and the plan tells you when to leave home if you share your location. You can share a plan as a link, add it to your calendar, or save it in your browser and plan it again next week.
- **Asks quick questions when they matter.** Up to three short questions with tap answers, written for the message: for a long day it asks whether to stay in the city, take a day trip up to 3 hours away, or go away for the weekend.
- **Gives real choices.** Up to three itineraries side by side, each within your budget and time, with a different mix of places. A day trip or weekend counts the drive and the stay in the total, and a weekend gets a second day.
- **Changes one thing in a second.** Every stop has Swap, with up to three nearby places that fit what is left of the budget; picking one re-times the plan at once with no model call. "Not for me" swaps a stop and keeps that place out of later plans, remembered in your browser only.
- **Checks a saved plan on the day.** "Check again" reads the latest forecast and opening hours for the plan's day and says what no longer works.
- **Never breaks on a bad model answer.** Every model answer, tool result and streamed event has a strict Pydantic contract. The model sees the schema in its prompt, a broken answer is sent back with the errors for up to 2 repairs, and if it is still broken the rule-based planner takes over.
- **Stays in scope.** It refuses prompt injection, explains what it can do for anything off topic, and limits each IP address to 10 questions a minute and 100 a day.

## How it works

A small orchestrator in code runs five agents in order. Each one has a Pydantic contract for what goes in and
what comes out, and its prompt is a fixed file in `app/prompts/`, so the model provider can cache it. The trace on the page uses the tool names from the brief.

```
request ──> parseUserPreferences ──> context builder ──────────> planner agent (ReAct) ──> validatePlan ──> writer agent
            extractor model,          getWeather,                 calls getActivityOptions,   checks in       generateFinalPlan,
            normalised fields,        getActivityOptions,         getFoodOptions,             code; problems  streamed onto
            safety and scope          getEventOptions, sun, moods estimateCost, validatePlan  go back to it   the page
                                                                  fallback at any step: the rule-based planner (no model)
```

1. **parseUserPreferences** reads the message, chat history and form with one model call and rules as a floor. It fills every key the planner needs (city, budget, time window, mood, interests, constraints, people, day) and decides safety, scope and intent. Rules win over the model on anything typed, so the model can't invent a city or a budget.
2. **The context builder** fetches the weather, places and event leads in parallel, works out sunrise and sunset, and packs them into one context with the user's needs.
3. **The planner agent** works in a ReAct loop of tagged text, so it runs on models without native tool calling. Each turn it either calls a tool (`getActivityOptions`, `getFoodOptions`, `estimateCost`, `validatePlan`) and reads the result, or hands back a final plan. It has a step cap, a deadline, a stop on repeated calls and a tool budget (`PLANNER_MAX_TOOLS`, 10). When the context misses something the user asked for, it can widen the map search (`findNearby`), search the web (`searchWeb`, capped by `WEB_SEARCHES_PER_PLAN` to save credits), put found places on the map (`addPlaces`) and read what a place is about (`getPlaceSummary`).
4. **validatePlan** runs in code on every final plan: budget, time, diet, crowds, rain, opening hours, children and step-free needs. Any problem goes back to the planner to fix. If it can't, the rule-based planner builds a plan that respects every limit.
5. **The writer agent** (`generateFinalPlan`) explains the checked plan: a summary, why each stop fits you, the trade-offs and a plan B. Its words stream onto the page as they are written. It only writes words; every price and time comes from the app.

**Models, contracts and retries.** Each layer has its own model (`PREFERENCES_LLM_MODEL`, `PLANNER_LLM_MODEL`, `WRITER_LLM_MODEL`, each falling back to `LLM_MODEL`). On Together, reading the request runs on MiniMax-M3.1-Flash (0.98 on a 10-case golden set) and the planner and writer run on GLM-5.3-Flash. Each layer's output is a Pydantic contract (`RouterOut`, `ComposeOut`, `WriterOut` in `app/contracts/tool_io.py`); each prompt shows that contract with a filled-in example, and the app adds the exact JSON Schema, so the model knows the shape before it answers. A test keeps each example in step with its contract. Each layer retries a busy provider, a dropped connection or a broken answer 2 times by default and never more than 3 (`PREFERENCES_RETRIES`, `PLANNER_RETRIES`, `WRITER_RETRIES`); after that the rule-based path takes over.

**Must-haves stay in.** Something the user named, like a movie, is never cut to fit the budget, and dropping it is a checked error. Interests the model guessed but the user never said are kept as optional, so they can't block a plan.

**Each layer can correct the one before it.** The planner gets the user's own words beside what the first layer read from them. Where they disagree on the budget, the time, the group size or a limit such as vegetarian or no crowds, it plans by the words and says so. Code takes a fix only when the quoted words are in the message, and a fix can turn a limit on but never off. A tool told an argument it does not take says so and lists the ones it does, so the model fixes the name on its next call. Map lookups that fail fall back to the city centre instead of stopping the plan.

The full graph of nodes and branches, with the test for each, is in [`docs/pipeline-graph.md`](docs/pipeline-graph.md).

- FastAPI on Vercel, one streaming endpoint (`POST /api/plan`) that sends newline-delimited JSON events, so the page shows each step as it happens.
- Any OpenAI-compatible model, set by environment variables. Usually three calls a plan (extractor, planner, writer), a few more when the planner uses tools or fixes a problem, each answer validated against a contract in `app/contracts/`.
- Two instant endpoints, `POST /api/reschedule` (swap) and `POST /api/recheck` (check again), reuse the same timing and checking code with no model call.
- While it works, the page shows one animated line with what it is doing now, and the line goes away when the answer arrives.
- No framework on the front end: one HTML file, one script, one stylesheet.

Design notes are in [`docs/PRD.md`](docs/PRD.md) and [`docs/TRD.md`](docs/TRD.md), and each round of work has its own proposal in [`docs/rounds/`](docs/rounds/).

## Project layout

```
api/index.py            Vercel entry point; loads the FastAPI app
app/
  main.py               HTTP endpoints: /api/plan (streamed), /api/reschedule, /api/recheck, /api/health
  orchestrator/         agent.py runs the pipeline in order and streams each event to the page
  agents/               the two model agents with loops: planner.py (ReAct) and writer.py (streamed write-up)
  prompts/              every model prompt as a .txt file: persona, router (extractor), pick, compose, planner, writer
  tools/                the tools the agents call: preferences, places, events, weather, sun, moods, getaways,
                        costs, hours, planning (timing and validatePlan), recheck, geo
  contracts/            every data shape: models.py (request, preferences, plan) and tool_io.py (model outputs,
                        tool and API rows, stream events), all Pydantic
  core/                 config.py (settings from env), llm.py (model client with repair), ratelimit.py
  data/                 curated places, moods and getaway destinations as JSON
public/                 the page: index.html, app.js, logic.js, clarify.js, styles.css
scripts/                run on demand: regression.py and run_evals.py (offline or against a live URL)
tests/
  unit/                 pytest, all offline with a fake model
  regression/           the question sets the scripts run
  frontend/             node tests for the page logic and wiring
docs/                   PRD, TRD, the pipeline graph and one note per round of work
```

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env      # set LLM_BASE_URL, LLM_MODEL, LLM_API_KEY; FIRECRAWL_API_KEY is optional
uvicorn app.main:app --reload
```

Open http://localhost:8000. Without a model key it still plans, using the rule-based planner.

## Tests and evals

```bash
pytest                                   # unit, flow and pipeline-graph tests; every outside service is faked
python scripts/run_evals.py           # guardrail routing and plan checks, offline
python scripts/run_evals.py --url https://saturday-planner-pi.vercel.app   # the same cases against a live deploy
python scripts/regression.py          # 35-question regression set, offline
node --test tests/frontend/*.test.mjs    # page logic, wiring and quick-question tests
pytest tests/unit/test_types.py          # pyright: no code uses a field a data model does not have
QA_BASE=http://localhost:8000 node tests/e2e/qa.mjs   # clicks through the real page against a running server (npm i -D jsdom)
python scripts/regression.py --url https://saturday-planner-pi.vercel.app --json report.json   # live, paced under the rate limit
```

The regression set ([`tests/regression/regression_cases.json`](tests/regression/regression_cases.json)) covers guardrails, core plans, diet and access needs, best-day ranges, groups and children, and follow-up edits. Each question is scored on several checks (route, budget, time, stop order, city, day, diet and access flags, group size, adults-only stops, number of options, trips and quick questions) and passes only when all of them do. Three questions need the model and run only live. The **Live evaluation** GitHub Action runs the same set against a deployed URL and keeps the report.

## Configuration

Everything is set by environment variables, listed with defaults in [`.env.example`](.env.example): the model, token limits, how many times the model may revise, search domains and limits, timeouts, the place search radius, the rate limits, and the agent limits (`PLANNER_MAX_STEPS`, `PLANNER_MAX_TOOLS`, `PLANNER_SECONDS`, `WRITER_SECONDS`, `WRITER_MAX_TOKENS`, `TOTAL_SECONDS`), the model and retries for each layer, the web search budget (`WEB_SEARCHES_PER_PLAN`), what-if follow-ups (`MAX_NUDGES`) and trip length (`MAX_TRIP_DAYS`). Every key is explained in that file. Those limits are the ceiling: the first model call also rates each request simple, standard or complex (`app/core/budget.py`), and a simple outing plans at low effort in about 45 seconds, a standard day in under a minute, while trips across days or cities get the full limits. Set `KV_REST_API_URL` and `KV_REST_API_TOKEN` (an Upstash Redis store) to share rate-limit counts across serverless instances.

## How I used AI tools

I built this with Claude Code as a pair programmer. I set the product direction, the order of the rounds, the cost limits and the review rules; Claude drafted most of the code, tests and docs to that brief. Each round went in as one pull request that I reviewed and merged. The planner itself calls an open model through an OpenAI-compatible API.
