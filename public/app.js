// Saunter front end: no framework, no build step.
// A conversation: each message streams one JSON event per line, and each event updates its own turn as it lands.
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("form"), text = $("text"), thread = $("thread"), app = $("app");
  const INTERESTS = ["food", "music", "walks", "art", "books", "movies", "theatre", "games", "history"];
  const CONSTRAINTS = [["vegetarian", "Vegetarian"], ["vegan", "Vegan"], ["avoid crowded places", "Avoid crowds"], ["indoor only", "Indoors"], ["step-free", "Step-free"]];
  let config = { examples: [], loader: ["Planning"], occasions: [], quick_edits: [] };
  let controller = null, busy = false;
  let history = [];          // [{role, text}], newest last
  let previous = null;       // what the server needs to change the plan on screen
  let coords = null;         // {lat, lon} only after the user allows it
  let occasion = "";
  let firstAsk = "";         // the message that started this plan, for saving and planning it again

  // ---------- small helpers ----------
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
    }
    kids.flat().forEach((k) => k != null && k !== false && n.append(k));
    return n;
  };
  const money = (v, cur) => {
    const sym = { INR: "₹", USD: "$", EUR: "€", GBP: "£" }[cur];
    const n = Math.round(v).toLocaleString(cur === "INR" ? "en-IN" : "en-US");
    return sym ? sym + n : `${n} ${cur}`;
  };
  const dur = (m) => (m >= 60 ? `${Math.floor(m / 60)}h${m % 60 ? " " + (m % 60) + "m" : ""}` : `${m}m`);
  const SKY = [[0, "--sky-night"], [7, "--sky-morning"], [11, "--sky-noon"], [15, "--sky-afternoon"], [18, "--sky-dusk"], [20, "--sky-night"]];
  const skyFor = (hhmm) => { const h = parseInt(hhmm, 10); let v = SKY[0][1]; SKY.forEach(([s, c]) => { if (h >= s) v = c; }); return `var(${v})`; };
  const safeUrl = (u) => (/^https?:\/\//i.test(u || "") ? u : null);
  const shuffle = (a) => a.map((v) => [Math.random(), v]).sort((x, y) => x[0] - y[0]).map((x) => x[1]);
  const toggle = (b) => b.setAttribute("aria-pressed", b.getAttribute("aria-pressed") === "true" ? "false" : "true");
  const pressed = (box) => [...box.querySelectorAll("button[aria-pressed=true]")].map((b) => b.dataset.v);
  const scrollDown = () => requestAnimationFrame(() => window.scrollTo({ top: document.body.scrollHeight, behavior: "smooth" }));

  // ---------- composer ----------
  INTERESTS.forEach((v) => $("interests").append(el("button", { type: "button", class: "chip", "data-v": v, "aria-pressed": "false", text: v[0].toUpperCase() + v.slice(1), onclick: (e) => toggle(e.currentTarget) })));
  CONSTRAINTS.forEach(([v, label]) => $("constraints").append(el("button", { type: "button", class: "chip", "data-v": v, "aria-pressed": "false", text: label, onclick: (e) => toggle(e.currentTarget) })));

  $("moreToggle").addEventListener("click", (e) => {
    const open = e.currentTarget.getAttribute("aria-expanded") === "true";
    e.currentTarget.setAttribute("aria-expanded", String(!open)); $("more").hidden = open;
  });

  $("locate").addEventListener("click", (e) => {
    const b = e.currentTarget;
    if (coords) { coords = null; b.setAttribute("aria-pressed", "false"); b.textContent = "Use my location"; return; }
    if (!navigator.geolocation) return note("This browser can't share a location. Type your city instead.");
    b.textContent = "Finding you…";
    navigator.geolocation.getCurrentPosition(
      (pos) => { coords = { lat: +pos.coords.latitude.toFixed(4), lon: +pos.coords.longitude.toFixed(4) }; b.setAttribute("aria-pressed", "true"); b.textContent = "Near you"; },
      () => { b.textContent = "Use my location"; note("Location wasn't shared, so I'll go by the city you type."); },
      { timeout: 8000, maximumAge: 600000 });
  });

  function note(msg) { const n = $("formNote"); n.textContent = msg; n.hidden = !msg; }

  function readForm() {
    const budget = parseFloat(($("budget").value || "").replace(/[^\d.]/g, ""));
    return {
      text: text.value.trim(), city: $("city").value.trim(), day: $("day").value.trim(),
      budget: Number.isFinite(budget) ? budget : null, available_time: $("hours").value.trim(), start_time: $("start").value,
      interests: pressed($("interests")), constraints: pressed($("constraints")), occasion,
      ...(coords || {}),
    };
  }

  text.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && matchMedia("(hover: hover)").matches) { e.preventDefault(); form.requestSubmit(); }
  });
  text.addEventListener("input", () => { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight, 180) + "px"; });

  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const body = readForm();
    if (!body.text && !body.city && !body.interests.length) { note("Tell me a little about your day first, or pick an example."); text.focus(); return; }
    send(body, body.text || [body.city, body.day, body.available_time].filter(Boolean).join(", ") || "Plan my day");
    text.value = ""; text.style.height = "";
  });

  $("newChat").addEventListener("click", () => {
    if (controller) controller.abort();
    history = []; previous = null; firstAsk = ""; renderSaved(); thread.replaceChildren($("hello") || hello); app.dataset.state = "empty"; $("newChat").hidden = true;
    text.placeholder = "Bangalore, Saturday, 4 hours, ₹2000. Tired but want something fun."; text.focus();
  });
  const hello = $("hello");

  // ---------- one turn ----------
  // The loader is one line: a path being walked, and a sentence that follows the work as it happens.
  // It shows what the planner is doing in plain words and goes away when the answer lands.
  const PATH = '<svg viewBox="0 0 72 24" aria-hidden="true"><path class="route" d="M2 18c8 0 8-12 18-12s10 12 20 12 10-12 18-12h10"/><circle class="pin" cx="68" cy="6" r="3"/></svg>';
  function newTurn(userText) {
    app.dataset.state = "chat"; $("newChat").hidden = false;
    if (hello.isConnected) hello.remove();
    thread.append(el("div", { class: "msg user" }, el("p", { text: userText })));
    const turn = el("section", { class: "msg bot", "aria-busy": "true" });
    const status = el("div", { class: "pulse", role: "status" });
    status.innerHTML = PATH;
    const line = el("span", { class: "pulse-text", text: config.loader[0] || "Planning" });
    status.append(line);
    const anchor = el("span", { class: "anchor", hidden: "" });
    turn.append(status, anchor);
    thread.append(turn); scrollDown();
    let i = 0, heard = false, last = 0, queued = null, timer = null;
    const spin = setInterval(() => { if (!heard) { i = (i + 1) % config.loader.length; line.textContent = config.loader[i]; } }, 2200);
    // each line stays up long enough to read, so quick steps don't flicker past
    const show = (text) => {
      heard = true;
      const wait = Math.max(0, 900 - (Date.now() - last));
      clearTimeout(timer);
      if (!wait) { line.textContent = text; last = Date.now(); return; }
      queued = text; timer = setTimeout(() => { line.textContent = queued; last = Date.now(); }, wait);
    };
    return { turn, status, trace: anchor, say: show, stop: () => { clearInterval(spin); clearTimeout(timer); status.hidden = true; status.remove(); turn.removeAttribute("aria-busy"); } };
  }

  // a running step's label is already written for people ("Checking the weather for Saturday")
  function step(t, e) { if (e.status === "running" && e.label) t.say(e.label.replace(/ on OpenStreetMap$/, "")); }

  function renderReply(t, e) {
    t.turn.insertBefore(el("p", { class: "say", text: e.text }), t.trace);
    if ((e.suggestions || []).length) t.turn.insertBefore(el("div", { class: "suggest" }, e.suggestions.map((s) => el("button", { type: "button", class: "pill", text: s, onclick: () => send({ text: s }, s) }))), t.trace);
    history.push({ role: "assistant", text: e.text.slice(0, 400) });
  }

  function renderClarify(t, qs, body) {
    const answers = {};
    const box = el("div", { class: "clarify" }, el("p", { class: "say", text: qs.length > 1 ? "A few quick questions so the plan fits." : "One quick question so the plan fits." }));
    const go = () => send({ ...body, answers: { ...(body.answers || {}), ...answers } }, Object.values(answers).join(", "));
    qs.forEach((q) => {
      const input = el("input", { placeholder: "Or type it", "aria-label": q.text });
      input.addEventListener("input", () => { answers[q.id] = input.value; });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } });
      box.append(el("div", { class: "q" }, el("p", { text: q.text }),
        el("div", { class: "opts" }, q.options.map((o) => el("button", { type: "button", class: "pill", "aria-pressed": "false", text: o, onclick: (ev) => {
          ev.currentTarget.parentElement.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", "false"));
          ev.currentTarget.setAttribute("aria-pressed", "true"); answers[q.id] = o; input.value = "";
          if (qs.length === 1) go();
        } }))), input));
    });
    if (qs.length > 1) box.append(el("button", { type: "button", class: "primary", text: "Plan with these", onclick: go }));
    t.turn.insertBefore(box, t.trace);
  }

  function planText(e) {
    const p = e.plan, cur = e.currency;
    const lines = [`${p.title}${p.day_label ? " (" + p.day_label + ")" : ""}`, ""];
    p.stops.forEach((s) => lines.push(`${s.start}–${s.end}  ${s.title}${s.area ? ", " + s.area : ""}${s.cost ? " (~" + money(s.cost, cur) + ")" : ""}`));
    lines.push("", `About ${money(p.total_cost, cur)} in total, ${dur(p.total_minutes)}.`);
    if (p.backup) lines.push(`Plan B: ${p.backup}`);
    return lines.join("\n");
  }

  // Total for an option: the stops, plus the drive and the stay for a trip, plus any second day.
  const totalOf = (p) => p.total_cost + (p.trip ? p.trip.travel_cost + p.trip.stay_cost : 0)
    + (p.extra_days || []).reduce((a, d) => a + d.total_cost, 0);

  function renderPlan(t, e, readOnly = false) {
    const options = (e.options && e.options.length ? e.options : [e.plan]);
    const wrap = el("div", { class: "result" });
    if (e.note) wrap.append(el("p", { class: "say", text: e.note }));
    if (options.length > 1) {
      wrap.append(el("p", { class: "say", text: options[0].trip
        ? `${options.length} places that fit your day. Each one counts the drive${options[0].trip.nights ? " and the stay" : ""} in the budget.`
        : `${options.length} ways to spend it, all within your limits.` }));
      const tabs = el("div", { class: "options", role: "tablist", "aria-label": "Plans" });
      options.forEach((o, i) => tabs.append(el("button", {
        type: "button", role: "tab", class: "option", "aria-selected": String(i === 0), onclick: (ev) => {
          tabs.querySelectorAll(".option").forEach((b) => b.setAttribute("aria-selected", "false"));
          ev.currentTarget.setAttribute("aria-selected", "true"); show(i);
        } }, el("strong", { text: o.label || o.title || `Plan ${i + 1}` }),
        el("span", { text: `${money(totalOf(o), e.currency)}${o.trip ? `, ${dur(o.trip.drive_min)} drive` : `, ${dur(o.total_minutes)}`}` }))));
      wrap.append(tabs);
    }
    const slot = el("div");
    wrap.append(slot);
    t.turn.insertBefore(wrap, t.trace);
    const show = (i) => slot.replaceChildren(planCard(t, { ...e, plan: options[i] }, readOnly));
    show(0);
    if (!readOnly) history.push({ role: "assistant", text: `Plans: ${options.map((o) => o.label || o.title).join("; ")}` });
  }

  function planCard(t, e, readOnly) {
    const p = e.plan, cur = e.currency, lim = Math.round(e.hours * 60);
    const card = el("article", { class: "plan" });
    const spend = totalOf(p);
    card.append(el("header", { class: "plan-head" },
      p.day_label && el("p", { class: "when", text: p.day_label + (p.weather_note ? `. ${p.weather_note}` : "") }),
      el("h2", { text: p.title || "Your day" }),
      p.summary && el("p", { class: "plan-summary", text: p.summary }),
      el("div", { class: "meters" },
        meter((p.people || 1) > 1 ? `Spend for ${p.people}` : "Spend", `${money(spend, cur)} of ${money(e.budget, cur)}`, spend / Math.max(1, e.budget)),
        p.trip ? meter("Out for", p.trip.back_by ? `${p.trip.leave_at} to ${p.trip.back_by}` : `${p.trip.nights + 1} days`, 0)
          : meter("Time", `${dur(p.total_minutes)} of ${dur(lim)}`, p.total_minutes / Math.max(1, lim)))));
    if (p.trip) {
      const tr = p.trip;
      card.append(el("div", { class: "drive" },
        el("p", {}, el("strong", { text: `${tr.km} km, about ${dur(tr.drive_min)} each way` }),
          ` Leave ${tr.leave_at}${tr.back_by ? `, home by ${tr.back_by}` : ""}.`),
        el("p", { class: "drive-costs", text: [`Drive about ${money(tr.travel_cost, cur)} there and back`,
          tr.stay_cost ? `stay about ${money(tr.stay_cost, cur)} for ${tr.nights} night${tr.nights > 1 ? "s" : ""}` : "",
          `stops ${money(p.total_cost, cur)}`].filter(Boolean).join(", ") + "." }),
        tr.note && el("p", { class: "hint", text: tr.note })));
    }
    card.append(stopList(p, cur, readOnly, e));
    (p.extra_days || []).forEach((d) => card.append(el("section", { class: "day-two" },
      el("h3", { text: d.title }), d.summary && el("p", { class: "plan-summary", text: d.summary }), stopList(d, cur, true, e))));
    if (p.backup) card.append(el("p", { class: "planb" }, el("strong", { text: "If it rains or a place is full: " }), p.backup));

    // the reasoning is there for anyone who wants it, folded away for everyone else
    const notes = el("div", { class: "notes" });
    const section = (title, items) => items.length && notes.append(el("div", {}, el("h4", { text: title }), el("ul", {}, items.map((x) => el("li", { text: x })))));
    section("Why this shape", [].concat(p.tradeoffs || []));
    section("Worth checking", (p.issues || []).map((i) => i.message));
    if ((e.assumptions || []).length) section("I assumed", e.assumptions);
    if ((p.sources || []).length) notes.append(el("p", { class: "sources", text: p.sources.join(". ") + "." }));
    if (notes.childElementCount) card.append(el("details", { class: "why" }, el("summary", { text: "Why this plan" }), notes));

    const share = el("button", { type: "button", class: "pill", text: "Share", onclick: async (ev) => {
      const url = await shareUrl(e);
      try {
        if (navigator.share && matchMedia("(hover: none)").matches) await navigator.share({ title: p.title, text: planText(e), url });
        else { await navigator.clipboard.writeText(url); ev.target.textContent = "Link copied"; }
      } catch {}
    } });
    const cal = el("button", { type: "button", class: "pill", text: "Add to calendar", onclick: () => downloadIcs(e) });
    const keep = readOnly ? null : el("button", { type: "button", class: "pill", text: "Save", onclick: (ev) => {
      savePlan(e, firstAsk || t.ask || ""); ev.target.textContent = "Saved"; ev.target.disabled = true;
    } });
    card.append(el("div", { class: "suggest" }, keep, share, cal,
      readOnly || p.trip ? [] : (config.quick_edits || []).map((q) => el("button", { type: "button", class: "pill", text: q, onclick: () => send({ text: q }, q) }))));
    if (!readOnly) {
      // the plan on screen is the one a follow-up changes
      previous = { prefs: e.prefs || {}, stop_ids: p.stops.map((s) => s.candidate_id), stop_names: p.stops.map((s) => s.title) };
      text.placeholder = "Change something, or plan another day";
    }
    return card;
  }

  function stopList(p, cur, readOnly, e) {
    const list = el("ol", { class: "stops" });
    if (p.leave_by && p.stops.length) list.append(el("li", { class: "hop leave", text: `Leave by ${p.leave_by}. It's about ${p.first_leg_min} min to ${p.stops[0].title}.` }));
    p.stops.forEach((s, i) => {
      if (i > 0) list.append(el("li", { class: "hop", text: s.travel_cost > 0 ? `${s.travel_min} min ride, about ${money(s.travel_cost, cur)}` : `${s.travel_min} min walk` }));
      const link = safeUrl(s.map_url);
      const each = (p.people || 1) > 1 ? " each" : "";
      const bits = [s.area, s.category.replace(/_/g, " "), s.cost > 0 ? `about ${money(s.cost, cur)}${each}` : "free", s.open_note].filter(Boolean);
      const body = el("div", { class: "stop-body" },
        el("h3", {}, link ? el("a", { href: link, target: "_blank", rel: "noopener", text: s.title }) : s.title),
        el("p", { class: "stop-meta", text: bits.join(", ") }),
        s.why && el("p", { class: "stop-why", text: s.why }));
      const extra = [];
      if (safeUrl(s.url)) extra.push(el("a", { href: s.url, target: "_blank", rel: "noopener", text: s.kind === "event" ? "Event page" : "Website" }));
      if (!readOnly && !p.trip) extra.push(el("button", { type: "button", class: "link", text: "Swap", onclick: () => send({ text: `Swap ${s.title} for something else` }, `Swap ${s.title} for something else`) }));
      if (extra.length) body.append(el("p", { class: "stop-note" }, extra));
      body.style.setProperty("--sky", skyFor(s.start));
      list.append(el("li", { class: "stop" }, el("div", { class: "stop-time" }, s.start, el("small", { text: s.end })), body));
    });
    return list;
  }

  // ---------- saved plans: kept in this browser only ----------
  const SAVED_KEY = "saunter.saved";
  const loadSaved = () => { try { return JSON.parse(localStorage.getItem(SAVED_KEY)) || []; } catch { return []; } };
  const storeSaved = (list) => { try { localStorage.setItem(SAVED_KEY, JSON.stringify(list.slice(0, 6))); } catch {} };
  function savePlan(e, ask) {
    const p = e.plan, item = { id: Date.now(), ask, title: p.title || "Your day", day: p.day_label || "",
      e: { plan: p, currency: e.currency, budget: e.budget, hours: e.hours, date: e.date || e.prefs?.date || "" } };
    storeSaved([item, ...loadSaved().filter((x) => !(x.title === item.title && x.day === item.day))]);
  }
  function renderSaved() {
    hello.querySelector(".saved")?.remove();
    const list = loadSaved();
    if (!list.length) return;
    hello.append(el("section", { class: "saved" }, el("h2", { text: "Saved plans" }),
      el("ul", {}, list.map((x) => el("li", {},
        el("button", { type: "button", class: "saved-open", onclick: () => openSaved(x) },
          el("strong", { text: x.title }), el("span", { text: x.day })),
        el("button", { type: "button", class: "link", text: "Remove", "aria-label": `Remove ${x.title}`,
          onclick: () => { storeSaved(loadSaved().filter((y) => y.id !== x.id)); renderSaved(); } }))))));
  }
  function openSaved(x) {
    app.dataset.state = "chat"; $("newChat").hidden = false; hello.remove();
    const turn = el("section", { class: "msg bot" }, el("p", { class: "say", text: `Your saved plan for ${x.day || "the day"}.` }));
    const trace = el("span"); turn.append(trace); thread.append(turn);
    renderPlan({ turn, trace }, x.e, true);
    if (x.ask) turn.append(el("div", { class: "suggest" }, el("button", { type: "button", class: "primary", text: "Plan this again",
      onclick: () => send({ text: x.ask, day: "" }, "Plan this again") })));
  }

  function meter(label, value, ratio) {
    return el("div", { class: "meter" }, el("div", { class: "meter-top" }, el("span", { text: label }), el("strong", { text: value })),
      el("div", { class: "track" }, el("i", { style: `width:${Math.min(100, ratio * 100)}%`, class: ratio > 1.02 ? "over" : "" })));
  }

  function renderDays(t, e) {
    const box = el("div", { class: "days" }, el("p", { class: "say", text: e.text }),
      el("div", { class: "day-row" }, e.days.map((d) => el("button", {
        type: "button", class: "day" + (d.picked ? " picked" : ""), "aria-pressed": String(!!d.picked),
        onclick: () => { if (!d.picked) send({ text: t.ask, day: d.date, previous: null }, `${d.label} instead`); },
      }, el("strong", { text: d.label.replace(/^(Today|Tomorrow), /, "$1, ") }), el("span", { text: d.reason })))));
    t.turn.insertBefore(box, t.trace);
  }

  // ---------- share and calendar: nothing leaves the browser except what the user sends ----------
  const b64 = (bytes) => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const unb64 = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  async function pipe(bytes, stream) { return new Uint8Array(await new Response(new Blob([bytes]).stream().pipeThrough(stream)).arrayBuffer()); }
  async function shareUrl(e) {
    const data = new TextEncoder().encode(JSON.stringify({ plan: e.plan, currency: e.currency, budget: e.budget, hours: e.hours, date: e.date || e.prefs?.date || "" }));
    const packed = "CompressionStream" in window ? "z" + b64(await pipe(data, new CompressionStream("deflate-raw"))) : "j" + b64(data);
    return `${location.origin}/#p=${packed}`;
  }
  async function readShared(hash) {
    const raw = hash.slice(3), bytes = unb64(raw.slice(1));
    const json = raw[0] === "z" ? await pipe(bytes, new DecompressionStream("deflate-raw")) : bytes;
    return JSON.parse(new TextDecoder().decode(json));
  }
  function downloadIcs(e) {
    const p = e.plan, day = (e.date || e.prefs?.date || new Date().toISOString().slice(0, 10)).replace(/-/g, "");
    const esc = (x) => String(x || "").replace(/[\\;,]/g, (m) => "\\" + m).replace(/\n/g, "\\n");
    const stamp = new Date().toISOString().replace(/[-:]/g, "").slice(0, 15) + "Z";
    const lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Saunter//Day plan//EN"];
    p.stops.forEach((s, i) => lines.push("BEGIN:VEVENT", `UID:${day}-${i}-${s.candidate_id}@saunter`, `DTSTAMP:${stamp}`,
      `DTSTART:${day}T${s.start.replace(":", "")}00`, `DTEND:${day}T${s.end.replace(":", "")}00`,
      `SUMMARY:${esc(s.title)}`, `DESCRIPTION:${esc(s.why)}`, `LOCATION:${esc(s.area)}`, ...(safeUrl(s.map_url) ? [`URL:${s.map_url}`] : []), "END:VEVENT"));
    lines.push("END:VCALENDAR");
    const a = el("a", { href: URL.createObjectURL(new Blob([lines.join("\r\n")], { type: "text/calendar" })), download: "day-plan.ics" });
    document.body.append(a); a.click(); a.remove();
  }

  function renderLeads(t, list) {
    t.leads = el("section", { class: "leads" }, el("h4", { text: "Also on that day" }),
      el("ul", {}, list.map((l) => el("li", {}, safeUrl(l.url) ? el("a", { href: l.url, target: "_blank", rel: "noopener", text: l.name }) : l.name))),
      el("p", { class: "hint", text: "Found on the web just now. Check dates and prices at the link." }));
  }

  // ---------- request ----------
  async function send(fields, shown) {
    if (busy && controller) controller.abort();
    controller = new AbortController(); busy = true; note("");
    const body = { ...readForm(), text: "", previous, ...fields, history: history.slice(-4) };
    history.push({ role: "user", text: (fields.text || shown || "").slice(0, 400) });
    const t = newTurn(shown || fields.text);
    t.ask = body.text;
    if (!body.previous && body.text) firstAsk = body.text;
    try {
      const res = await fetch("/api/plan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal: controller.signal });
      if (!res.ok) {
        const msg = await res.json().catch(() => ({}));
        throw new Error(msg.error || (res.status === 422 ? "Some details didn't look right. Check the budget is a number." : "The planner didn't answer. Try again in a moment."));
      }
      const reader = res.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let nl;
        while ((nl = buf.indexOf("\n")) >= 0) { handle(t, buf.slice(0, nl), body); buf = buf.slice(nl + 1); }
      }
      if (buf.trim()) handle(t, buf, body);
    } catch (err) {
      if (err.name === "AbortError") { t.stop(); t.turn.remove(); return; }
      t.turn.insertBefore(el("p", { class: "say error", text: /fetch|network/i.test(err.message) ? "I couldn't reach the planner. Check your connection and try again." : err.message }), t.trace);
    } finally {
      t.stop(); busy = false;
      if (t.leads) t.turn.append(t.leads);
      scrollDown();
    }
  }

  function handle(t, line, body) {
    if (!line.trim()) return;
    let e; try { e = JSON.parse(line); } catch { return; }
    if (e.type === "step") step(t, e);
    else if (e.type === "status") t.say(e.text);
    else if (e.type === "plan") { t.stop(); renderPlan(t, e); }
    else if (e.type === "reply") { t.stop(); renderReply(t, e); }
    else if (e.type === "clarify") { t.stop(); renderClarify(t, e.questions, body); }
    else if (e.type === "leads") renderLeads(t, e.events);
    else if (e.type === "days") renderDays(t, e);
    else if (e.type === "error") { t.turn.insertBefore(el("p", { class: "say error", text: e.message }), t.trace); }
  }

  // ---------- start ----------
  function paintExamples() {
    const box = $("examples"); box.replaceChildren();
    shuffle(config.examples).slice(0, 3).forEach((x) => box.append(el("li", {}, el("button", { type: "button", class: "example", onclick: () => send({ text: x.text }, x.text) },
      el("strong", { text: x.label }), el("span", { text: x.text })))));
  }
  function paintOccasions() {
    const box = $("occasions");
    config.occasions.forEach((o) => box.append(el("button", { type: "button", class: "pill", "aria-pressed": "false", text: o, onclick: (e) => {
      const on = e.currentTarget.getAttribute("aria-pressed") !== "true";
      box.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", "false"));
      e.currentTarget.setAttribute("aria-pressed", String(on)); occasion = on ? o.toLowerCase() : "";
    } })));
  }
  if (location.hash.startsWith("#p=")) {
    readShared(location.hash).then((e) => {
      app.dataset.state = "chat"; hello.remove();
      const turn = el("section", { class: "msg bot" }, el("p", { class: "say", text: "Someone shared this plan with you." }));
      const trace = el("span"); turn.append(trace); thread.append(turn);
      renderPlan({ turn, trace }, e, true);
      turn.append(el("div", { class: "suggest" }, el("button", { type: "button", class: "primary", text: "Plan my own day", onclick: () => { location.hash = ""; location.reload(); } })));
    }).catch(() => note("That shared link looks incomplete. Ask for it again, or plan your own day."));
  }
  else renderSaved();
  fetch("/config.json").then((r) => r.json()).then((c) => {
    config = { ...config, ...c, loader: shuffle(c.loader || config.loader) };
    paintExamples(); paintOccasions();
  }).catch(() => {});
})();
