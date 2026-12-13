// Front end to back end QA: loads the real page in jsdom, clicks like a person, and talks to a running server.
// Run: QA_BASE=http://localhost:8000 node tests/e2e/qa.mjs   (needs jsdom: npm i -D jsdom)
// Each case prints PASS or FAIL with what it saw. Exit code 1 if any case fails.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(process.env.JSDOM_FROM || import.meta.url);
const { JSDOM } = require("jsdom");
const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "public");
const BASE = process.env.QA_BASE || "http://localhost:8000";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function page({ geo = null } = {}) {
  const html = readFileSync(join(ROOT, "index.html"), "utf8").replace(/<script src="\/([a-z]+\.js)" defer><\/script>/g, "");
  const dom = new JSDOM(html, { url: BASE + "/", runScripts: "outside-only", pretendToBeVisual: true });
  const w = dom.window;
  const sent = [];
  w.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u === "/config.json" || u.endsWith("/config.json")) {
      return new Response(readFileSync(join(ROOT, "config.json")), { headers: { "content-type": "application/json" } });
    }
    if (u.includes("/api/plan")) sent.push(JSON.parse(opts.body));
    const { signal, ...rest } = opts;
    return fetch(new URL(u, BASE), rest);
  };
  w.matchMedia = (q) => ({ matches: q.includes("hover: hover"), addEventListener() {}, removeEventListener() {} });
  w.scrollTo = () => {};
  w.TextDecoder = TextDecoder;
  w.AbortController = AbortController;
  Object.defineProperty(w.navigator, "geolocation", { value: geo ? {
    getCurrentPosition: (ok) => setTimeout(() => ok({ coords: { latitude: geo[0], longitude: geo[1] } }), 5),
  } : undefined });
  if (!w.HTMLFormElement.prototype.requestSubmit) {
    w.HTMLFormElement.prototype.requestSubmit = function () { this.dispatchEvent(new w.Event("submit", { cancelable: true })); };
  }
  for (const f of ["logic.js", "clarify.js", "app.js"]) w.eval(readFileSync(join(ROOT, f), "utf8"));
  w.document.dispatchEvent(new w.Event("DOMContentLoaded"));
  const $ = (s) => w.document.querySelector(s);
  const $$ = (s) => [...w.document.querySelectorAll(s)];
  // wait for moods and occasions to paint
  for (let i = 0; i < 100 && !$$("#moods button").length; i++) await sleep(50);
  const until = async (fn, ms = 60000) => { const t = Date.now(); while (Date.now() - t < ms) { const v = fn(); if (v) return v; await sleep(100); } return null; };
  const click = (el) => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const submit = () => $("#go").click();
  const settled = () => until(() => !$(".msg.bot[aria-busy=true]") && $(".msg.bot"));
  return { w, $, $$, sent, click, submit, until, settled, note: () => ($("#formNote").hidden ? "" : $("#formNote").textContent),
    lastBot: () => $$(".msg.bot").at(-1), userBubbles: () => $$(".msg.user p").map((p) => p.textContent) };
}

const results = [];
async function check(name, fn) {
  try { const why = await fn(); results.push([why === true || why === undefined, name, why === true ? "" : why || ""]); }
  catch (e) { results.push([false, name, e.message]); }
}
const mood = (P, label) => P.$$("#moods button").find((b) => b.textContent === label);
const occ = (P, label) => P.$$("#occasions button").find((b) => b.textContent === label);
const pressed = (b) => b.getAttribute("aria-pressed") === "true";

await check("Empty send shows a note and sends nothing", async () => {
  const P = await page(); P.submit(); await sleep(200);
  return P.sent.length === 0 && /Tell me/.test(P.note()) || `sent=${P.sent.length} note=${P.note()}`;
});

await check("Mood chip: tap picks, second tap clears", async () => {
  const P = await page(); const b = mood(P, "Slow and quiet");
  P.click(b); const on = pressed(b); P.click(b); const off = !pressed(b);
  return on && off || `on=${on} off=${off}`;
});

