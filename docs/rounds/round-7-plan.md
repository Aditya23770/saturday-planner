# Round 7 plan (written at the end of round 6, to be rethought fresh when round 7 starts)

Round 6 made small changes instant. Round 7 could make the first answer faster and the plan
easier to share with the people going.

## Product questions (as PM)
- How long do people wait before they give up on the first plan? Can the first option arrive while
  the other two are still being built?
- When the plan is for a group, who decides? Would a shared link where friends tap the option they
  like help, or is that more work than a message?
- Do people come back to Saunter for a second Saturday? What would they want it to remember?

## Technical questions (as CTO)
- Stream the best option as soon as it passes the checks, then the other two.
- Cache places and weather per area for an hour across requests (a shared store), not per instance.
- Add a model-graded quality check (variety, sensible order, realistic timings) to the live
  evaluation only, so it costs nothing per user.
- Track how often each contract needs a repair, from the logs, and tighten those prompts.
