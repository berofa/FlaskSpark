import test from "node:test";
import assert from "node:assert/strict";

import { rowFits } from "../../../flaskspark/core/web/static/flaskspark/js/object-filter.js";

const web = { search: "web1 web server node1", kind: "guest", state: "on" };
const found = { search: "db1 db1 node1", kind: "", state: "found" };

test("without a filter every row fits", () => {
  assert.equal(rowFits(web), true);
  assert.equal(rowFits(found, { text: " ", kind: "", state: "" }), true);
});

test("the text is looked for in key, name and dependencies, in any case", () => {
  assert.equal(rowFits(web, { text: "Server" }), true);
  assert.equal(rowFits(found, { text: "NODE1" }), true);
  assert.equal(rowFits(found, { text: "web" }), false);
});

test("kind and state must match exactly, together with the text", () => {
  assert.equal(rowFits(web, { kind: "guest" }), true);
  assert.equal(rowFits(found, { kind: "guest" }), false);
  assert.equal(rowFits(found, { state: "found", text: "db" }), true);
  assert.equal(rowFits(web, { state: "found", text: "web" }), false);
});
