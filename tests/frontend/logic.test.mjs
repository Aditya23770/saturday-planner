// Page logic: money, totals, mood chips and the stream reader. Run: node --test tests/frontend/*.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
const L = createRequire(import.meta.url)("../../public/logic.js");

test("money uses Indian grouping for rupees and plain grouping elsewhere", () => {
  assert.equal(L.money(150000, "INR"), "₹1,50,000");
  assert.equal(L.money(1234.6, "USD"), "$1,235");
  assert.equal(L.money(80, "EUR"), "€80");
  assert.equal(L.money(500, "THB"), "500 THB");
  assert.equal(L.money(undefined, "INR"), "₹0");
});

test("durations read as hours and minutes", () => {
  assert.equal(L.dur(45), "45m");
  assert.equal(L.dur(60), "1h");
  assert.equal(L.dur(135), "2h 15m");
});

test("an option's total adds the drive, the stay and every further day", () => {
  assert.equal(L.totalOf({ total_cost: 1000 }), 1000);
  assert.equal(L.totalOf({ total_cost: 1000, trip: { travel_cost: 600, stay_cost: 2500 } }), 4100);
  assert.equal(L.totalOf({ total_cost: 1000, extra_days: [{ total_cost: 700 }, { total_cost: 300 }] }), 2000);
  assert.equal(L.totalOf({ total_cost: 1000, trip: { travel_cost: 600 } }), 1600);   // missing stay cost is 0, not NaN
  assert.equal(L.totalOf({ total_cost: 1000, journey: { round_trip_total: 9000 }, stay: { total: 5000 } }), 15000);
});

test("mood chips: a tap picks, a second tap clears, a fourth pick is refused", () => {
  let s = { list: [] };
  for (const id of ["slow_reset", "food_trail", "books_coffee"]) s = L.toggleMood(s.list, id);
  assert.deepEqual(s.list, ["slow_reset", "food_trail", "books_coffee"]);
  const over = L.toggleMood(s.list, "adventure");
  assert.equal(over.refused, true);
  assert.deepEqual(over.list, s.list);
  const off = L.toggleMood(s.list, "food_trail");
  assert.deepEqual(off.list, ["slow_reset", "books_coffee"]);
  assert.equal(L.toggleMood(off.list, "adventure").refused, false);
});

test("the stream reader keeps half lines for the next chunk and skips broken lines", () => {
  let out = L.readLines('{"type":"step"}\n{"type":"pl');
  assert.deepEqual(out.events, [{ type: "step" }]);
  assert.equal(out.rest, '{"type":"pl');
  out = L.readLines(out.rest + 'an"}\nnot json\n\n{"type":"done"}\n');
  assert.deepEqual(out.events.map((e) => e.type), ["plan", "done"]);
  assert.equal(out.rest, "");
});

test("applyStory lays the writer's words over the plan and keeps the planner's where it wrote none", () => {
  const plan = { summary: "short", tradeoffs: ["a"], backup: "b", total_cost: 900,
    stops: [{ candidate_id: "x", why: "old x" }, { candidate_id: "y", why: "old y" }] };
  const out = L.applyStory(plan, { summary: "A calm day.", why: { x: "New x.", z: "not in plan" }, tradeoffs: [], backup: "" });
  assert.equal(out.summary, "A calm day.");
  assert.deepEqual(out.stops.map((s) => s.why), ["New x.", "old y"]);
  assert.deepEqual(out.tradeoffs, ["a"]);
  assert.equal(out.backup, "b");
  assert.equal(out.total_cost, 900);
  assert.equal(plan.stops[0].why, "old x", "the original plan is not changed in place");
  assert.equal(L.applyStory(plan, null), plan);
});

test("anything typed or tapped is enough to send", () => {
  assert.equal(L.canSend({ text: "" }), false);
  assert.equal(L.canSend({ moods: ["sunrise_views"] }), true);
  assert.equal(L.canSend({ occasion: "date" }), true);
  assert.equal(L.canSend({ lat: 12.9 }), true);
  assert.equal(L.canSend({ budget: 0 }), true);
  assert.equal(L.canSend({ constraints: ["vegetarian"] }), true);
  assert.equal(L.canSend({ budget: null, moods: [], interests: [] }), false);
});

test("a tap-only message reads as what was tapped", () => {
  assert.equal(L.sentLine({ moods: ["sunrise_views"] }, { sunrise_views: "Sunrise and views" }), "Sunrise and views");
  assert.equal(L.sentLine({ occasion: "date", moods: ["slow_reset"], lat: 1 }, { slow_reset: "Slow and quiet" }), "Date, Slow and quiet, from my location");
  assert.equal(L.sentLine({ city: "Pune", budget: 2000 }), "Pune, 2000");
  assert.equal(L.sentLine({ text: "hello", moods: ["x"] }), "hello");
  assert.equal(L.sentLine({}), "Plan my day");
});

test("the loader speaks in everyday words and never names the work behind it", () => {
  const banned = /planner|draft|map|tool|openstreetmap|validat|json|model|rule/i;
  for (const lines of Object.values(L.LINES)) for (const l of lines) assert.ok(!banned.test(l), l);
  const steps = [{ id: "places", tool: "getActivityOptions" }, { id: "tool3", tool: "findNearby" },
    { id: "check1", tool: "validatePlan" }, { id: "revise2" }, { id: "weeks", tool: "planWeeks" }, { id: "x" }];
  for (const e of steps) assert.ok(!banned.test(L.friendlyLine(e)), JSON.stringify(e));
  assert.ok(L.LINES.places.includes(L.friendlyLine({ id: "places", tool: "getActivityOptions" })));
  assert.ok(L.LINES.wider.includes(L.friendlyLine({ tool: "findNearby" })));
});

test("the loader never shows the same line twice in a row", () => {
  for (let i = 0; i < 20; i++) {
    const a = L.friendlyLine({ tool: "getWeather" }, "", () => i / 20);
    assert.notEqual(L.friendlyLine({ tool: "getWeather" }, a, () => i / 20), a);
  }
});

test("a link to explore gets a short plain name", () => {
  assert.equal(L.leadName("Food & Drink Events in London | Festivals & Tastings | LON events", "https://allevents.in/x"), "Food & Drink Events in London");
  assert.equal(L.leadName("Best Food & Drink events in London January 2026 | AllEvents", "https://allevents.in/y"), "Best Food & Drink events in London January 2026");
  assert.equal(L.leadName("Winter Wonderland - Hyde Park", "https://a.b"), "Winter Wonderland");
  assert.equal(L.leadName("", "https://www.timeout.com/london"), "timeout.com");
});
