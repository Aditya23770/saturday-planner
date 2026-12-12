// Front-end tests for the quick questions. Run with: node --test tests/frontend
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
const C = createRequire(import.meta.url)("../../public/clarify.js");

const QS = [
  { id: "budget", text: "Roughly how much?", options: ["₹2,000", "₹5,000", "₹10,000", "You decide"] },
  { id: "vibe", text: "What kind of day?", options: ["Calm", "Lively"] },
];

test("a second tap on the same option clears it", () => {
  let s = C.create(QS);
  s = C.pick(s, "budget", "₹5,000");
  assert.deepEqual(C.answers(s), { budget: "₹5,000" });
  s = C.pick(s, "budget", "₹5,000");
  assert.deepEqual(C.answers(s), {});
  assert.equal(C.ready(s), false);
});

test("another option replaces the first, never both", () => {
  let s = C.pick(C.create(QS), "budget", "₹5,000");
  s = C.pick(s, "budget", "₹10,000");
  assert.deepEqual(C.answers(s), { budget: "₹10,000" });
  assert.equal(C.isPicked(s, "budget", "₹5,000"), false);
});

test("typing replaces a picked option, and a pick replaces what was typed", () => {
  let s = C.pick(C.create(QS), "budget", "₹5,000");
  s = C.type(s, "budget", "12000");
  assert.deepEqual(C.answers(s), { budget: "12000" });
  assert.equal(C.isPicked(s, "budget", "₹5,000"), false);
  s = C.pick(s, "budget", "₹2,000");
  assert.deepEqual(C.answers(s), { budget: "₹2,000" });
});

test("clearing the box leaves no answer", () => {
  let s = C.type(C.create(QS), "budget", "20000");
  s = C.type(s, "budget", "   ");
  assert.deepEqual(C.answers(s), {});
});

test("a typed budget without a number is held back with a hint", () => {
  const s = C.type(C.create(QS), "budget", "not much");
  assert.ok(C.problems(s).budget);
  assert.equal(C.ready(s), false);
});

test("the answered budget replaces the form's budget in the request", () => {
  let s = C.pick(C.create(QS), "budget", "₹5,000");
  s = C.pick(s, "vibe", "Calm");
  const out = C.request(s, { text: "", budget: 20000, answers: {} });
  assert.equal(out.budget, 5000);
  assert.deepEqual(out.answers, { budget: "₹5,000", vibe: "Calm" });
});

test("an answered time replaces the form's time", () => {
  const s = C.pick(C.create([{ id: "hours", text: "How long?", options: ["2 hours", "Half day"] }]), "hours", "Half day");
  assert.equal(C.request(s, { available_time: "8 hours" }).available_time, "Half day");
});

test("once sent, the questions lock", () => {
  let s = C.send(C.pick(C.create(QS), "budget", "₹5,000"));
  assert.equal(C.ready(s), false);
  s = C.pick(s, "budget", "₹10,000");
  s = C.type(s, "budget", "99999");
  assert.deepEqual(C.answers(s), { budget: "₹5,000" });
});

test("answers for unknown questions are ignored", () => {
  const s = C.pick(C.create(QS), "nope", "x");
  assert.deepEqual(C.answers(s), {});
});
