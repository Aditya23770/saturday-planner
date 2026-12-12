# Round 2: from "a plan" to "the best day, locked in and shared"

## Product questions we asked
1. People rarely have exactly one free day. When they say "this weekend" or "sometime next week", who picks the day?
2. What happens after the plan appears? Today the trail ends at a screen. What gets it onto the calendar?
3. Most outings involve someone else. How does a plan reach the friend, the partner, the parents?
4. Why would someone come back next Saturday instead of opening Maps?
5. Which failure hurts trust most: rain on an outdoor stop, a closed place, or a sold-out event?
6. What can we add without new keys, new storage or new cost per plan?

## Ideas considered
| Idea | What it gets the user | Cost | Verdict |
|---|---|---|---|
| Best day in a range | "This weekend" or "20 to 24 Dec" gets a ranked set of days with a reason, then a plan for the best one. Tapping another day plans that day instead. | One extra forecast call (the whole range at once), no extra model calls | Ship |
| Share link | The whole plan travels in the link itself, so a friend opens the same day with no account and no database. Read-only view with "Plan my own day". | Zero server cost | Ship |
| Add to calendar | One tap downloads a calendar file with each stop at its time and map link. | Zero server cost | Ship |
| Opening-hours check | Flag a stop the OSM hours say is closed at that time | Parser for OSM hours syntax | Next round |
| Group mode | Two people's constraints merged | New input UI | Later |
| Saved plans and "again next week" | Return visits | Needs storage | Later |

Expected lift: the day choice removes the most common follow-up question; share and calendar turn a screen into a
commitment and bring a second person to the product. Three ideas, one round.

## PRD (this round)
- A message with a range ("this weekend", "next weekend", "this week", "sat or sun", "20 to 24 Dec", "between
  Friday and Sunday") compares up to 7 days within the 16-day forecast horizon.
- The answer shows each day with a short reason ("Dry all afternoon", "70% rain after 3 PM") and marks the pick.
  The plan below is for the pick. Tapping another day plans that day: the user's choice always wins.
- Under every plan: Share link and Add to calendar. A shared link opens a read-only plan with one button to start
  your own.

## TRD
- `parse_range(text, today) -> list[date]` in code (no model needed); the router keeps returning a single `day`.
  Precedence: a pinned day from the UI > a range in the text > a single day > the coming Saturday.
- `weather.range_forecast(lat, lon, first, last)`: one Open-Meteo call for the span, split per day, reused by the
  planning step so the chosen day costs no second call.
- `score_day`: 100, minus 40 for high rain risk in the planned window and 15 for some, minus 10 for heat over 35°C
  or cold under 8°C, plus up to 15 for event leads that mention that date. Ties go to the earlier day.
- Events: one search for the whole range, never one per day (Firecrawl credits).
- New stream event: `{"type": "days", "days": [{date, label, score, reason, picked}], "picked": date}`.
- Share: the plan event is JSON, deflate-compressed in the browser, base64url, in the URL fragment (`#p=`), so it
  never reaches the server or logs. Calendar: an .ics file built in the browser, floating local times.

## Contracts
- `Preferences.range: list[str]` (ISO dates, empty when a single day).
- `PlanRequest.day` already exists; the day chips send an ISO date there, which pins it.
- `days` event as above; `plan` event unchanged.

## Tests
- parse_range for each phrase, the horizon cap and past dates; scoring prefers the dry day and breaks ties early.
- Agent: a range yields a `days` event before the plan, one forecast call, one event search; a pinned day yields none.

## Added during the round: per-IP limits

Each IP address can ask 10 questions a minute and 100 a day (the day resets at midnight India time),
set by RATE_LIMIT_PER_MINUTE and RATE_LIMIT_PER_DAY. A question refused for the minute limit does not
use up the day. Counts live in a Redis REST store when KV_REST_API_URL and KV_REST_API_TOKEN are set,
so all serverless instances share them; otherwise, or if the store is slow, each instance counts on
its own. Keys hold a hash of the IP, never the address itself.
