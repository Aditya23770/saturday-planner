# Round 5: a planner that asks, offers choices, and can leave the city

## What the live test and the evaluation showed

- The answer showed how it was built (a step-by-step trace with tool names) instead of the plan. Users don't
  care which tool ran; they want to know it's working, then see the day.
- One plan per ask. When someone gives an upper limit (₹2000, 4 hours), they want a few good ways to use it,
  each inside the limit, not a single take-it-or-leave-it answer.
- It never asked anything except a missing city or budget. "Saturday, full day" from Bangalore could mean a
  cafe crawl in Indiranagar or a drive to Nandi Hills, and the planner silently picked the city.
- The 28-question live evaluation passed 24 of 28. Two plans crashed because the model sent a number where a
  list was expected, and two declined asks were labelled small talk instead of out of scope.

## Product questions

1. When is a question worth the user's tap? Only when the answer changes the plan: whether they'll leave the
   city, who's coming when the occasion is unclear, indoors or out when the weather is mixed. Never for what
   they already said, never more than three, and always with a "You decide" way out.
2. When should we offer a trip instead of a city plan? When there's a whole day or weekend, or they say so.
   From Bangalore a 100 to 200 km radius covers hills, heritage towns and forests (Nandi Hills, Mysuru,
   Coorg, Ooty, Chikmagalur), and that's a different product from an afternoon out.
3. What does "respect my limit" mean with choices? Every option stays inside the budget and the time.
   Options differ in character (easy and close, most for the money, outdoors first, or different
   destinations), not in how far they break the limit.
4. What should the wait look like? One line that says what's happening now in plain words, which goes away
   the moment the answer starts. The same pattern as the SQL chatbot's loader.
5. What stays out? Booking, accounts, live hotel prices. Stay and travel costs are labelled typical.

## Ideas

| Idea | Lift | Cost | Call |
| --- | --- | --- | --- |
| Two or three itineraries per ask, each within the limits, shown as tabs | High: choice without a second ask | Larger compose output | Ship |
| Quick questions picked per ask by the agent, with tap answers | High: fits the plan to the person | Fields on the existing router call | Ship |
| Day trips and weekend getaways within 100 to 300 km, with travel and stay costs | High for full days and weekends | A curated destination list plus one more model turn | Ship |
| A single-line loader in the agent's own words | Medium, and removes the worst-looking part | Status lines from the model, checked in code | Ship |
| ReAct-style agent: the model chooses tools, code runs them in parallel, observations feed the next turn | Medium for quality, high for extensibility | One extra model turn only when it is needed | Ship |
| Cleaner layout: no trace, quieter composer, options and details folded | High for first impressions | Front end only | Ship |
| Live hotel and bus prices | Medium | Needs paid APIs and booking partners | Later |

## PRD

- **Asking.** The agent may ask up to three quick questions, each with tap answers and "You decide". The
  rules ask one by themselves when it matters most: a full day or weekend with no trip scope gets "Stay in
  the city, or go further?" with "Stay in Bangalore", "Day trip, up to 3 hours away", "Whole weekend away".
- **Trips.** A day trip picks destinations whose round trip leaves at least three hours there. A weekend
  plans two days at the destination with one night's stay. Travel and stay are priced and counted against
  the budget, and the plan says where it leaves from and when to set off.
- **Options.** Every plan answer carries two or three options, recommended first. Each option has a short
  label, its own stops, and passes every check (budget, time, hours, diet, access). If the model's options
  fail, the rule planner fills in different ones.
- **Loader.** One pulsing line under the question. It shows the agent's latest status ("Looking at hill
  stations within 200 km"), then disappears when the answer starts. No tool names, no checklist.
- **Design.** The empty screen is a question, three examples and the box. The plan card shows option tabs,
  the day as a timeline, and folds the reasoning, plan B, assumptions and sources into "Details".

## TRD

### Agent loop

The request is a short ReAct loop: think, act, observe, and repeat only when an observation needs a decision.

