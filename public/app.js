// Saturday Planner front end: no framework, no build step.
// The plan request streams one JSON event per line; each event updates the trace or the plan as it lands.
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("form"), go = $("go");
  const PRESETS = {
    brief: { text: "Tired but want to do something fun. Food, music and walks.", city: "Bangalore", budget: "2000", hours: "4 hours", mood: "tired but wants to do something fun", interests: ["food", "music", "walks"], constraints: ["vegetarian", "avoid crowded places"] },
    rain: { text: "It's pouring in Mumbai. I want a cosy afternoon with art and good coffee, ₹1500, about 3 hours, indoors only.", city: "", budget: "", hours: "", mood: "", interests: [], constraints: [] },
    cheap: { text: "Delhi, only ₹600 to spend, 3 hours in the evening, like history and street food.", city: "", budget: "", hours: "", mood: "", interests: [], constraints: [] },
    day: { text: "Full day in Pune with a friend, energetic, ₹3000, love books, food and a long walk. Vegetarian.", city: "", budget: "", hours: "", mood: "", interests: [], constraints: [] },
  };
  let controller = null;
  let lastRequest = null;

  // ---------- form helpers ----------
  const chips = (id) => [...$(id).querySelectorAll("button")];
  const chipValues = (id) => chips(id).filter((b) => b.getAttribute("aria-pressed") === "true").map((b) => b.dataset.v);
  chips("interests").concat(chips("constraints")).forEach((b) => {
    b.setAttribute("aria-pressed", "false");
    b.addEventListener("click", () => b.setAttribute("aria-pressed", b.getAttribute("aria-pressed") === "true" ? "false" : "true"));
  });

  function fill(p) {
    $("text").value = p.text || "";
    $("city").value = p.city || ""; $("budget").value = p.budget || ""; $("hours").value = p.hours || "";
    $("mood").value = p.mood || ""; $("start").value = p.start || "";
    chips("interests").forEach((b) => b.setAttribute("aria-pressed", String((p.interests || []).includes(b.dataset.v))));
    chips("constraints").forEach((b) => b.setAttribute("aria-pressed", String((p.constraints || []).includes(b.dataset.v))));
    $("more").open = Boolean(p.city || (p.interests || []).length);
  }
  document.querySelectorAll(".preset").forEach((b) => b.addEventListener("click", () => {
    fill(PRESETS[b.dataset.preset]);
    form.requestSubmit();
  }));

  function readForm() {
    const budget = parseFloat(($("budget").value || "").replace(/[^\d.]/g, ""));
    return {
      text: $("text").value.trim(), city: $("city").value.trim(), budget: Number.isFinite(budget) ? budget : null,
      available_time: $("hours").value.trim(), start_time: $("start").value, mood: $("mood").value.trim(),
      interests: chipValues("interests"), constraints: chipValues("constraints"), answers: {},
    };
  }

  // ---------- rendering ----------
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v; else n.setAttribute(k, v);
    }
    kids.flat().forEach((k) => k != null && n.append(k));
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

  const traceRows = new Map();
  function step(e) {
    let row = traceRows.get(e.id);
    if (!row) {
      row = el("li", { class: "t" }, el("span", { class: "t-icon", "aria-hidden": "true" }),
        el("span", {}, el("span", { class: "t-label" }), " ", el("span", { class: "t-tool" })),
        el("span", { class: "t-ms" }), el("span", { class: "t-detail" }));
      traceRows.set(e.id, row);
      $("trace").append(row);
    }
    row.dataset.status = e.status;
    row.querySelector(".t-label").textContent = e.label;
    row.querySelector(".t-tool").textContent = e.tool ? `(${e.tool})` : "";
    row.querySelector(".t-ms").textContent = e.ms != null ? (e.ms >= 1000 ? (e.ms / 1000).toFixed(1) + "s" : e.ms + "ms") : "";
    row.querySelector(".t-detail").textContent = e.detail || (e.status === "running" ? "Working…" : "");
  }

  function renderPlan(e) {
    const p = e.plan, cur = e.currency;
    $("skeleton").hidden = true;
    $("plan").hidden = false;
    $("planTitle").textContent = p.title || "Your Saturday";
    $("planSummary").textContent = p.summary || "";
    $("costText").textContent = `${money(p.total_cost, cur)} of ${money(e.budget, cur)}`;
    const cb = $("costBar"); cb.style.width = Math.min(100, (p.total_cost / Math.max(1, e.budget)) * 100) + "%"; cb.classList.toggle("over", p.total_cost > e.budget);
    const lim = Math.round(e.hours * 60);
    $("timeText").textContent = `${dur(p.total_minutes)} of ${dur(lim)}`;
    const tb = $("timeBar"); tb.style.width = Math.min(100, (p.total_minutes / Math.max(1, lim)) * 100) + "%"; tb.classList.toggle("over", p.total_minutes > lim + 10);
    $("weather").textContent = p.weather_note || "";

    const list = $("stops"); list.replaceChildren();
    p.stops.forEach((s, i) => {
      if (i > 0) {
        const how = s.travel_cost > 0 ? `${s.travel_min} min ride, about ${money(s.travel_cost, cur)}` : `${s.travel_min} min walk`;
        list.append(el("li", { class: "stop", "aria-hidden": "true" }, el("span"), el("div", { class: "hop", text: how })));
      }
      const link = safeUrl(s.map_url);
      const name = el("h3", { class: "stop-name" }, link ? el("a", { href: link, target: "_blank", rel: "noopener", text: s.title }) : s.title);
      const bits = [s.area, s.category.replace(/_/g, " "), s.cost > 0 ? `about ${money(s.cost, cur)}` : "free"].filter(Boolean);
      const body = el("div", { class: "stop-body" }, name, el("p", { class: "stop-meta", text: bits.join(", ") }), el("p", { class: "stop-why", text: s.why }));
      body.style.setProperty("--sky", skyFor(s.start));
      const more = [];
      if (s.kind === "event" && safeUrl(s.url)) more.push(el("a", { href: s.url, target: "_blank", rel: "noopener", text: "Event details and tickets" }));
      else if (safeUrl(s.url)) more.push(el("a", { href: s.url, target: "_blank", rel: "noopener", text: "Website" }));
      if (s.source && s.source !== "OpenStreetMap") more.push(document.createTextNode(`${more.length ? ". " : ""}From ${s.source}.`));
      if (more.length) body.append(el("p", { class: "stop-note" }, more));
      list.append(el("li", { class: "stop" }, el("div", { class: "stop-time" }, s.start, el("small", { text: `to ${s.end}` })), body));
    });

    const notes = $("notes"); notes.replaceChildren();
    const section = (title, items, cls) => items.length && notes.append(el("div", {}, el("h3", { text: title }), el("ul", {}, items.map((t) => el("li", { class: cls || "", text: t })))));
    section("Why this shape", p.tradeoffs || []);
    if (p.backup) section("Plan B", [p.backup]);
    const issues = (p.issues || []);
    issues.length && notes.append(el("div", {}, el("h3", { text: "Worth checking" }),
      el("ul", {}, issues.map((i) => el("li", { class: `issue-${i.severity}`, text: i.message })))));
    if ((e.assumptions || []).length) notes.append(el("p", { class: "assume", text: e.assumptions.join(" ") + " Add details above to change this." }));
    if (matchMedia("(max-width: 899px)").matches) $("plan").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderClarify(qs) {
    $("skeleton").hidden = true;
    const box = $("clarify"); box.hidden = false; box.replaceChildren(el("h2", { text: "Quick question before I plan" }));
    const answers = {};
    qs.forEach((q) => {
      const input = el("input", { placeholder: "Or type it", "aria-label": q.text });
      input.addEventListener("input", () => { answers[q.id] = input.value; });
      const opts = el("div", { class: "opts" }, q.options.map((o) => {
        const b = el("button", { type: "button", "aria-pressed": "false", text: o });
        b.addEventListener("click", () => {
          b.parentElement.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", "false"));
          b.setAttribute("aria-pressed", "true"); answers[q.id] = o; input.value = "";
          if (qs.length === 1) submit({ ...lastRequest, answers: { ...lastRequest.answers, ...answers } });
        });
        return b;
      }));
      box.append(el("div", { class: "q" }, el("p", { text: q.text }), opts, input));
    });
    const cont = el("button", { type: "button", class: "go", text: "Plan with these answers" });
    cont.addEventListener("click", () => submit({ ...lastRequest, answers: { ...lastRequest.answers, ...answers } }));
    box.append(cont);
  }

  function renderLeads(list) {
    $("leads").hidden = false;
    $("leadList").replaceChildren(...list.map((l) => el("li", {}, safeUrl(l.url) ? el("a", { href: l.url, target: "_blank", rel: "noopener", text: l.name }) : l.name)));
  }

  function renderStats(s) {
    const parts = [`Finished in ${(s.total_ms / 1000).toFixed(1)}s`];
    if (s.llm_calls) parts.push(`${s.llm_calls} model call${s.llm_calls > 1 ? "s" : ""}, ${s.input_tokens + s.output_tokens} tokens${s.cached_tokens ? ` (${s.cached_tokens} cached)` : ""}`);
    else parts.push("no model calls");
    $("stats").textContent = parts.join(". ") + ".";
  }

  // ---------- request ----------
  function reset() {
    traceRows.clear(); $("trace").replaceChildren(); $("stats").textContent = "";
    $("plan").hidden = true; $("clarify").hidden = true; $("leads").hidden = true;
    $("skeleton").hidden = false; $("result").hidden = false; $("formError").hidden = true;
  }

  async function submit(body) {
    if (controller) controller.abort();
    controller = new AbortController();
    lastRequest = body;
    reset();
    go.disabled = true; go.textContent = "Planning…";
    try {
      const res = await fetch("/api/plan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal: controller.signal });
      if (!res.ok) {
        const msg = await res.json().catch(() => ({}));
        throw new Error(msg.error || (res.status === 422 ? "Some details didn't look right. Check the budget is a number." : `The server answered ${res.status}.`));
      }
      const reader = res.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let nl;
        while ((nl = buf.indexOf("\n")) >= 0) { handle(buf.slice(0, nl)); buf = buf.slice(nl + 1); }
      }
      if (buf.trim()) handle(buf);
    } catch (err) {
      if (err.name === "AbortError") return;
      $("skeleton").hidden = true;
      $("formError").textContent = err.message.includes("fetch") ? "Couldn't reach the planner. Check your connection and try again." : err.message;
      $("formError").hidden = false;
    } finally {
      go.disabled = false; go.textContent = "Plan my Saturday";
    }
  }

  function handle(line) {
    if (!line.trim()) return;
    let e; try { e = JSON.parse(line); } catch { return; }
    if (e.type === "step") step(e);
    else if (e.type === "plan") renderPlan(e);
    else if (e.type === "clarify") renderClarify(e.questions);
    else if (e.type === "leads") renderLeads(e.events);
    else if (e.type === "done") renderStats(e.stats);
    else if (e.type === "error") { $("skeleton").hidden = true; $("formError").textContent = e.message; $("formError").hidden = false; }
  }

  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const body = readForm();
    if (!body.text && !body.city && !body.interests.length && !body.mood) {
      $("formError").textContent = "Tell me a little about your Saturday first, or pick an example.";
      $("formError").hidden = false; $("text").focus(); return;
    }
    try { localStorage.setItem("sp:last", JSON.stringify(body)); } catch {}
    submit(body);
  });

  $("traceToggle").addEventListener("click", () => {
    const t = $("traceToggle"), open = t.getAttribute("aria-expanded") === "true";
    t.setAttribute("aria-expanded", String(!open)); $("traceBody").hidden = open;
  });

  try {
    const last = JSON.parse(localStorage.getItem("sp:last") || "null");
    if (last) fill({ ...last, hours: last.available_time, start: last.start_time, budget: last.budget ?? "" });
  } catch {}
})();
