// Tests for flaskspark/js/branding.js (syncBranding) on a small stand-in for the DOM (node has none).

import assert from "node:assert/strict";
import { test } from "node:test";

import { syncBranding } from "../../../flaskspark/core/web/static/flaskspark/js/branding.js";

class El {
  constructor(id, html, text = "") {
    this.id = id;
    this.outerHTML = html;
    this.textContent = text;
    this.parent = null;
  }
  remove() { this.parent?.drop(this); }
  replaceWith(other) { this.parent.swap(this, other); }
}

class Doc {
  constructor(head = [], logos = []) {
    this.head = { items: head, append: (el) => { el.parent = this; head.push(el); } };
    this.logos = logos;
    for (const el of [...head, ...logos]) el.parent = this;
  }
  getElementById(id) { return this.head.items.find((el) => el.id === id) || null; }
  querySelectorAll(selector) { assert.equal(selector, ".brand-logo"); return this.logos; }
  importNode(el) { return new El(el.id, el.outerHTML, el.textContent); }
  drop(el) { this.head.items.splice(this.head.items.indexOf(el), 1); }
  swap(el, other) { other.parent = this; this.logos[this.logos.indexOf(el)] = other; }
}

const tokens = (css) => new El("app-theme-tokens", "", css);
const logo = (src) => new El("", `<img src="${src}" class="brand-logo">`);

test("nothing differs: nothing changes", () => {
  const doc = new Doc([tokens("a")], [logo("x"), logo("x")]);
  assert.equal(syncBranding(doc, new Doc([tokens("a")], [logo("x"), logo("x")])), false);
});

test("new tokens and a new logo are taken over", () => {
  const doc = new Doc([tokens("--app-accent: #e8800f;")], [logo("theme.webp"), logo("theme.webp")]);
  const page = new Doc([tokens("--app-accent: #2e8b57;")], [logo("data:new"), logo("theme.webp")]);
  assert.equal(syncBranding(doc, page), true);
  assert.equal(doc.getElementById("app-theme-tokens").textContent, "--app-accent: #2e8b57;");
  assert.deepEqual(doc.logos.map((l) => l.outerHTML), [logo("data:new").outerHTML, logo("theme.webp").outerHTML]);
});

test("tokens appear and go with the settings", () => {
  const doc = new Doc([], [logo("x")]);
  assert.equal(syncBranding(doc, new Doc([tokens("--app-glow: red;")], [logo("x")])), true);
  assert.equal(doc.getElementById("app-theme-tokens").textContent, "--app-glow: red;");
  assert.equal(syncBranding(doc, new Doc([], [logo("x")])), true);
  assert.equal(doc.getElementById("app-theme-tokens"), null);
});

test("another number of logos (another layout): the logos stay", () => {
  const doc = new Doc([], [logo("x")]);
  assert.equal(syncBranding(doc, new Doc([], [logo("y"), logo("y")])), false);
  assert.equal(doc.logos[0].outerHTML, logo("x").outerHTML);
});
