// Saunter quick questions: the answer state, kept apart from the page so it can be tested without a browser.
// Rules: each question has at most one answer. Tapping an option picks it, tapping it again clears it, and
// tapping another option replaces it. Typing replaces a picked option, and an empty box means no answer.
// Once the answers are sent the questions lock, so the same question can't be answered twice.
(function (root) {
  const KIND = { budget: "budget", hours: "hours" };

  function create(questions) {
    const qs = (questions || []).map((q) => ({ id: String(q.id), text: String(q.text || ""), options: (q.options || []).map(String) }));
    return { qs, picked: {}, typed: {}, sent: false };
  }

  function pick(state, id, option) {
    if (state.sent) return state;
    const picked = { ...state.picked }, typed = { ...state.typed };
    if (picked[id] === option) delete picked[id]; else picked[id] = option;
    delete typed[id];
    return { ...state, picked, typed };
  }

  function type(state, id, value) {
    if (state.sent) return state;
    const picked = { ...state.picked }, typed = { ...state.typed };
    const v = String(value || "").slice(0, 200);
    if (v.trim()) { typed[id] = v; delete picked[id]; } else delete typed[id];
    return { ...state, picked, typed };
  }

  // One value per question: what was typed wins over nothing, a pick wins over nothing, never both.
  function answers(state) {
    const out = {};
    state.qs.forEach((q) => {
      const v = (state.typed[q.id] ?? state.picked[q.id] ?? "").trim();
      if (v) out[q.id] = v;
    });
    return out;
  }

  // A typed budget needs a number in it; a typed time needs a number or a word like "evening".
  function problems(state) {
    const out = {};
    Object.entries(state.typed).forEach(([id, v]) => {
      if (KIND[id] === "budget" && !/\d/.test(v)) out[id] = "Type an amount, like 3000.";
      if (KIND[id] === "hours" && !/\d|half|full|whole|morning|afternoon|evening|night/i.test(v)) out[id] = "Type a length, like 4 hours.";
    });
    return out;
  }

  const ready = (state) => !state.sent && Object.keys(answers(state)).length > 0 && Object.keys(problems(state)).length === 0;

  // What goes to the server. An answered budget or time replaces the side form's value, so the plan is built
  // from one number and the form shows the same number afterwards.
  function request(state, body) {
    const a = answers(state);
    const out = { ...body, answers: { ...(body.answers || {}), ...a } };
    if (a.budget) { const n = parseFloat(a.budget.replace(/[^\d.]/g, "")); if (Number.isFinite(n)) out.budget = n; else delete out.budget; }
    if (a.hours) out.available_time = a.hours.slice(0, 40);
    return out;
  }

  const send = (state) => ({ ...state, sent: true });
  const isPicked = (state, id, option) => state.picked[id] === option;

  const api = { create, pick, type, answers, problems, ready, request, send, isPicked };
  if (typeof module !== "undefined" && module.exports) module.exports = api; else root.Clarify = api;
})(typeof window !== "undefined" ? window : globalThis);