1. **Turn 1, the router (model call 1).** As before it checks safety and scope and reads preferences. It now
   also returns `status` (a plain line for the loader), `trip` (city, day_trip, weekend or unknown), and
   `ask` (questions only when the answers change the plan). Its tool choices are the existing
   `search_queries` and `web_pages`.
2. **Act.** Code runs the tools in parallel: geocode, weather, places, events, and for trips the curated
   getaway list filtered by distance and the time available.
3. **Turn 2, only for trips (model call 2).** The model sees the getaway options with distances, drive times,
   typical costs and the forecast, and picks two or three destinations, with a status line. Places and
   weather are then fetched at each destination in parallel.
4. **Compose (last model call).** One call writes two or three options as JSON. Code schedules, prices and
   validates each, sends errors back once, and fills any gap with rule-built variants.

A city plan stays at two model calls, the same as before; a trip takes three. A free tool loop would need a
model call per tool, which would roughly double the wait for no better plans. Without a model, the same
path runs on rules: the trip question, distance-ranked destinations and rule-built options.

### Contracts

- `Preferences.trip`: "", "city", "day_trip" or "weekend".
- Router output adds `status: str`, `trip: str|null`, `ask: [{id, text, options}]` (at most 3).
- New stream event `{"type": "status", "text": str}`; `step` events stay for logs and tests, the page
  ignores them.
- `plan` event adds `options: [Plan]`; `plan` is the first option, so older clients still work.
- `Plan` adds `label`, `trip: TripInfo|null` and `extra_days: [Plan]` (day two of a weekend).
- `TripInfo`: destination, km, drive_min, travel_cost, stay_cost, nights, leave_at.

### Strict contracts and repair (added after the live crash)

The live evaluation crashed twice because the model sent `search_queries` as a number. Coercing one
field fixes one crash; the real fix is a contract at every boundary, so a broken shape is caught where
it enters and repaired there.

- `app/contracts.py` holds a Pydantic contract for every model answer (`RouterOut`, `PickOut`,
  `ComposeOut`), every tool result that comes from outside or from data files (`WeatherOut`,
  `GetawayIn`, `SpotIn`, `LeadOut`) and every streamed event (`check_event`).
- Contracts accept harmless variation (a single string where a list is expected, `null`, upper case,
  a lone plan instead of a list of options) and reject wrong types, values outside an enum, out of
  range numbers, malformed times and empty stop lists.
- `LLMClient.chat_contract` puts the JSON Schema of the expected answer in the system prompt, so the
  model sees the exact shape it must return.
- If the answer is not JSON or breaks the contract, the model gets its own answer back with the
  validation errors and is asked to fix it, at most 2 times. Each repair is counted as its own call.
- If it is still broken after 2 repairs, `ContractError` is raised and the existing fallback takes over:
  the rule router for routing, the top-ranked destinations for the trip pick, and the rule planner for
  the plan. The user always gets a plan that respects their limits.
- Every event the server streams is checked against its contract; a break is logged as an error
  rather than shown to the user.

- After round 5 shipped, contracts were extended to every remaining boundary: the model's chat
  completions envelope (`ChatResponse`), Open-Meteo's hourly series (`OpenMeteoOut`, equal lengths and
  rain chances from 0 to 100), Overpass and Nominatim rows (`OverpassElement`, `NominatimRow`, a place
  needs a name and a position), geocoding (`GeocodeRow`), web search results from any provider
  (`SearchHit`, http links only), the curated places file (`CuratedRow`) and the page settings
  (`PageConfig`). A whole answer that breaks its contract counts as that service failing, so the usual
  fallback runs; one bad row is dropped and the rest are kept (`valid_rows`). Replies to quick
  questions are bounded in the request (6 answers, 200 characters each).

### Robustness

- Every list field the model returns is coerced (a number or a string becomes a list or is dropped).
- Out of scope is labelled from the model's scope, not its intent; a greeting stays small talk.
- Status lines from the model are trimmed, and dropped if they mention tools, prompts or ids.
