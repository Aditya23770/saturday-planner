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
  function newTurn(userText) {
    app.dataset.state = "chat"; $("newChat").hidden = false;
    if (hello.isConnected) hello.remove();
    thread.append(el("div", { class: "msg user" }, el("p", { text: userText })));
    const turn = el("section", { class: "msg bot", "aria-busy": "true" });
    const status = el("p", { class: "loader" }, el("span", { class: "dot", "aria-hidden": "true" }), el("span", { class: "loader-text", text: config.loader[0] || "Planning" }));
    const trace = el("details", { class: "trace" }, el("summary", { text: "How I planned this" }), el("ol", { class: "trace-list" }));
    turn.append(status, trace);
    thread.append(turn); scrollDown();
    let i = 0;
    const spin = setInterval(() => { i = (i + 1) % config.loader.length; status.querySelector(".loader-text").textContent = config.loader[i]; }, 1800);
    return { turn, status, trace, list: trace.querySelector("ol"), rows: new Map(), stop: () => { clearInterval(spin); status.remove(); turn.removeAttribute("aria-busy"); } };
  }

  function step(t, e) {
    let row = t.rows.get(e.id);
    if (!row) {
      row = el("li", { class: "t" }, el("span", { class: "t-icon", "aria-hidden": "true" }), el("span", { class: "t-label" }), el("span", { class: "t-tool" }), el("span", { class: "t-detail" }));
      t.rows.set(e.id, row); t.list.append(row);
    }
    row.dataset.status = e.status;
    row.querySelector(".t-label").textContent = e.label;
    row.querySelector(".t-tool").textContent = e.tool || "";
    row.querySelector(".t-detail").textContent = e.detail || (e.status === "running" ? "Working…" : "");
  }

  function renderReply(t, e) {
    t.turn.insertBefore(el("p", { class: "say", text: e.text }), t.trace);
    if ((e.suggestions || []).length) t.turn.insertBefore(el("div", { class: "suggest" }, e.suggestions.map((s) => el("button", { type: "button", class: "pill", text: s, onclick: () => send({ text: s }, s) }))), t.trace);
    if (e.kind !== "plan") t.trace.remove();
    history.push({ role: "assistant", text: e.text.slice(0, 400) });
  }

  function renderClarify(t, qs, body) {
    const answers = {};
    const box = el("div", { class: "clarify" }, el("p", { class: "say", text: "Quick question before I plan." }));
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
    t.trace.remove();
  }

  function planText(e) {
    const p = e.plan, cur = e.currency;
    const lines = [`${p.title}${p.day_label ? " (" + p.day_label + ")" : ""}`, ""];
    p.stops.forEach((s) => lines.push(`${s.start}–${s.end}  ${s.title}${s.area ? ", " + s.area : ""}${s.cost ? " (~" + money(s.cost, cur) + ")" : ""}`));
    lines.push("", `About ${money(p.total_cost, cur)} in total, ${dur(p.total_minutes)}.`);
    if (p.backup) lines.push(`Plan B: ${p.backup}`);
    return lines.join("\n");
  }

  function renderPlan(t, e, readOnly = false) {
    const p = e.plan, cur = e.currency, lim = Math.round(e.hours * 60);
    const card = el("article", { class: "plan" });
    if (e.note) card.append(el("p", { class: "say", text: e.note }));
    card.append(el("header", { class: "plan-head" },
      p.day_label && el("p", { class: "when", text: p.day_label + (p.weather_note ? `. ${p.weather_note}` : "") }),
      el("h2", { text: p.title || "Your day" }),
      p.summary && el("p", { class: "plan-summary", text: p.summary }),
      el("div", { class: "meters" },
        meter((p.people || 1) > 1 ? `Spend for ${p.people}` : "Spend", `${money(p.total_cost, cur)} of ${money(e.budget, cur)}`, p.total_cost / Math.max(1, e.budget)),
        meter("Time", `${dur(p.total_minutes)} of ${dur(lim)}`, p.total_minutes / Math.max(1, lim)))));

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
        el("p", { class: "stop-why", text: s.why }));
      const extra = [];
      if (safeUrl(s.url)) extra.push(el("a", { href: s.url, target: "_blank", rel: "noopener", text: s.kind === "event" ? "Event page" : "Website" }));
      if (s.source && s.source !== "OpenStreetMap") extra.push(el("span", { text: `From ${s.source}` }));
      if (!readOnly) extra.push(el("button", { type: "button", class: "link", text: "Swap", onclick: () => send({ text: `Swap ${s.title} for something else` }, `Swap ${s.title} for something else`) }));
      body.append(el("p", { class: "stop-note" }, extra));
      body.style.setProperty("--sky", skyFor(s.start));
      list.append(el("li", { class: "stop" }, el("div", { class: "stop-time" }, s.start, el("small", { text: s.end })), body));
    });
    card.append(list);

    const notes = el("div", { class: "notes" });
    const section = (title, items) => items.length && notes.append(el("div", {}, el("h4", { text: title }), el("ul", {}, items.map((x) => el("li", { text: x })))));
    section("Why this shape", [].concat(p.tradeoffs || []));
    if (p.backup) section("Plan B", [p.backup]);
    section("Worth checking", (p.issues || []).map((i) => i.message));
    if ((e.assumptions || []).length) section("I assumed", e.assumptions);
    if ((p.sources || []).length) notes.append(el("p", { class: "sources", text: p.sources.join(". ") + "." }));
    card.append(notes);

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
      readOnly ? [] : (config.quick_edits || []).map((q) => el("button", { type: "button", class: "pill", text: q, onclick: () => send({ text: q }, q) }))));
    t.turn.insertBefore(card, t.trace);
    if (readOnly) return;

    previous = { prefs: e.prefs || {}, stop_ids: p.stops.map((s) => s.candidate_id), stop_names: p.stops.map((s) => s.title) };
    history.push({ role: "assistant", text: `Plan: ${p.stops.map((s) => s.title).join(", ")}` });
    text.placeholder = "Change something, or plan another day";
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
      t.trace.remove();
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
    else if (e.type === "plan") renderPlan(t, e);
    else if (e.type === "reply") renderReply(t, e);
    else if (e.type === "clarify") renderClarify(t, e.questions, body);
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