await check("Mood chip: a fourth pick is refused with a note", async () => {
  const P = await page();
  ["Slow and quiet", "Food trail", "Date day", "Out in nature"].forEach((l) => P.click(mood(P, l)));
  const n = P.$$("#moods button[aria-pressed=true]").length;
  return n === 3 && /up to 3/.test(P.note()) || `picked=${n} note=${P.note()}`;
});

await check("Occasion: one at a time, tap again clears", async () => {
  const P = await page(); P.click(occ(P, "Date")); P.click(occ(P, "Friends"));
  const one = P.$$("#occasions button[aria-pressed=true]").map((b) => b.textContent).join();
  P.click(occ(P, "Friends")); const none = P.$$("#occasions button[aria-pressed=true]").length;
  return one === "Friends" && none === 0 || `one=${one} none=${none}`;
});

await check("Mood only, no text: sends, shows the mood, asks for the city", async () => {
  const P = await page(); P.click(mood(P, "Sunrise and views")); P.submit();
  await P.settled();
  const qs = P.lastBot().querySelectorAll(".clarify .q").length;
  return P.sent.length === 1 && P.sent[0].moods.length === 1 && P.userBubbles()[0] === "Sunrise and views" && qs > 0
    || `sent=${P.sent.length} bubble=${P.userBubbles()[0]} questions=${qs}`;
});

await check("Occasion only, no text: sends and asks what is missing", async () => {
  const P = await page(); P.click(occ(P, "Family")); P.submit(); await P.settled();
  return P.sent[0]?.occasion === "family" && P.lastBot().querySelector(".clarify") ? true : `sent=${JSON.stringify(P.sent[0] || {}).slice(0, 120)}`;
});

await check("Mood plus occasion, answer the questions by tapping: a plan arrives", async () => {
  const P = await page(); P.click(occ(P, "Date")); P.click(mood(P, "Slow and quiet")); P.submit(); await P.settled();
  for (let round = 0; round < 3 && P.lastBot().querySelector(".clarify:not(.sent)"); round++) {
    P.lastBot().querySelectorAll(".clarify .q").forEach((q) => P.click(q.querySelector(".opts button")));
    const go = P.lastBot().querySelector(".clarify button.primary");
    if (go && !go.disabled) P.click(go);
    await sleep(300); await P.settled();
  }
  const plan = P.lastBot().querySelector(".plan");
  const last = P.sent.at(-1) || {};
  return !!plan && last.moods?.length === 1 && last.occasion === "date" && Object.keys(last.answers || {}).length > 0
    || `plan=${!!plan} sends=${P.sent.length} last=${JSON.stringify(last).slice(0, 160)}`;
});

await check("Location only: no city question", async () => {
  const P = await page({ geo: [12.9716, 77.5946] }); P.click(P.$("#locate")); await sleep(50);
  const near = P.$("#locate").textContent; P.click(mood(P, "Food trail")); P.submit(); await P.settled();
  const ids = [...P.lastBot().querySelectorAll(".clarify .q")].map((q) => q.getAttribute("aria-label")).join("|");
  return near === "Location shared" && P.sent[0].lat && !/city/i.test(ids) || `near=${near} lat=${P.sent[0]?.lat} qs=${ids}`;
});

await check("Location alone: asks what kind of day before planning", async () => {
  const P = await page({ geo: [12.9716, 77.5946] }); P.click(P.$("#locate")); await sleep(50); P.submit(); await P.settled();
  const ids = [...P.lastBot().querySelectorAll(".clarify .q")].map((q) => q.getAttribute("aria-label")).join("|");
  const plan = P.lastBot().querySelector(".plan");
  return P.sent[0]?.lat && /kind of day/i.test(ids) && !/city/i.test(ids) && !plan || `lat=${P.sent[0]?.lat} qs=${ids} plan=${!!plan}`;
});

