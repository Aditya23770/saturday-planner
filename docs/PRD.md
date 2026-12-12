# PRD: Saunter, a one-sentence day planner

Working name "Saunter" (set by `APP_NAME`, so it can change without code).
It started from the "Perfect Saturday Planner" take-home brief. Saturday stays the default day, and the product plans any day.

## Problem
Planning a free afternoon or day means juggling six tabs: weather, maps, event listings, a budget, opening hours and what your mood allows. Most people give up and default to the same mall or cafe. Generic chatbots give a nice-sounding list that ignores travel time, budget and rain, and names places that closed years ago.

## Users
- **Primary:** someone in an Indian metro with a few free hours, a budget and a mood ("tired but want something fun"). Usually on a phone.
- **Secondary:** a visitor or someone planning for others (a date, parents visiting, a friend's birthday).
- **Reviewer:** an engineer reading the trace to judge whether the agent is trustworthy.

## Jobs to be done
1. "Give me a realistic plan from one sentence." Type one line and get a timed plan that fits the budget, the time and the constraints.
2. "Tell me why." Each stop says why it fits the mood, constraint or weather.
3. "Change one thing." Say "cheaper", "swap the museum" or "start at 6", and only that part changes.
4. "Plan for an occasion." Say what the outing is for (date, reset, family), and the plan's tone changes with it.
5. "Show me it's real." Real places with map links, the real forecast, real event leads, and a visible trace.

## Principles (carried over from the SQL chatbot, Vaidya)
- **Fewest actions:** one sentence is enough. Defaults are filled in and shown as editable assumptions, and the app asks at most 2 questions, only when a guess would be wrong (no city at all).
- **Conversational:** it answers "what can you do" and small talk without running the planner. In the middle of a chat, the help answer is short and fits what came before.
- **Guarded:** off-topic or unsafe requests get a polite redirect that says what it can do. Prompt injection is refused. Constraints like vegetarian or avoiding crowds are hard rules that code enforces, not suggestions.
- **Honest:** when a data source fails, the trace says so and the plan says where its data came from. It never invents an event or a price as fact.
- **Clean UI:** no intro essay and no token or latency figures for users. Landing examples and loader lines rotate from config. Fits phones without zooming.
- **Cheap and fast:** 2 model calls in the usual case, tools run in parallel, static prompts get cached, and reasoning effort is low.

## Scope (v1, round one)
In:
- Any city, with the best results in the 12 cities on the known list.
- Any single day ("Saturday", "tomorrow", "Sunday", a date), from 1 hour to 12 hours.
- Budget in INR, USD, EUR or GBP.
- Interests: food, music, walks, art, books, movies, theatre, comedy, games, history, shopping.
- Constraints: vegetarian or vegan, avoid crowds, indoor only, step-free (best effort).
- Occasion: optional, as a chip or in the sentence.
- Follow-up edits to the last plan, with a 2-turn sliding window.
- Help and small-talk answers; guardrail redirects.
- Trace, fallback plan, trade-offs, rain backup, share or copy the plan.

Out (for later rounds):
- Multi-day trips, bookings or payments, accounts, saved history on the server.

## Success metrics
- **Constraint pass rate** on the eval set: 100% of plans within budget and time with no rule broken (code-checked).
- **Usable on first try:** a plan for 90% or more of eval prompts without a clarifying question.
- **Guardrail accuracy:** 95% or more on the guardrail eval set (in scope, partial or out; injection).
- **Speed:** the first trace step within 1 s; a full plan with p50 under 12 s on Vercel.
- **Cost:** under $0.002 a plan with the GLM Flash model.

## Risks
- Free map and event sources are slow or blocked from Vercel, so there are fallbacks per tool and a curated list.
- Model JSON drift, so Pydantic contracts, a tolerant parser, one repair attempt, then the rule planner.
- Event listings scraped from search can be stale, so they are shown as leads with links, never scheduled without a link.
