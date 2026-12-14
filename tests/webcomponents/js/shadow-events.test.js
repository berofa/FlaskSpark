// Tests for flaskspark/js/shadow-events.js: events that stop at a shadow root (submit, change) of the rows of a
// <ui-table> reach the page's handlers too (#9).
import { test } from "node:test";
import assert from "node:assert/strict";

class FakeTable {
  constructor() {
    this.shadowRoot = new EventTarget();
  }
}

function fakePage() {
  const document = new EventTarget();
  document.documentElement = {};
  document.tables = [];
  document.querySelectorAll = (selector) => (selector === "ui-table" ? document.tables : []);
  const observers = [];
  globalThis.document = document;
  globalThis.customElements = { whenDefined: () => Promise.resolve() };
  globalThis.MutationObserver = class {
    constructor(callback) {
      observers.push(callback);
    }
    observe() {}
  };
  return { document, mutate: () => observers.forEach((callback) => callback([])) };
}

test("a handler hears the document and every ui-table, also one added later, once each", async () => {
  const { document, mutate } = fakePage();
  const { listenEverywhere } = await import("../../../flaskspark/core/web/static/flaskspark/js/shadow-events.js");
  const first = new FakeTable();
  document.tables.push(first);
  const heard = [];
  listenEverywhere("submit", (event) => heard.push(event.type + ":" + event.detail));
  await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 0));

  document.dispatchEvent(new CustomEvent("submit", { detail: "page" }));
  first.shadowRoot.dispatchEvent(new CustomEvent("submit", { detail: "first" }));
  const later = new FakeTable();
  document.tables.push(later);
  mutate();
  mutate(); // bound once only
  await new Promise((resolve) => setTimeout(resolve, 0));
  later.shadowRoot.dispatchEvent(new CustomEvent("submit", { detail: "later" }));
  first.shadowRoot.dispatchEvent(new CustomEvent("submit", { detail: "again" }));

  assert.deepEqual(heard, ["submit:page", "submit:first", "submit:later", "submit:again"]);
});

test("the options (capture) go along", async () => {
  const { document } = fakePage();
  const { listenEverywhere } = await import("../../../flaskspark/core/web/static/flaskspark/js/shadow-events.js");
  const table = new FakeTable();
  const seen = [];
  const original = table.shadowRoot.addEventListener.bind(table.shadowRoot);
  table.shadowRoot.addEventListener = (type, handler, options) => {
    seen.push(options);
    original(type, handler, options);
  };
  document.tables.push(table);
  listenEverywhere("change", () => {}, true);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(seen, [true]);
});
