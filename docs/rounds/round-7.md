# Round 7: an agent pipeline in the brief's own words

## Product questions (as PM)
- The brief asks for a plan that feels thought through, not a chatbot answer. Does the user see the
  agent reason and check its work? The trace now shows each tool by the brief's name, and the
  explanation streams in once the plan has passed its checks.
- Typed details and chosen chips used to disagree (typed budget against a chip). The message now
  always wins, and the quick questions only ask for what is still missing.

## Technical changes (as CTO)
- Five agents in order, each with a Pydantic contract: parseUserPreferences (extractor), the
  context builder, a ReAct planner that calls getActivityOptions, getFoodOptions, estimateCost and
  validatePlan, the validatePlan checker in code, and a streamed writer (generateFinalPlan).
- Guard rails on the planner: a step cap, a tool cap, a deadline, a stop on repeated calls, one
  retry on an empty reply, at most two contract fixes, then the rule-based plan.
- The writer only writes words. Its tagged output streams onto the page and is checked against the
  plan's own stop ids; anything it invents is dropped.
- QA fixes in the extractor: time windows ("2 to 6pm", "free until 4"), a bare budget, stays capped
  at 14 days, sunrise starts for city plans, evening moods start at 18:00, INR grouping.
- A pipeline graph (docs/pipeline-graph.md) maps every node and branch to a backend or page test:
  147 server tests, 20 page tests, 35 offline regression questions. No live evaluation ran this
  round, so no search credits were spent.
