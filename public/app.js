// Saunter front end: no framework, no build step.
// A conversation: each message streams one JSON event per line, and each event updates its own turn as it lands.
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("form"), text = $("text"), thread = $("thread"), app = $("app");
  const INTERESTS = ["food", "music", "walks", "art", "books", "movies", "theatre", "games", "history"];
  const CONSTRAINTS = [["vegetarian", "Vegetarian"], ["vegan", "Vegan"], ["avoid crowded places", "Avoid crowds"], ["indoor only", "Indoors"], ["step-free", "Step-free"]];
  let config = { examples: [], loader: ["Planning"], occasions: [], quick_edits: [] };
  let controller = null, busy = false, reqId = 0;
  const WAIT_NOTE = "Still working on your last question. You can send this once it's done.";
  let history = [];          // [{role, text}], newest last
  // one id per conversation: the server keeps this conversation's memory under it, and nobody else's
  const SESSION_KEY = "saunter.session";
  const makeSession = () => {
    const id = (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2)).replace(/[^A-Za-z0-9_-]/g, "");
    try { sessionStorage.setItem(SESSION_KEY, id); } catch {}
    return id;
  };
  let sessionId = (() => { try { return sessionStorage.getItem(SESSION_KEY) || makeSession(); } catch { return makeSession(); } })();
  let previous = null;       // what the server needs to change the plan on screen
  let coords = null;         // {lat, lon} only after the user allows it
  let occasion = "";
  let firstAsk = "";
  let moodLabels = {};       // mood id to its label, for the line shown when only chips were tapped
  let moods = [];            // ids of the mood chips tapped, at most 3         // the message that started this plan, for saving and planning it again

  // ---------- small helpers ----------
  // "Where your money goes": each category the plan spends on, with a note, then a bar for each against the
  // whole budget, so the split shows at a glance. Built from the plan's own categories, so it changes per trip.
  function moneyBreakdown(p, cur, budget) {
    const rows = (p.budget_breakdown || []).filter((r) => r.amount > 0);
    if (rows.length < 2) return null;
    const whole = Math.max(budget || 0, rows.reduce((a, r) => a + (r.kind === "left" ? 0 : r.amount), 0)) || 1;
    const pct = (v) => Math.max(1, Math.round((v / whole) * 100));
    return el("section", { class: "money", "aria-label": "Where your money goes" },
      el("h3", { text: "Where your money goes" }),
      el("ul", { class: "money-lines" }, rows.map((r) => el("li", { class: `money-line ${r.kind || "spend"}` },
        el("span", { class: "money-label", text: r.label }),
        el("span", { class: "money-amount", text: money(r.amount, cur) }),
        r.note && el("span", { class: "money-note", text: r.note })))),
      el("div", { class: "money-chart", role: "img",
        "aria-label": rows.map((r) => `${r.label} ${pct(r.amount)}%`).join(", ") },
        rows.map((r) => el("div", { class: `money-bar ${r.kind || "spend"}` },
          el("span", { class: "money-bar-label", text: r.label }),
          el("span", { class: "money-track" }, el("span", { class: "money-fill", style: `width:${Math.min(100, pct(r.amount))}%` })),
          el("span", { class: "money-pct", text: `${pct(r.amount)}%` })))),
      el("p", { class: "hint", text: `Shares of your ${money(whole, cur)} budget, for everyone going.` }));
  }

  // what the trip's leftover money could go on: famous food, things the place is known to sell, experiences
  const IDEA_KIND = { food: "Eat", shopping: "Buy", experience: "Do", other: "Try" };
  function spendIdeas(p) {
    const ideas = (p.spend_ideas || []).filter((i) => i && i.title);
    if (!ideas.length) return null;
    return el("section", { class: "ideas", "aria-label": "Worth eating, buying and trying there" },
      el("h3", { text: "Worth eating, buying and trying there" }),
      el("ul", { class: "idea-list" }, ideas.map((i) => el("li", { class: `idea ${i.kind || "other"}` },
        el("span", { class: "idea-kind", text: IDEA_KIND[i.kind] || "Try" }),
        el("span", { class: "idea-body" },
          safeUrl(i.url) ? el("a", { href: safeUrl(i.url), target: "_blank", rel: "noopener", class: "idea-title", text: i.title })
            : el("strong", { class: "idea-title", text: i.title }),
          [i.city, i.where].filter(Boolean).length ? el("span", { class: "idea-where", text: [i.where, i.city].filter(Boolean).join(", ") }) : null,
          i.why ? el("span", { class: "idea-why", text: i.why }) : null,
          i.price_note ? el("span", { class: "idea-price", text: `The page says ${i.price_note}` }) : null)))),
      el("p", { class: "hint", text: "Picked from travel pages for this trip; check prices and hours there." }));
  }

  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (v === false || v == null) continue;   // a false flag (hidden, disabled) means leave it off
      else n.setAttribute(k, v === true ? "" : v);
    }
    kids.flat().forEach((k) => k != null && k !== false && n.append(k));
    return n;
  };
  const { money, dur, totalOf, toggleMood, readLines, applyStory, canSend, sentLine } = window.Logic;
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
      (pos) => { coords = { lat: +pos.coords.latitude.toFixed(4), lon: +pos.coords.longitude.toFixed(4) }; b.setAttribute("aria-pressed", "true"); b.textContent = "Location shared"; },
      () => { b.textContent = "Use my location"; note("Location wasn't shared, so I'll go by the city you type."); },
      { timeout: 8000, maximumAge: 600000 });
  });

  // After a send the bar starts fresh: moods, what it's for and the details clear, so the next message only
  // carries what is picked for it. Answers and follow-ups still carry what was sent; location stays once allowed.
  function clearPicks() {
    moods = []; occasion = "";
    document.querySelectorAll("#moods button, #occasions button, #interests button, #constraints button")
      .forEach((b) => b.setAttribute("aria-pressed", "false"));
    ["city", "day", "budget", "hours", "start"].forEach((id) => { $(id).value = ""; });
    $("moreToggle").setAttribute("aria-expanded", "false"); $("more").hidden = true;
  }

  // One question at a time: Send stays off until the running answer is done or has failed.
  function setBusy(on) { busy = on; $("go").disabled = on; form.setAttribute("aria-busy", String(on)); if (!on && $("formNote").textContent === WAIT_NOTE) note(""); }
  function note(msg) { const n = $("formNote"); n.textContent = msg; n.hidden = !msg; }

  function readForm() {
    const budget = parseFloat(($("budget").value || "").replace(/[^\d.]/g, ""));
    return {
      text: text.value.trim(), city: $("city").value.trim(), day: $("day").value.trim(),
      budget: Number.isFinite(budget) ? budget : null, available_time: $("hours").value.trim(), start_time: $("start").value,
      interests: pressed($("interests")), constraints: pressed($("constraints")), occasion, moods: [...moods],
      ...(coords || {}),
    };
  }

  text.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && matchMedia("(hover: hover)").matches) { e.preventDefault(); form.requestSubmit(); }
  });
  text.addEventListener("input", () => { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight, 180) + "px"; });

  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    if (busy) { note(WAIT_NOTE); return; }   // keep what they typed for when the answer lands
    const body = readForm();
    if (!canSend(body)) { note("Tell me a little about your day first, or tap a mood or an example."); text.focus(); return; }
    note("");
    send(body, sentLine(body, moodLabels));
    text.value = ""; text.style.height = "";
    clearPicks();
  });

  $("newChat").addEventListener("click", () => {
    if (controller) controller.abort();
    reqId++; setBusy(false);   // a fresh chat may start at once; the old request can't unlock the new one
    history = []; previous = null; firstAsk = ""; sessionId = makeSession(); renderSaved(); thread.replaceChildren($("hello") || hello); app.dataset.state = "empty"; $("newChat").hidden = true;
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
      heard = true; queued = text;
      const wait = Math.max(0, 900 - (Date.now() - last));
      clearTimeout(timer);
      if (!wait) { line.textContent = text; last = Date.now(); return; }
      timer = setTimeout(() => { line.textContent = queued; last = Date.now(); }, wait);
    };
    return { turn, status, trace: anchor, say: show, last: () => queued || line.textContent, stop: () => { clearInterval(spin); clearTimeout(timer); status.hidden = true; status.remove(); turn.removeAttribute("aria-busy"); } };
  }

  // a running step shows a warm, everyday line for that kind of work, never the step's own name
  function step(t, e) { if (e.status === "running") t.say(Logic.friendlyLine(e, t.last())); }

  function renderReply(t, e) {
    t.turn.insertBefore(el("p", { class: "say", text: e.text }), t.trace);
    if ((e.suggestions || []).length) t.turn.insertBefore(el("div", { class: "suggest" }, e.suggestions.map((s) => el("button", { type: "button", class: "pill", text: s, onclick: () => send({ text: s }, s) }))), t.trace);
    history.push({ role: "assistant", text: e.text.slice(0, 400) });
  }

  // Quick questions. The answer rules live in clarify.js: one answer per question, a second tap clears it,
  // typing replaces a picked option, and the questions lock once sent.
  function renderClarify(t, qs, body) {
    const C = window.Clarify;
    let state = C.create(qs);
    const box = el("div", { class: "clarify" }, el("p", { class: "say", text: qs.length > 1 ? "A few quick questions so the plan fits." : "One quick question so the plan fits." }));
    const views = [];
    const goBtn = el("button", { type: "button", class: "primary", text: qs.length > 1 ? "Plan with these" : "Plan with this", disabled: "" });
    const paint = () => {
      const bad = C.problems(state);
      views.forEach(({ q, buttons, input, hint }) => {
        buttons.forEach((b) => { b.setAttribute("aria-pressed", String(C.isPicked(state, q.id, b.dataset.v))); if (state.sent) b.disabled = true; });
        if (state.sent) input.readOnly = true;
        hint.textContent = bad[q.id] || ""; hint.hidden = !bad[q.id];
        input.setAttribute("aria-invalid", String(Boolean(bad[q.id])));
      });
      goBtn.disabled = !C.ready(state);
      if (state.sent) { goBtn.textContent = "Sent"; box.classList.add("sent"); }
    };
    const go = () => {
      if (!C.ready(state)) return;
      const out = C.request(state, body);
      const said = Object.values(C.answers(state)).join(", ");
      state = C.send(state); paint();
      send(out, said);
    };
    qs.forEach((q) => {
      const kind = q.id === "budget" ? { inputmode: "numeric", placeholder: "Or type an amount" } : { placeholder: "Or type it" };
      const input = el("input", { ...kind, "aria-label": q.text, maxlength: "200" });
      const hint = el("p", { class: "hint", role: "status", hidden: "" });
      input.addEventListener("input", () => { state = C.type(state, q.id, input.value); paint(); });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } });
      const buttons = q.options.map((o) => el("button", { type: "button", class: "pill", "aria-pressed": "false", "data-v": o, text: o, onclick: () => {
        state = C.pick(state, q.id, o);
        if (C.isPicked(state, q.id, o)) input.value = "";
        paint();
        if (qs.length === 1 && C.ready(state)) go();
      } }));
      views.push({ q, buttons, input, hint });
      box.append(el("div", { class: "q", role: "group", "aria-label": q.text }, el("p", { text: q.text }), el("div", { class: "opts" }, buttons), input, hint));
    });
    goBtn.addEventListener("click", go);
    box.append(goBtn);
    t.turn.insertBefore(box, t.trace);
    paint();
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
    t.options = options; t.shown = 0;
    t.refresh = () => show(t.shown);
    const show = (i) => (t.shown = i, slot.replaceChildren(planCard(t, { ...e, plan: options[i] }, readOnly, (np) => {
      options[i] = np; show(i);
      const tab = wrap.querySelectorAll(".option")[i];
      if (tab) tab.querySelector("span").textContent = `${money(totalOf(np), e.currency)}, ${dur(np.total_minutes)}`;
    })));
    show(0);
    if (!readOnly) history.push({ role: "assistant", text: `Plans: ${options.map((o) => o.label || o.title).join("; ")}` });
  }

  function planCard(t, e, readOnly, onChange) {
    const p = e.plan, cur = e.currency, lim = Math.round(e.hours * 60);
    const card = el("article", { class: "plan" });
    const spend = totalOf(p);
    card.append(el("header", { class: "plan-head" },
      p.day_label && el("p", { class: "when", text: p.day_label + (p.weather_note ? `. ${p.weather_note}` : "") }),
      el("h2", { text: p.title || "Your day" }),
      el("p", { class: "plan-summary", text: p.summary || "", hidden: !p.summary }),
      el("div", { class: "meters" },
        meter((p.people || 1) > 1 ? `Spend for ${p.people}` : "Spend", `${money(spend, cur)} of ${money(e.budget, cur)}`, spend / Math.max(1, e.budget)),
        (p.weeks || []).length ? meter("Weeks", `${p.weeks.length} planned`, 0)
        : (p.extra_days || []).length && !p.trip ? meter("Days", `${p.extra_days.length + 1} planned`, 0)
        : p.trip ? meter("Out for", p.trip.back_by ? `${p.trip.leave_at} to ${p.trip.back_by}` : `${p.trip.nights + 1} days`, 0)
          : meter("Time", `${dur(p.total_minutes)} of ${dur(lim)}`, p.total_minutes / Math.max(1, lim)))));
    if ((p.overview || []).length) {
      card.append(el("div", { class: "drive overview" },
        el("p", {}, el("strong", { text: p.overview[0] })),
        ...p.overview.slice(1).map((line) => el("p", { class: "hint", text: line }))));
    }
    if ((p.weeks || []).length) {
      card.append(el("div", { class: "weeks" },
        ...p.weeks.map((w) => el("section", { class: "week" },
          el("p", { class: "week-when", text: `Week ${w.week}, ${w.dates}${w.base ? `, staying in ${w.base}` : ""}` }),
          el("h3", { text: w.title }),
          (w.highlights || []).length ? el("p", { text: w.highlights.join(", ") }) : null,
          w.note && el("p", { class: "hint", text: w.note }),
          w.week > 1 && w.cost ? el("p", { class: "hint", text: `Things to do about ${money(w.cost, cur)}` }) : null))));
    }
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
    if (p.journey) {
      const j = p.journey, way = { flight: "Fly", train: "Train", bus: "Bus", car: "Drive" };
      const others = (j.others || []).map((o) => `${way[o.mode]} about ${dur(o.minutes)}, ${money(o.fare_low, cur)} to ${money(o.fare_high, cur)} each way`);
      card.append(el("div", { class: "drive journey" },
        el("p", {}, el("strong", { text: `${way[j.mode]} from ${j.origin}, about ${dur(j.minutes)} door to door` }),
          j.from_hub ? ` ${j.from_hub}${j.to_hub ? ` to ${j.to_hub}` : ""}.` : ""),
        el("p", { class: "drive-costs", text: (p.people || 1) > 1 ? `About ${money(j.fare_low, cur)} to ${money(j.fare_high, cur)} a person each way, ${money(j.round_trip_total, cur)} there and back for all ${p.people} of you.` : `About ${money(j.fare_low, cur)} to ${money(j.fare_high, cur)} each way, ${money(j.round_trip_total, cur)} there and back.` }),
        j.why && el("p", { class: "hint", text: j.why }),
        others.length ? el("p", { class: "hint", text: `Other ways: ${others.join("; ")}.` }) : null,
        j.note && el("p", { class: "hint", text: j.note })));
    }
    if (p.stay) {
      const st = p.stay;
      card.append(el("div", { class: "drive stay" },
        el("p", {}, el("strong", { text: `Stay: ${st.name}` }), st.area ? `, ${st.area}` : "",
          st.km_to_stops >= 1 ? `, ${st.km_to_stops} km from the stops.` : st.km_to_stops > 0 ? ", close to the stops." : "."),
        el("p", { class: "drive-costs", text: `About ${money(st.per_night, cur)} a night, ${money(st.total, cur)} for ${st.nights} night${st.nights > 1 ? "s" : ""}.` }),
        st.note && el("p", { class: "hint", text: st.note })));
    }
    if (p.essentials) {
      card.append(el("div", { class: "drive essentials" },
        el("p", { class: "drive-costs", text: `Day-to-day basics (local transport, breakfast, water${p.abroad ? ", a local SIM" : ""}): about ${money(p.essentials, cur)} for the whole trip.` })));
    }
    card.append(stopList(p, cur, readOnly, e, onChange));
    (p.extra_days || []).forEach((d) => card.append(el("section", { class: "day-two" },
      d.day_label && el("p", { class: "when", text: d.day_label + (d.weather_note ? `. ${d.weather_note}` : "") }),
      el("h3", { text: d.title }), d.summary && el("p", { class: "plan-summary", text: d.summary }), stopList(d, cur, true, e))));
    if (p.backup) card.append(el("p", { class: "planb" }, el("strong", { text: "If it rains or a place is full: " }), p.backup));
    const moneyCard = moneyBreakdown(p, cur, e.budget);
    if (moneyCard) card.append(moneyCard);
    const ideasCard = spendIdeas(p);
    if (ideasCard) card.append(ideasCard);

    // the reasoning is there for anyone who wants it, folded away for everyone else
    const notes = el("div", { class: "notes" });
    const section = (title, items) => items.length && notes.append(el("div", {}, el("h4", { text: title }), el("ul", {}, items.map((x) => el("li", { text: x })))));
    section("Why this shape", [].concat(p.tradeoffs || []));
    section("Worth checking", (p.issues || []).map((i) => i.message));
    if ((e.assumptions || []).length) section("I assumed", e.assumptions);
    const said = (p.sources || []).filter((x) => !/^https?:\/\//.test(x));
    const pages = (p.sources || []).filter((x) => /^https:\/\//.test(x));
    if (said.length) notes.append(el("p", { class: "sources", text: said.join(". ") + "." }));
    if (pages.length) notes.append(el("p", { class: "sources" }, "Pages read: ",
      ...pages.map((u, i) => [i ? ", " : "", el("a", { href: u, target: "_blank", rel: "noopener", text: u.replace(/^https:\/\/(www\.)?/, "").split("/")[0] })]).flat()));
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
    if (!readOnly && (e.nudges || []).length && p === (e.options || [e.plan])[0]) {
      // a "what if": one change the person could make for a better plan; a tap sends it as their next message
      card.append(el("div", { class: "whatif" }, el("p", { class: "whatif-title", text: "What if" }),
        e.nudges.map((n) => el("button", { type: "button", class: "pill whatif-pill", text: n.text,
          onclick: () => send(n.fresh ? { text: n.ask, previous: null } : { text: n.ask }, n.ask) }))));
    }
    card.append(el("div", { class: "suggest" }, keep, share, cal,
      readOnly || p.trip ? [] : (config.quick_edits || []).map((q) => el("button", { type: "button", class: "pill", text: q, onclick: () => send({ text: q }, q) }))));
    if (!readOnly) {
      // the plan on screen is the one a follow-up changes
      previous = { prefs: e.prefs || {}, stop_ids: p.stops.map((s) => s.candidate_id), stop_names: p.stops.map((s) => s.title),
        days: [p, ...(p.extra_days || [])].slice(0, 15).map((d) => (d.stops || []).slice(0, 8).map((s) => String(s.title || "").slice(0, 90))) };
      text.placeholder = "Change something, or plan another day";
    }
    return card;
  }

  function stopList(p, cur, readOnly, e, onChange) {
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
        s.speciality && el("p", { class: "stop-known" }, el("strong", { text: "Known for " }), s.speciality.replace(/^known for /i, "").replace(/^./, (c) => c.toLowerCase())),
        s.timing_note && el("p", { class: "stop-when", text: s.timing_note }),
        el("p", { class: "stop-why", "data-why": s.candidate_id, text: s.why || "", hidden: !s.why }));
      const extra = [];
      if (safeUrl(s.url)) extra.push(el("a", { href: s.url, target: "_blank", rel: "noopener", text: s.kind === "event" ? "Event page" : "Website" }));
      const alts = (s.alternatives || []).filter((a) => a && a.id);
      const canSwap = !readOnly && !p.trip && onChange && s.place && alts.length;
      let picker = null;
      if (!readOnly && !p.trip) {
        extra.push(el("button", { type: "button", class: "link", text: "Swap", "aria-expanded": "false", onclick: (ev) => {
          if (!canSwap) return send({ text: `Swap ${s.title} for something else` }, `Swap ${s.title} for something else`);
          const open = ev.currentTarget.getAttribute("aria-expanded") === "true";
          ev.currentTarget.setAttribute("aria-expanded", String(!open)); picker.hidden = open;
        } }));
        extra.push(el("button", { type: "button", class: "link", text: "Not for me", onclick: () => {
          addAvoid(s.title);
          if (canSwap) swapStop(p, i, alts[0], e, onChange, body);
          else send({ text: `Swap ${s.title} for something else` }, `Not ${s.title}`);
        } }));
      }
      if (extra.length) body.append(el("p", { class: "stop-note" }, extra));
      if (canSwap) {
        picker = el("div", { class: "alts", hidden: "" }, el("p", { class: "hint", text: "Swap it for" }),
          alts.map((a) => el("button", { type: "button", class: "alt", onclick: () => swapStop(p, i, a, e, onChange, body) },
            el("strong", { text: a.name }),
            el("span", { text: [a.area, a.category.replace(/_/g, " "), a.cost_pp > 0 ? `about ${money(a.cost_pp, cur)}${each}` : "free"].filter(Boolean).join(", ") }))));
        body.append(picker);
      }
      body.style.setProperty("--sky", skyFor(s.start));
      list.append(el("li", { class: "stop" }, el("div", { class: "stop-time" }, s.start, el("small", { text: s.end })), body));
    });
    return list;
  }

  // ---------- swap one stop: re-timed by the server with no model call ----------
  const mins = (hhmm) => parseInt(hhmm.slice(0, 2), 10) * 60 + parseInt(hhmm.slice(3), 10);
  async function swapStop(p, i, alt, e, onChange, body) {
    body.classList.add("busy");
    const old = p.stops[i];
    const stops = p.stops.map((s, k) => {
      const place = k === i ? alt : s.place;
      const alternatives = (k === i ? [...(s.alternatives || []).filter((a) => a.id !== alt.id), s.place] : (s.alternatives || [])).slice(0, 3);
      const minutes = k === i ? Math.max(30, Math.min(alt.duration_min || 60, mins(s.end) - mins(s.start) + 30)) : mins(s.end) - mins(s.start);
      return { place, minutes: Math.max(10, minutes), why: k === i ? "" : s.why, alternatives };
    });
    try {
      const res = await fetch("/api/reschedule", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prefs: e.prefs || {}, city: (e.prefs && e.prefs.city) || "", stops }) });
      const out = await res.json();
      if (!res.ok) throw new Error(out.error || "That swap didn't work. Try again.");
      const np = out.plan;
      const rename = (x) => (x || "").split(old.title).join(alt.name);
      onChange({ ...p, stops: np.stops, total_cost: np.total_cost, total_minutes: np.total_minutes, issues: np.issues,
                 summary: rename(p.summary), backup: rename(p.backup), leave_by: "" });
    } catch (err) {
      body.classList.remove("busy");
      body.append(el("p", { class: "say error", text: err.message }));
    }
  }
  const AVOID_KEY = "saunter.avoid";
  const loadAvoid = () => { try { return JSON.parse(localStorage.getItem(AVOID_KEY)) || []; } catch { return []; } };
  function addAvoid(name) {
    try { localStorage.setItem(AVOID_KEY, JSON.stringify([name, ...loadAvoid().filter((n) => n !== name)].slice(0, 30))); } catch {}
  }

  // ---------- saved plans: kept in this browser only ----------
  const SAVED_KEY = "saunter.saved";
  const loadSaved = () => { try { return JSON.parse(localStorage.getItem(SAVED_KEY)) || []; } catch { return []; } };
  const storeSaved = (list) => { try { localStorage.setItem(SAVED_KEY, JSON.stringify(list.slice(0, 6))); } catch {} };
  function savePlan(e, ask) {
    const p = e.plan, item = { id: Date.now(), ask, title: p.title || "Your day", day: p.day_label || "",
      e: { plan: p, currency: e.currency, budget: e.budget, hours: e.hours, date: e.date || e.prefs?.date || "",
           city: e.prefs?.city || "" } };
    storeSaved([item, ...loadSaved().filter((x) => !(x.title === item.title && x.day === item.day))]);
  }
  function renderSaved() {
    hello.querySelector(".saved")?.remove();
    hello.querySelector(".hidden-places")?.remove();
    const avoid = loadAvoid();
    if (avoid.length) hello.append(el("p", { class: "hidden-places hint" },
      `${avoid.length} place${avoid.length > 1 ? "s" : ""} you said weren't for you won't come up again. `,
      el("button", { type: "button", class: "link", text: "Show them again", onclick: () => {
        try { localStorage.removeItem(AVOID_KEY); } catch {} renderSaved(); } })));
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
    const actions = el("div", { class: "suggest" });
    const stops = (x.e.plan.stops || []).filter((s) => s.place);
    if (x.e.city && x.e.date && stops.length === x.e.plan.stops.length) {
      const result = el("div", { class: "recheck", "aria-live": "polite" });
      actions.append(el("button", { type: "button", class: "pill", text: "Check again", onclick: async (ev) => {
        ev.currentTarget.disabled = true; ev.currentTarget.textContent = "Checking…";
        try {
          const res = await fetch("/api/recheck", { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ city: x.e.city, date: x.e.date, stops: stops.map((s) => ({ place: s.place, start: s.start, end: s.end })) }) });
          const out = await res.json();
          if (!res.ok) throw new Error(out.error || "Couldn't check right now.");
          result.replaceChildren(el("p", { class: out.ok ? "say" : "say warn", text: out.ok ? `Still looks good. ${out.weather}` : out.weather }),
            out.notes.length ? el("ul", {}, out.notes.map((n) => el("li", { text: n }))) : null);
        } catch (err) { result.replaceChildren(el("p", { class: "say error", text: err.message })); }
        ev.target.textContent = "Check again"; ev.target.disabled = false;
      } }));
      turn.append(result);
    }
    if (x.ask) actions.append(el("button", { type: "button", class: "primary", text: "Plan this again",
      onclick: () => send({ text: x.ask, day: "" }, "Plan this again") }));
    if (actions.childElementCount) turn.append(actions);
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
    // a shared link carries what the reader sees, not the swap data, so it stays short
    const plan = { ...e.plan, stops: e.plan.stops.map(({ place, alternatives, ...s }) => s) };
    const data = new TextEncoder().encode(JSON.stringify({ plan, currency: e.currency, budget: e.budget, hours: e.hours, date: e.date || e.prefs?.date || "" }));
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
    t.leads = el("section", { class: "leads" }, el("h4", { text: "More to explore" }),
      el("p", { class: "hint", text: "A few extra ideas around your dates. Open each one on its own site for prices, timings and the latest details." }),
      el("ul", {}, list.map((l) => { const n = Logic.leadName(l.name, l.url); return el("li", {}, safeUrl(l.url) ? el("a", { href: l.url, target: "_blank", rel: "noopener", text: n }) : n); })));
  }

  // ---------- request ----------
  async function send(fields, shown) {
    if (busy) { note(WAIT_NOTE); return; }
    const mine = ++reqId;
    controller = new AbortController(); setBusy(true); note("");
    const body = { ...readForm(), text: "", previous, ...fields, history: history.slice(-6), avoid: loadAvoid(), session_id: sessionId };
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
        const out = readLines(buf + dec.decode(value, { stream: true }));
        buf = out.rest;
        out.events.forEach((ev) => handle(t, ev, body));
      }
      readLines(buf + "\n").events.forEach((ev) => handle(t, ev, body));
    } catch (err) {
      if (err.name === "AbortError") { t.stop(); t.turn.remove(); return; }
      t.turn.insertBefore(el("p", { class: "say error", text: /fetch|network/i.test(err.message) ? "I couldn't reach the planner. Check your connection and try again." : err.message }), t.trace);
    } finally {
      t.stop(); if (mine === reqId) setBusy(false);
      if (t.leads) t.turn.append(t.leads);
      scrollDown();
    }
  }

  // The writer agent streams its words; they replace the planner's short ones as they arrive.
  function writeInto(t, e) {
    if (!t.options || t.shown !== 0 || !e.delta) return;   // only the first plan is written up
    const card = t.turn.querySelector(".plan");
    if (!card) return;
    let node = null;
    if (e.field === "summary") node = card.querySelector(".plan-summary");
    else if (e.field === "why") node = [...card.querySelectorAll(".stop-why")].find((n) => n.dataset.why === e.id) || null;
    if (!node) return;
    t.written = t.written || new Set();
    const key = `${e.field}:${e.id || ""}`;
    if (!t.written.has(key)) { t.written.add(key); node.textContent = ""; node.classList.add("writing"); }
    node.hidden = false;
    node.textContent += e.delta;
  }
  function applyStoryTo(t, e) {
    if (!t.options || !t.options.length) return;
    t.options[0] = applyStory(t.options[0], e);
    if (t.shown === 0) t.refresh();   // the final words, folded notes and plan B included
  }

  function handle(t, e, body) {
    if (e.type === "step") step(t, e);
    else if (e.type === "status") t.say(e.text);
    else if (e.type === "plan") { t.stop(); renderPlan(t, e); }
    else if (e.type === "reply") { t.stop(); renderReply(t, e); }
    else if (e.type === "clarify") { t.stop(); renderClarify(t, e.questions, body); }
    else if (e.type === "leads") renderLeads(t, e.events);
    else if (e.type === "days") renderDays(t, e);
    else if (e.type === "write") writeInto(t, e);
    else if (e.type === "story") applyStoryTo(t, e);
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
  // Moods: what kind of day, up to 3. A tap picks, a second tap clears, a fourth pick is held back with a note.
  function paintMoods(list) {
    const box = $("moods");
    if (!list.length) return;
    list.forEach((m) => { moodLabels[m.id] = m.label; });
    box.replaceChildren(...list.map((m) => el("button", { type: "button", class: "chip mood", "data-v": m.id, "aria-pressed": "false",
      title: m.description, text: m.label, onclick: (e) => {
        const out = toggleMood(moods, m.id, 3);
        if (out.refused) { note("Pick up to 3 moods. Tap one to clear it."); return; }
        moods = out.list;
        note(""); e.currentTarget.setAttribute("aria-pressed", String(moods.includes(m.id)));
      } })));
    box.hidden = false;
  }
  fetch("/api/moods").then((r) => r.json()).then((d) => paintMoods(d.moods || [])).catch(() => {});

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
