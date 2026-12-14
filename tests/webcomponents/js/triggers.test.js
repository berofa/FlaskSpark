// Tests for webcomponents/core/triggers.js: which element of a click is the data-bs-toggle trigger (#9).
import { test } from "node:test";
import assert from "node:assert/strict";

class FakeElement {
  constructor(localName, attributes = {}, root = null) {
    this.localName = localName;
    this.attributes = attributes;
    this.root = root;
  }
  hasAttribute(name) {
    return name in this.attributes;
  }
  getRootNode() {
    return this.root;
  }
}
globalThis.Element = FakeElement;
globalThis.document = { addEventListener() {} };

const { findTrigger } = await import("../../../webcomponents/core/triggers.js");
const click = (...path) => ({ composedPath: () => path });

test("a trigger in the page", () => {
  const button = new FakeElement("ui-button", { "data-bs-toggle": "dialog" }, document);
  const icon = new FakeElement("svg", {}, document);
  assert.equal(findTrigger(click(icon, button, document)), button);
});

test("a trigger in the rows of a ui-table (its table lives in the shadow tree)", () => {
  const table = new FakeElement("ui-table", {}, document);
  const root = { host: table };
  const button = new FakeElement("ui-button", { "data-bs-toggle": "dialog" }, root);
  assert.equal(findTrigger(click(button, root, table, document)), button);
});

test("not a trigger inside another component's shadow tree (it handles its own)", () => {
  const picker = new FakeElement("ui-datepicker", {}, document);
  const inner = new FakeElement("button", { "data-bs-toggle": "dropdown" }, { host: picker });
  assert.equal(findTrigger(click(inner, picker, document)), null);
});

test("no trigger", () => {
  assert.equal(findTrigger(click(new FakeElement("div", {}, document), document)), null);
});
