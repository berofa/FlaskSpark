// Tests for flaskspark/js/rule-forms.js (loadRuleForm, dialogOf) on a small stand-in for the DOM (node has none).

import assert from "node:assert/strict";
import { test } from "node:test";

import { dialogOf, loadRuleForm } from "../../../flaskspark/core/web/static/flaskspark/js/rule-forms.js";

class Placeholder {
  constructor(url, error = "") {
    this.dataset = { ruleForm: url, ...(error ? { error } : {}) };
    this.textContent = "Loading…";
    this.replacedBy = null;
  }
  replaceWith(content) { this.replacedBy = content; }
}

const dialog = (placeholder) => ({ querySelector: (sel) => (sel === "[data-rule-form]" ? placeholder : null) });
const doc = { createElement: () => ({ set innerHTML(html) { this.content = { html }; }, content: null }) };
const answer = (status, body) => async () => ({ ok: status === 200, status, text: async () => body });

test("the form replaces the placeholder", async () => {
  const placeholder = new Placeholder("/profile/notifications?form=7");
  const calls = [];
  const fetchImpl = async (url, options) => { calls.push([url, options]); return answer(200, "<form id='f'></form>")(); };
  assert.equal(await loadRuleForm(dialog(placeholder), { fetchImpl, doc }), true);
  assert.deepEqual(placeholder.replacedBy, { html: "<form id='f'></form>" });
  assert.equal(calls[0][0], "/profile/notifications?form=7");
  assert.equal(calls[0][1].headers.Accept, "text/html");
});

test("one request at a time per placeholder", async () => {
  const placeholder = new Placeholder("/x");
  let count = 0;
  const fetchImpl = async () => { count += 1; return answer(200, "<form></form>")(); };
  const [a, b] = [loadRuleForm(dialog(placeholder), { fetchImpl, doc }), loadRuleForm(dialog(placeholder), { fetchImpl, doc })];
  assert.equal(a, b);
  await a;
  assert.equal(count, 1);
});

test("an error shows data-error and the next opening tries again", async () => {
  const placeholder = new Placeholder("/x", "The form could not be loaded.");
  const warn = console.warn;
  console.warn = () => {};
  try {
    assert.equal(await loadRuleForm(dialog(placeholder), { fetchImpl: answer(404, ""), doc }), false);
  } finally {
    console.warn = warn;
  }
  assert.equal(placeholder.textContent, "The form could not be loaded.");
  assert.equal(placeholder.replacedBy, null);
  assert.equal(await loadRuleForm(dialog(placeholder), { fetchImpl: answer(200, "<form></form>"), doc }), true);
});

test("a dialog without a placeholder (form in the page) loads nothing", async () => {
  let called = false;
  const fetchImpl = async () => { called = true; };
  assert.equal(await loadRuleForm(dialog(null), { fetchImpl, doc }), false);
  assert.equal(await loadRuleForm(null, { fetchImpl, doc }), false);
  assert.equal(called, false);
});

test("dialogOf finds the dialog a trigger opens", () => {
  const target = { id: "rule-dialog-3" };
  const d = { getElementById: (id) => (id === "rule-dialog-3" ? target : null) };
  const trigger = (attrs) => ({ getAttribute: (name) => attrs[name] ?? null });
  assert.equal(dialogOf(trigger({ "data-bs-toggle": "dialog", "data-bs-target": "#rule-dialog-3" }), d), target);
  assert.equal(dialogOf(trigger({ "data-bs-toggle": "collapse", "data-bs-target": "#rule-dialog-3" }), d), null);
  assert.equal(dialogOf(trigger({ "data-bs-toggle": "dialog", "data-bs-target": ".x" }), d), null);
  assert.equal(dialogOf(null, d), null);
});
