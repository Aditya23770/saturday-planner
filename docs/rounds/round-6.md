# Round 6: change one thing in a second, and trust the plan on the day

## What round 5 left
The site passes 31 of 31 live questions and every boundary has a contract. What hurts now is what a
person does after the first answer:

- To change one stop they have to type a follow-up and wait for a full re-plan (two model calls,
  10 to 20 seconds) that can also change stops they liked.
- A place they dislike can come back in the next plan.
- A saved plan made on Wednesday says nothing about Saturday's weather or a place that has closed.
- One live plan spent a whole model call repairing a "why" sentence that was only too long.

## Product questions (as PM)
1. When someone looks at three options, what do they most want to do next? Most often keep one and
   change one stop, not ask for a new plan.
2. What should "swap" offer? A few real alternatives of the same kind, close to where they'll be,
   that still fit the budget, with the times and total redone at once.
3. When they say "not for me", is that about this plan or about the place? About the place: it should
   stay out of later plans, kept in their own browser, never on our server.
4. What does a saved plan need on the day? One line on whether it still works: rain in the outdoor
   hours, a stop that will be shut, and what to do about it.
5. What can be instant? Anything that is arithmetic over places we already found. Only new reading
   or writing needs the model.

## Ideas
| Idea | Lift | Cost | In this round |
|---|---|---|---|
| Swap any stop for one of 3 nearby alternatives, re-timed instantly with no model call | High | Medium | Yes |
| "Not for me" on a stop: swapped now, kept out of later plans (browser only) | High | Low | Yes |
| "Check again" on a saved plan: fresh weather and opening hours for that day | Medium | Medium | Yes |
| Over-long text in a model answer is trimmed by its contract, not retried | Medium | Low | Yes |
| Mix stops across the three options | Medium | High | No: swap covers most of it |
| Group voting on a shared plan | Medium | High | No: needs storage |

## PRD
- Each stop card has **Swap**. It opens up to three alternatives (name, area, cost, one reason).
  Picking one updates the times, travel, total and checks in place, in under a second.
- Each stop has **Not for me**. The stop is swapped for its best alternative, and the place's name is
  kept in the browser and sent with later requests so it is never planned again. The page shows
  how many places are hidden and a way to clear the list.
- Saved plans have **Check again**: one line per problem (rain during an outdoor stop, a stop shut
  at that hour), or "Still looks good".
- A swap or recheck never calls the model and never changes other stops.

## TRD
- `Stop.place` carries the place's own data (position, typical cost and time, opening hours,
  indoor), and `Stop.alternatives` up to three more places, so the server needs no memory between
  requests. Alternatives are the same kind of stop, not already in the plan, affordable within
  the budget left, ranked by the planner's own score and closeness to the stop they replace.
- `POST /api/reschedule` (contract `RescheduleRequest`): preferences, city and the stops in order.
  It reuses `schedule` and `validate`, the same code that times every plan, and returns the plan.
- `POST /api/recheck` (contract `RecheckRequest`): city, date and stops. It reads the forecast for
  that day and checks each stop's hours and outdoor hours against the rain.
- `PlanRequest.avoid`: up to 30 place names. Candidates whose name matches are dropped before
  planning, in the city and on trips.
- Text fields in model contracts are trimmed to their limit instead of failing; wrong types still fail
  and are retried.
- Both new endpoints share the per-IP rate limit.
