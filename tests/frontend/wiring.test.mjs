// Page wiring: every element the script looks up exists in the page, and scripts load in the right order.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
const html = readFileSync(new URL("../../public/index.html", import.meta.url), "utf8");
const js = readFileSync(new URL("../../public/app.js", import.meta.url), "utf8");

test("every $(\"id\") in app.js has an element with that id in index.html", () => {
  const ids = [...new Set([...js.matchAll(/\$\("([A-Za-z][\w-]*)"\)/g)].map((m) => m[1]))];
  const missing = ids.filter((id) => !new RegExp(`id="${id}"`).test(html));
  assert.deepEqual(missing, [], `missing in index.html: ${missing.join(", ")}`);
});

test("logic.js and clarify.js load before app.js", () => {
  const at = (f) => html.indexOf(`src="/${f}"`);
  assert.ok(at("logic.js") > 0 && at("clarify.js") > 0 && at("app.js") > 0);
  assert.ok(at("logic.js") < at("app.js") && at("clarify.js") < at("app.js"));
});

test("the mood row and the form note exist for the mood chips", () => {
  assert.match(html, /id="moods"/);
  assert.match(html, /id="formNote"/);
});

test("every event type the server streams has a handler on the page", () => {
  const server = readFileSync(new URL("../../app/orchestrator/agent.py", import.meta.url), "utf8")
    + readFileSync(new URL("../../app/agents/writer.py", import.meta.url), "utf8")
    + readFileSync(new URL("../../app/main.py", import.meta.url), "utf8");
  const types = [...new Set([...server.matchAll(/"type": "([a-z]+)"/g)].map((m) => m[1]))];
  // done ends the stream; prefs and weather are for the regression runner and API users, not the page
  const handled = (t) => js.includes(`e.type === "${t}"`) || ["done", "prefs", "weather"].includes(t);
  const missing = types.filter((t) => !handled(t));
  assert.ok(types.includes("write") && types.includes("story"), `found: ${types.join(", ")}`);
  assert.deepEqual(missing, [], `no handler for: ${missing.join(", ")}`);
});

test("a stop's reason and the plan summary are always in the card, so the writer can stream into them", () => {
  assert.match(js, /class: "stop-why", "data-why": s\.candidate_id/);
  assert.match(js, /class: "plan-summary", text: p\.summary \|\| ""/);
});

test("one question at a time: Send stays off until the running answer is done or failed", () => {
  const send = js.slice(js.indexOf("async function send("), js.indexOf("// The writer agent streams"));
  // a second send while one runs is refused, never by cancelling the running one
  assert.match(send, /if \(busy\) \{ note\(WAIT_NOTE\); return; \}/);
  assert.doesNotMatch(send, /controller\.abort\(\)/);
  // the button is switched off when a request starts and back on only by that same request
  assert.match(js, /function setBusy\(on\) \{ busy = on; \$\("go"\)\.disabled = on;/);
  assert.match(send, /setBusy\(true\)/);
  assert.match(send, /finally \{[^}]*if \(mine === reqId\) setBusy\(false\)/);
  // Enter or Send while busy keeps the typed text and says why
  const submit = js.slice(js.indexOf('form.addEventListener("submit"'), js.indexOf('$("newChat").addEventListener'));
  assert.ok(submit.indexOf("if (busy)") < submit.indexOf('text.value = ""'));
  assert.match(html, /id="go"/);
});
