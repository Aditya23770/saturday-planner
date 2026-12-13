# Pipeline graph

Every request goes through the same small set of agents, run in order by an orchestrator in code
(`app/orchestrator/agent.py`). Each node below has its branches, and every branch has a test that runs offline: the map,
weather, web search and the model are played by fakes in `tests/conftest.py`, so the suite spends no credits.

The tool names in the trace are the ones the Bitscale brief uses: parseUserPreferences, getActivityOptions,
getFoodOptions, estimateCost, validatePlan and generateFinalPlan.

```mermaid
flowchart TD
  IN[POST /api/plan<br/>city, budget, available_time, mood,<br/>interests, constraints, or free text] --> GATE{rate limit and<br/>request contract}
  GATE -- over the limit / bad shape --> E429[429 or 422]
  GATE --> EX[parseUserPreferences<br/>extractor model + rules floor]
  EX -- injection or unsafe --> REF[refusal, no tool or model call]
  EX -- help / chat / out of scope --> REPLY[short reply]
  EX -- edit --> EDIT[keep plan on screen, change one thing]
  EX -- city, budget or time missing --> ASK[1 or 2 quick questions]
  ASK --> EX
  EX -- day trip / weekend away --> TRIP[getTripOptions: destinations,<br/>drive and stay counted]
  EX --> LOC[geocodeCity]
  LOC -- not found --> ASKCITY[ask for the city]
  LOC --> GATHER[context builder, in parallel:<br/>getWeather, getActivityOptions, getEventOptions]
  GATHER -- map down --> CUR[curated list, then general ideas]
  GATHER -- events slow --> SKIP[plan without events]
  GATHER -- date range --> CMP[compareDays, pick the best]
  GATHER --> PL[planner agent, ReAct]
  PL -- tool call --> T[getActivityOptions / getFoodOptions /<br/>estimateCost / validatePlan]
  T -- observation --> PL
  PL -- final plan --> CHK[validatePlan in code]
  CHK -- broken rule --> PL
  PL -- repeated call, step cap, deadline,<br/>silence, broken format, model down --> RULES[rule-based planner]
  CHK -- passes --> POST[timing specials, options, swaps, leave-by]
  RULES --> POST
  POST --> PLAN[plan event]
  PLAN --> WR[writer agent, generateFinalPlan<br/>streamed]
  WR -- write events --> PAGE[page fills in word by word]
  WR -- story --> FINAL[final words saved with the plan]
  WR -- fails or late --> KEEP[planner's words stay]
```

## Nodes, branches and tests

| Node | Branch | Backend test | Page test |
|---|---|---|---|
| Request gate | rate limits, bounded fields | test_daily_rate_limit, test_minute_limit_does_not_use_up_the_day, test_request_answers_are_bounded | |
| parseUserPreferences | the brief's exact JSON | test_brief_json_runs_every_named_tool | |
| | free text, budgets, hours, windows, end times | test_free_text_rules, test_budget_forms, test_hours_and_start, test_time_windows_and_end_times_are_read, test_a_window_sets_start_and_hours, test_free_until_works_back_the_start | |
| | message beats form, lone number budget | test_the_message_budget_beats_the_form_and_says_so, test_a_lone_number_is_the_budget_but_dates_and_distances_are_not | |
| | model can't invent a city, contract retries | test_structured_beats_model_and_model_cannot_invent_city, test_broken_router_answer_is_retried_with_the_errors | |
| | injection, help, chat, out of scope, partial | test_injection_is_refused_without_any_tool_or_model_call, test_help_first_turn_is_an_intro_and_later_is_short, test_model_marks_out_of_scope_and_we_redirect, test_partial_scope_plans_and_says_what_was_left_out | |
| | edit | test_edit_keeps_the_old_plan_and_changes_one_thing, test_edit_without_model_is_detected_by_rules | |
| Quick questions | missing city, answer resumes, no repeats, pick vs type | test_missing_city_asks_a_question, test_answer_to_question_resumes, test_the_same_question_is_not_asked_twice | clarify.test.mjs |
| Trips | day trip, weekend away, too expensive | test_day_trip_plans_each_destination_with_travel_counted, test_weekend_away_adds_a_second_day_and_a_stay, test_trip_too_expensive_stays_in_the_city | |
| Context builder | map down, everything down, rain, ranges, events | test_overpass_down_uses_curated_list, test_everything_down_still_answers, test_rain_keeps_outdoor_stops_out, test_a_range_compares_days_then_plans_the_best, test_event_leads_are_streamed | |
| | sunrise, sunset, moods, long stays | test_a_city_sunrise_starts_before_first_light, test_a_viewpoint_is_moved_to_sunset_when_the_day_covers_it, test_a_tapped_mood_shapes_the_day, test_a_longer_stay_is_planned_day_by_day_without_repeats | |
| Planner (ReAct) | tool calls and observations | test_brief_json_runs_every_named_tool, test_planner_food_tool_respects_the_diet, test_validate_plan_tool_reports_broken_rules | |
| | repeated call, never finishes, unknown tool | test_repeated_tool_call_is_stopped_and_the_planner_is_told_to_finish, test_a_planner_that_never_finishes_falls_back_to_rules, test_unknown_tool_gets_the_list_of_real_tools | |
| | silence, broken format, invented place | test_one_empty_reply_is_retried, test_two_empty_replies_fall_back_to_rules, test_compose_fixed_on_the_second_retry, test_invented_place_is_sent_back_and_fixed | |
| | model down or not configured | test_model_down_falls_back_to_rules_with_a_plain_trace, test_no_model_configured_still_plans | |
| Checker (validatePlan) | budget, time, diet, crowds, hours, kids, access | test_checker_sends_problems_back_and_model_fixes, test_checker_and_rules_respect_closing_times, test_children_rule_out_bars, test_step_free_needs | |
| Options and swaps | three options, swaps, not for me | test_city_plan_comes_with_more_than_one_option, test_every_stop_offers_swaps_that_fit, test_not_for_me_keeps_a_place_out | |
| Writer (generateFinalPlan) | streams, then story | test_writer_streams_words_then_the_final_story, test_tag_stream_handles_tags_split_across_pieces | wiring.test.mjs (handlers), logic.test.mjs (applyStory) |
| | down, no streaming, unusable, late, ghost stop | test_writer_down_keeps_the_planners_words, test_writer_without_streaming_still_writes, test_writer_text_with_no_tags_is_not_used, test_writer_is_skipped_when_time_is_short, test_writer_reason_for_a_stop_not_in_the_plan_is_dropped | |
| Page | every element exists, every event handled, totals, moods | | wiring.test.mjs, logic.test.mjs |

Run them all with `pytest -q` and `node --test tests/frontend/*.test.mjs`. `python scripts/regression.py`
runs the 35 regression questions offline, with no flag, and spends nothing.
