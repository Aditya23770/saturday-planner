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
  // trip away, plus every further day, plus the later weeks of a stay planned week by week.
  const totalOf = (p) => (p.total_cost || 0) + (p.trip ? (p.trip.travel_cost || 0) + (p.trip.stay_cost || 0) : 0)
    + (p.journey ? p.journey.round_trip_total || 0 : 0) + (p.stay ? p.stay.total || 0 : 0)
    + (p.extra_days || []).reduce((a, d) => a + (d.total_cost || 0), 0) + (p.essentials || 0)
    + (p.weeks || []).slice(1).reduce((a, w) => a + (w.cost || 0), 0);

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

  // Anything the user typed or tapped is enough to plan: words, a mood, what it's for, their location, a detail.
  function canSend(b) {
    return !!(b.text || b.city || b.day || b.available_time || b.start_time || b.budget != null || b.occasion
      || (b.interests || []).length || (b.constraints || []).length || (b.moods || []).length || b.lat != null);
  }

  // The line shown as the user's message when they only tapped: "Date · Sunrise and views, from my location".
  function sentLine(b, moodLabels = {}) {
    if (b.text) return b.text;
    const occ = b.occasion ? b.occasion[0].toUpperCase() + b.occasion.slice(1) : "";
    const moods = (b.moods || []).map((m) => moodLabels[m] || m);
    const head = [occ, ...moods].filter(Boolean).join(", ");
    const where = b.city || (b.lat != null ? "from my location" : "");
    const rest = [where, b.day, b.available_time, b.budget != null ? String(b.budget) : "",
      ...(b.interests || []), ...(b.constraints || [])].filter(Boolean).join(", ");
    return [head, rest].filter(Boolean).join(", ") || "Plan my day";
  }

  const api = { money, dur, totalOf, toggleMood, readLines, applyStory, canSend, sentLine };
  if (typeof module === "object" && module.exports) module.exports = api; else root.Logic = api;
})(typeof window !== "undefined" ? window : globalThis);
