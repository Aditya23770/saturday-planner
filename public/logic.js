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


  // The loader line people read while the work runs: warm, everyday words, never the names of the steps
  // behind it. Each kind of work has a few ways of saying it, picked at random and never the same line twice.
  const LINES = {
    understand: ["Reading what you're after", "Taking in what you'd love", "Getting a sense of your day"],
    locate: ["Getting my bearings", "Working out where you'll be", "Finding your corner of the world"],
    weather: ["Peeking at the weather", "Seeing what the sky has planned", "Checking if you'll need an umbrella"],
    places: ["Hunting for great spots", "Rounding up things you'd enjoy", "Looking for the good stuff nearby"],
    food: ["Sniffing out good food", "Finding places worth eating at", "Looking for a meal you'll remember"],
    events: ["Seeing what's on around then", "Looking for anything fun happening", "Checking for gigs and festivals"],
    travel: ["Figuring out how you'll get there", "Looking at the easiest way there", "Weighing up the journey"],
    research: ["Reading up on a few places", "Doing a little homework", "Digging a bit deeper"],
    area: ["Getting to know the area", "Soaking up what the place is like"],
    compare: ["Picking the best day for it", "Weighing up which day works best"],
    coverage: ["Making sure nothing's missing", "Double checking your wishlist"],
    draft: ["Mulling over the best order", "Piecing your day together", "Sketching out how it could go"],
    cost: ["Tallying up the costs", "Keeping an eye on your budget"],
    check: ["Making sure it all fits", "Checking times and opening hours", "Giving it a once over"],
    fix: ["Smoothing out a few rough edges", "Tweaking a couple of things", "Swapping a stop that didn't fit"],
    wider: ["Looking a little further afield", "Widening the search a bit"],
    money: ["Sorting out the money bits", "Turning prices into your currency"],
    memory: ["Remembering what we talked about", "Picking up where we left off"],
    weeks: ["Laying out the weeks ahead", "Shaping the rest of your trip"],
    stay: ["Finding somewhere cosy to stay", "Looking for a good place to sleep"],
    getaways: ["Thinking about escapes worth the trip", "Picking a few getaways"],
    together: ["Putting it all together", "Pulling the pieces into a plan"],
    any: ["Mulling it over", "Almost there", "Adding the finishing touches"],
  };
  const KIND = {
    parseUserPreferences: "understand", geocodeCity: "locate", getWeather: "weather", getActivityOptions: "places",
    getFoodOptions: "food", getEventOptions: "events", getTravelOptions: "travel", searchWeb: "research",
    summarisePages: "research", getPlaceSummary: "area", compareDays: "compare", estimateCost: "cost",
    validatePlan: "check", findNearby: "wider", addPlaces: "wider", convertCurrency: "money",
    recallSession: "memory", planWeeks: "weeks", getStays: "stay", getTripOptions: "getaways", planner: "draft",
  };
  const ID_KIND = { understand: "understand", locate: "locate", weather: "weather", places: "places",
    events: "events", travel: "travel", research: "research", persona: "area", compare: "compare",
    coverage: "coverage", draft: "draft", rules: "together", weeks: "weeks", stay: "stay", getaways: "getaways",
    trip_data: "weather", repair: "fix" };
  function lineKind(e) {
    const id = String(e.id || ""), tool = String(e.tool || "").split(/[ ,(]/)[0];
    if (/^revise/.test(id)) return "fix";
    if (/^check/.test(id)) return "check";
    return KIND[tool] || ID_KIND[id] || "any";
  }
  function friendlyLine(e, last = "", rand = Math.random) {
    const pool = LINES[lineKind(e)].filter((l) => l !== last);
    return pool[Math.floor(rand() * pool.length) % pool.length] || LINES.any[0];
  }


  // A link to explore gets a short, plain name: the page's own title without the site name and the extra
  // words after a bar or dash ("Food & Drink Events in London | Festivals | LON events" becomes
  // "Food & Drink Events in London"), or the site's name when the title says nothing.
  function leadName(name, url) {
    let n = String(name || "").split(/\s+[|\u2013\u2014-]\s+|\s*\|\s*/)[0].trim();
    if (n.length > 60) n = n.slice(0, 57).replace(/\s+\S*$/, "") + "...";
    if (n) return n;
    try { return new URL(url).hostname.replace(/^www\./, ""); } catch (e) { return "More ideas"; }
  }

  const api = { leadName, friendlyLine, LINES, money, dur, totalOf, toggleMood, readLines, applyStory, canSend, sentLine };
  if (typeof module === "object" && module.exports) module.exports = api; else root.Logic = api;
})(typeof window !== "undefined" ? window : globalThis);
