import test from "node:test";
import assert from "node:assert/strict";

// The layout's catalogue script (GET /api/i18n/script/…) may run before or after flaskspark/i18n.js.
globalThis.flasksparkI18nCatalogues = [{ language: "de", plural: "(n != 1)", texts: { Before: "Vorher" }, plurals: {} }];
const { t } = await import("../../../flaskspark/core/web/static/flaskspark/js/i18n.js");

test("a catalogue script that ran before the module", () => {
  assert.equal(t("Before"), "Vorher");
});

test("a catalogue script that runs after the module", () => {
  (globalThis.flasksparkI18nCatalogues ||= []).push({ texts: { After: "Nachher" } });
  globalThis.flasksparkI18nAbsorb?.(globalThis.flasksparkI18nCatalogues.at(-1));
  assert.equal(t("After"), "Nachher");
});
