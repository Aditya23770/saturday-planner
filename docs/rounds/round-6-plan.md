# Round 6 plan (written at the end of round 5, to be rethought fresh when round 6 starts)

Round 5 made the planner ask, offer choices and leave the city. Round 6 should make it trustworthy
on the day and easier to steer. These are starting points, not commitments.

## Product questions (as PM)

- When someone gets three options, what makes them pick one in under ten seconds? Is it total cost,
  how far they travel, or one signature stop? Does the tab label carry enough?
- Do people want to mix options ("option 1, but the lunch from option 2")? Can that be one tap?
- For a day trip, what goes wrong most often in real life: leaving late, traffic on the way back, a
  closed spot? Which one can the plan protect against?
- Should the plan learn from a thumbs down on one stop, so the next plan never offers it again?
- How do people share a plan with the friend who is coming? Does the friend need to vote?

## Ideas to weigh

- Mix and match: swap any stop for its counterpart in another option, with times and costs redone.
- A short ReAct loop for edits only: the model can call "find another cafe near stop 2" or "check if
  X is open at 6" as tools, with a budget of 3 tool calls, instead of re-planning everything.
- Live checks on the day: re-run the weather and opening hours for a saved plan the morning of, and
  show what changed.
- Group plan: a share link where friends tap the option they like; the plan with most votes wins.
- Memory per browser: liked and disliked places and usual budget kept locally, offered as defaults.

## Technical questions (as CTO)

- Contract coverage: measure how often each contract needs a repair in production logs, and tighten
  the prompt where repairs are common.
- Latency: the trip path makes many tool calls per destination. Cache weather and places per
  destination for an hour, and stream the first option before the others are ready.
- Evaluation: add an LLM-as-judge pass for plan quality (variety, sensible order, realistic timings)
  next to the rule checks, run only in the live evaluation.
- Cost: track tokens per plan and per repair to keep each plan well under one cent.
