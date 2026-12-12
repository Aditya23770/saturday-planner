# Round 3: plans you can trust on the day

## Product questions

1. When a plan fails in real life, why? Most often a place is shut when you arrive, not that the idea was bad.
2. Who is the plan for? Many Saturdays are for two, four or a family, and a budget of ₹2,000 means something
   very different for one person than for four.
3. What does the user do in the first minute after reading the plan? They work out when to leave home.
4. Which of our numbers would a user check and catch us out on? Prices per person, and closing times.
5. What makes a user come back next Saturday instead of asking a friend? Plans that worked last time.
6. What can we add without spending more model calls or search credits?

## Ideas

| Idea | Lift | Cost | Call |
| --- | --- | --- | --- |
| Respect opening hours from OpenStreetMap | High: removes the commonest real failure | Code only, data already fetched | Ship |
| Group size: "for 4 of us", "family of 3", a date | High: costs and budget become right for groups | Code only | Ship |
| Leave by: when to leave home to reach the first stop | Medium: answers the first question after reading | Code only, uses shared location | Ship |
| Saved plans and "same again next week" | Medium | Needs storage | Later |
| Route order that cuts travel between stops | Medium | The model already groups nearby stops | Later |
| Ask a friend: shared link lets them vote on stops | Medium | Needs storage | Later |
| Budget per person or total, picked in the form | Low on its own | Folds into group size | Folded in |

Together the three ship ideas fix the two numbers users check first (closing times and money) and add
the next step they take (leaving home), so a plan is usable as is more often.

## PRD

- A place with known hours is never planned at a time it is closed. Its card says when it closes, like
  "Open until 22:00". Places without hours are still used, as before, since most small places in India
  have no hours on the map.
- The planner reads how many people are going from plain words ("for 4 of us", "with 2 friends",
  "family of 3", "date night") or from a clarifying answer. The budget is the total for the group. Entry
  and food costs count per person; rides count per vehicle (one ride per 3 people). The plan says who
  it is for.
- When the user shared their location, the plan says when to leave and roughly how long the trip takes.

## TRD

- `app/tools/hours.py`: a small parser for the common OSM `opening_hours` forms: `24/7`, rules split by
  `;`, weekday ranges and lists (`Mo-Fr`, `Sa,Su`), time ranges and lists, ranges past midnight, and
  `off`/`closed`. Anything else (public holidays, months, weeks) makes the hours unknown, never wrong.
  `open_at(spec, weekday, start, end)` returns True, False or None.
- `Candidate.hours` keeps the raw spec; the place table given to the model says "open 10:00-22:00 that
  day" or "closed that day". The checker adds the error `closed`. The rule planner skips places closed
  all day and re-plans around any stop that lands outside its hours.
- `Preferences.people` (1 to 20). `schedule()` multiplies stop costs by people and fares by vehicles.
  The rule planner's per-stop budget divides by people.
- `Plan.people`, `Plan.leave_by`, `Plan.first_leg_min`; `Stop.open_note`.

## Contracts

- `plan.people: int`, `plan.leave_by: "HH:MM" | ""`, `plan.first_leg_min: int`, `stop.open_note: str`.
- Checker error code `closed`.

## Tests

- Hours parsing: 24/7, weekday ranges, lists, `off`, past midnight, unknown forms.
- A plan putting a stop when it is closed fails the checker; the rule planner avoids it.
- Group words give the right people count; group costs and budget checks.
- Leave by is set only when the user shared a location.