await check("Everything picked: plans straight away with no questions", async () => {
  const P = await page({ geo: [12.97, 77.59] }); P.click(P.$("#locate")); await sleep(50);
  ["Food trail", "Slow and quiet", "Books and coffee"].forEach((m) => P.click(mood(P, m)));
  P.click([...P.$("#occasions").querySelectorAll("button")].find((b) => b.textContent === "Friends"));
  P.click(P.$("#moreToggle")); P.$("#city").value = "Bangalore"; P.$("#day").value = "Saturday";
  P.$("#budget").value = "3000"; P.$("#hours").value = "6 hours"; P.$("#start").value = "10:00";
  P.$("#interests").querySelectorAll("button").forEach((b) => P.click(b));
  P.$("#constraints").querySelectorAll("button").forEach((b) => P.click(b));
  P.submit(); await P.settled();
  const qs = P.lastBot().querySelectorAll(".clarify .q").length, plan = !!P.lastBot().querySelector(".plan");
  return plan && qs === 0 || `plan=${plan} questions=${qs}`;
});

await check("Location button stays until it is turned on", async () => {
  const P = await page({ geo: [12.97, 77.59] });
  P.w.document.head.append(Object.assign(P.w.document.createElement("style"), { textContent: readFileSync(join(ROOT, "styles.css"), "utf8") }));
  const shown = () => P.w.getComputedStyle(P.$("#locate")).display !== "none";
  P.$("#text").value = "Pune, Saturday, 4 hours, 2000, food"; P.submit(); await P.settled();
  P.$("#text").value = "Make it cheaper"; P.submit(); await P.settled();
  const shownInChat = P.$(".app").dataset.state === "chat" && shown();
  P.click(P.$("#locate")); await sleep(50);
  const hiddenOnceOn = !shown();
  return shownInChat && hiddenOnceOn || `shown=${shownInChat} hiddenOnceOn=${hiddenOnceOn}`;
});

await check("Picks clear after a send, answers still carry them, and can be picked again", async () => {
  const P = await page();
  P.click(mood(P, "Food trail")); P.click(occ(P, "Friends")); P.click(P.$("#moreToggle")); P.$("#budget").value = "1500";
  P.click(P.$$("#interests button")[0]);
  P.submit(); await sleep(50);
  const cleared = !P.$$("#moods button, #occasions button, #interests button").some(pressed) && P.$("#budget").value === "" && P.$("#more").hidden;
  await P.settled();
  for (const q of P.lastBot().querySelectorAll(".clarify .q")) { const b = q.querySelector("button.pill"); if (b) P.click(b); }
  const go = P.lastBot().querySelector(".clarify button.primary"); if (go && !go.disabled) P.click(go);
  await sleep(300); await P.settled();
  const ans = P.sent[1] || {};
  const carried = ans.moods?.[0] === "food_trail" && ans.occasion === "friends" && ans.budget === 1500;
  P.$("#text").value = "Somewhere quieter"; P.submit(); await sleep(50);
  const follow = P.sent.at(-1) || {};
  const freshFollow = !(follow.moods || []).length && !follow.occasion && follow.budget == null && !!follow.previous;
  P.click(mood(P, "Slow and quiet")); const again = pressed(mood(P, "Slow and quiet"));
  return cleared && carried && freshFollow && again
    || "cleared=" + cleared + " carried=" + carried + " " + JSON.stringify(ans).slice(0, 160) + " fresh=" + freshFollow + " again=" + again;
});

await check("Location tap twice turns it off again", async () => {
  const P = await page({ geo: [12.97, 77.59] }); P.click(P.$("#locate")); await sleep(50); P.click(P.$("#locate"));
  P.click(mood(P, "Food trail")); P.submit(); await sleep(100);
  return P.$("#locate").textContent === "Use my location" && P.sent[0] && P.sent[0].lat == null || `label=${P.$("#locate").textContent} lat=${P.sent[0]?.lat}`;
});

await check("Details only (city and budget): sends without text", async () => {
  const P = await page(); P.click(P.$("#moreToggle")); P.$("#city").value = "Pune"; P.$("#budget").value = "2000"; P.submit(); await P.settled();
  return P.sent[0]?.city === "Pune" && P.sent[0].budget === 2000 && (P.lastBot().querySelector(".plan, .clarify")) ? true
    : `sent=${JSON.stringify(P.sent[0] || {}).slice(0, 120)}`;
});

