# Round 4: plans for the people who are coming, and plans worth keeping

## Product questions

1. Who does today's planner fail? Parents with small children, and anyone who can't manage stairs. A plan
   that sends a family to a bar, or a wheelchair user to a hill temple, is worse than no plan.
2. What does the map already tell us that we ignore? `wheelchair=yes|limited|no` on many places, and
   playgrounds, zoos and aquariums we never search for.
3. What brings someone back next week? A plan that worked, kept somewhere, that they can run again
   without typing it out.
4. Can we keep plans without accounts, storage or a privacy policy? Yes, in the user's own browser.
5. What stays out? Anything that needs a login, a database or more model calls.

## Ideas

| Idea | Lift | Cost | Call |
| --- | --- | --- | --- |
| Days out with children: search playgrounds, zoos, aquariums; never a bar | High for families, a large share of Saturdays | Code only | Ship |
| Step-free needs read from the map's wheelchair tags | High for those who need it, and a trust signal for all | Code only | Ship |
| Saved plans in the browser, with "Plan this again" | Medium to high: the first reason to come back | Browser storage only | Ship |
| Accounts and synced plans | Medium | Needs a database and sign-in | Later |
| Group voting on stops through the share link | Medium | Needs storage | Later |
| Weekly nudge: "Saturday looks dry, want a plan?" | High for retention | Needs contact details and a scheduler | Later |

## PRD

- Mentioning children ("kids", "my 6 year old", "my daughter", "toddler") makes the plan child-friendly:
  playgrounds, zoos, aquariums and water parks are searched; bars and pubs are never chosen.
- Asking for step-free access ("wheelchair", "no stairs", "elderly") rules out places the map marks as not
  accessible, prefers places marked accessible, and says plainly which stops the map has no data for.
- Any plan can be saved. Saved plans (the last six) show on the start screen. Opening one shows it with
  Share and Add to calendar, and "Plan this again" runs the same request fresh, for the coming Saturday
  unless it named a date. Nothing leaves the browser.

## TRD

- `Candidate.step_free` from `wheelchair` (yes and limited count as step-free, no as not, missing as unknown).
- New `kids` interest in `ACTIVITY_QUERIES` and the Nominatim fallback; categories `playground`, `zoo`,
  `water_park` with typical costs and durations; `ADULTS_ONLY = {"pub", "live_music_bar"}`.
- `Preferences.kids` from a regex and the router's `kids` field; when true the `kids` interest is added.
- Checker: `adults_only` and `not_step_free` errors, `step_free_unknown` warning. The rule planner leaves
  both kinds of place out of its pool. The model's place list marks each place step-free, not step-free or bar.
- Front end: `localStorage["saunter.saved"]`, newest first, six at most, each holding the plan, its
  currency, budget, hours, date and the message that started it.

## Contracts

- `prefs.kids: bool`; checker codes `adults_only`, `not_step_free`, `step_free_unknown`.

## Tests

- Map tags become step-free flags and child-friendly categories.
- The checker catches a bar on a day with children and a stop marked not step-free; the rule planner
  avoids both.
- Words about children reach the plan's preferences.
