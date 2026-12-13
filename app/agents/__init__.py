"""The agents that make a plan, run in order by a small orchestrator in code (app/agent.py).

parseUserPreferences (model)  -> normalised fields, safety and scope      app/tools/preferences.py
context builder (code)        -> weather, places, events, sun, moods     app/agent.py
planner (model, ReAct)        -> picks places with getActivityOptions, getFoodOptions,
                                 estimateCost and validatePlan              app/agents/planner.py
checker (code)                -> validatePlan on every final answer      app/tools/planning.py
writer (model, streamed)      -> generateFinalPlan: summary and reasons  app/agents/writer.py

Prompts live in app/prompts/*.txt. They never change between requests, so the provider can cache them;
everything about one request goes in the user turn.
"""
