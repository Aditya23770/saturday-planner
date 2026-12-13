// Saunter page logic that needs no browser: money, durations, totals, mood picks and the stream reader.
// Kept apart from app.js so it can be tested in Node.
(function (root) {
  const SYM = { INR: "₹", USD: "$", EUR: "€", GBP: "£" };

  function money(v, cur) {
    const n = Math.round(Number(v) || 0).toLocaleString(cur === "INR" ? "en-IN" : "en-US");
    return SYM[cur] ? SYM[cur] + n : `${n} ${cur || ""}`.trim();
  }

  const dur = (m) => (m >= 60 ? `${Math.floor(m / 60)}h${m % 60 ? " " + (m % 60) + "m" : ""}` : `${m}m`);

  // Total for an option: the stops, plus the drive and the stay for a trip, getting there and the stay for a
  // trip away, plus every further day.
  const totalOf = (p) => (p.total_cost || 0) + (p.trip ? (p.trip.travel_cost || 0) + (p.trip.stay_cost || 0) : 0)
    + (p.journey ? p.journey.round_trip_total || 0 : 0) + (p.stay ? p.stay.total || 0 : 0)
    + (p.extra_days || []).reduce((a, d) => a + (d.total_cost || 0), 0);

  // Mood chips: a tap picks, a second tap clears, and past the cap the pick is refused, not swapped.
  function toggleMood(list, id, cap = 3) {
    if (list.includes(id)) return { list: list.filter((x) => x !== id), refused: false };
    if (list.length >= cap) return { list, refused: true };
    return { list: [...list, id], refused: false };
  }

  // The plan arrives as one JSON object a line. Returns the parsed events and what is left of a half line.
  function readLines(buf) {
    const events = [];
    let nl;
    while ((nl = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, nl);
      buf = buf.slice(nl + 1);
      if (!line.trim()) continue;
      try { events.push(JSON.parse(line)); } catch { /* a broken line is skipped, the rest still render */ }
    }
    return { events, rest: buf };
  }

  // The writer agent's final words, laid over the plan the planner sent. Only stops in the plan take a reason,
  // and an empty part leaves the planner's own words in place.
  function applyStory(plan, story) {
    if (!plan || !story) return plan;
    const why = story.why || {};
    return {
      ...plan,
      summary: story.summary || plan.summary,
      tradeoffs: (story.tradeoffs || []).length ? story.tradeoffs : plan.tradeoffs,
      backup: story.backup || plan.backup,
      stops: (plan.stops || []).map((s) => (why[s.candidate_id] ? { ...s, why: why[s.candidate_id] } : s)),
    };
  }

  const api = { money, dur, totalOf, toggleMood, readLines, applyStory };
  if (typeof module === "object" && module.exports) module.exports = api; else root.Logic = api;
})(typeof window !== "undefined" ? window : globalThis);