await check("Interest and constraint chips toggle and travel with the request", async () => {
  const P = await page(); P.click(P.$("#moreToggle"));
  const i = P.$("#interests button"), c = P.$("#constraints button");
  P.click(i); P.click(c); P.click(c); P.submit(); await sleep(150);
  return P.sent[0]?.interests.length === 1 && P.sent[0].constraints.length === 0 || `sent=${JSON.stringify(P.sent[0] || {}).slice(0, 160)}`;
});

await check("Text plus taps: the words and the picks both go", async () => {
  const P = await page(); P.click(mood(P, "Culture and history")); P.click(occ(P, "Visitor"));
  P.$("#text").value = "Delhi, 4 hours, 1500"; P.submit(); await P.settled();
  const s = P.sent[0] || {};
  return s.text === "Delhi, 4 hours, 1500" && s.moods.length === 1 && s.occasion === "visitor" && P.lastBot().querySelector(".plan, .clarify")
    ? true : `sent=${JSON.stringify(s).slice(0, 160)}`;
});

await check("Enter sends, Shift+Enter does not", async () => {
  const P = await page(); const t = P.$("#text"); t.value = "Mumbai, 3 hours, 1000";
  t.dispatchEvent(new P.w.KeyboardEvent("keydown", { key: "Enter", shiftKey: true, bubbles: true })); await sleep(80);
  const before = P.sent.length;
  t.dispatchEvent(new P.w.KeyboardEvent("keydown", { key: "Enter", bubbles: true })); await sleep(150);
  return before === 0 && P.sent.length === 1 || `shift=${before} enter=${P.sent.length}`;
});

await check("Example card sends its text", async () => {
  const P = await page(); for (let i = 0; i < 40 && !P.$("#examples button"); i++) await sleep(50);
  P.click(P.$("#examples button")); await P.settled();
  return P.sent[0]?.text.length > 10 && P.lastBot().querySelector(".plan, .clarify, .say") ? true : `sent=${P.sent.length}`;
});

await check("Quick edit on a plan sends the plan on screen as previous", async () => {
  const P = await page(); P.$("#text").value = "Bangalore, Saturday, 4 hours, ₹2000, food and a walk"; P.submit(); await P.settled();
  const edit = [...P.lastBot().querySelectorAll("button.pill")].find((b) => /cheaper|later|relaxed/i.test(b.textContent));
  if (!edit) return "no quick edit button on the plan";
  P.click(edit); await sleep(200); await P.settled();
  return !!P.sent.at(-1).previous && P.$$(".msg.bot").length === 2 || `previous=${!!P.sent.at(-1).previous} turns=${P.$$(".msg.bot").length}`;
});

await check("A clarifying answer typed instead of tapped", async () => {
  const P = await page(); P.click(mood(P, "Books and coffee")); P.submit(); await P.settled();
  const q = [...P.lastBot().querySelectorAll(".clarify .q")].find((x) => /city/i.test(x.getAttribute("aria-label")));
  if (!q) return "no city question";
  const inp = q.querySelector("input"); inp.value = "Chennai"; inp.dispatchEvent(new P.w.Event("input", { bubbles: true }));
  inp.dispatchEvent(new P.w.KeyboardEvent("keydown", { key: "Enter", bubbles: true })); await sleep(200); await P.settled();
  return P.sent.at(-1).answers?.city === "Chennai" || `answers=${JSON.stringify(P.sent.at(-1).answers)}`;
});

await check("New plan clears the chat and keeps working", async () => {
  const P = await page(); P.click(mood(P, "Food trail")); P.submit(); await P.settled();
  P.click(P.$("#newChat")); const empty = P.$$(".msg").length === 0;
  P.$("#text").value = "Hyderabad, 3 hours, 1200"; P.submit(); await P.settled();
  return empty && !P.sent.at(-1).previous && P.$$(".msg.bot").length === 1 || `empty=${empty} turns=${P.$$(".msg.bot").length}`;
});

for (const [ok, name, why] of results) console.log(`${ok ? "PASS" : "FAIL"}  ${name}${ok ? "" : "  ->  " + why}`);
const failed = results.filter((r) => !r[0]).length;
console.log(`\n${results.length - failed} of ${results.length} passed`);
process.exit(failed ? 1 : 0);
