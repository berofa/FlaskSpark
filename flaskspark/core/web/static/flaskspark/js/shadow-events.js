/**
 * Events from the rows of a <ui-table> (#9). The component moves its <table> into its shadow tree, and events that
 * are not composed (submit, change) stop at that shadow root: a handler on the document never hears a form or a
 * field in a table. listenEverywhere() listens on the document and on the shadow root of every <ui-table> of the page,
 * also of one added later (each root once).
 *
 *   import { listenEverywhere } from "flaskspark/shadow-events.js";
 *   listenEverywhere("submit", handler);         // options as for addEventListener (e.g. true: capture)
 *
 * <ui-table> inside the shadow tree of another component is not reached: that component handles its own events.
 */
const ROOTS = new WeakMap(); // shadow root -> Set of "type|capture" bound there

function key(type, options) {
  const capture = options === true || Boolean(options?.capture);
  return `${type}|${capture}`;
}

function bindTables(type, handler, options) {
  for (const table of document.querySelectorAll("ui-table")) {
    const root = table.shadowRoot;
    if (!root) continue;
    let bound = ROOTS.get(root);
    if (!bound) ROOTS.set(root, (bound = new Map()));
    const handlers = bound.get(key(type, options)) || new Set();
    if (handlers.has(handler)) continue;
    handlers.add(handler);
    bound.set(key(type, options), handlers);
    root.addEventListener(type, handler, options);
  }
}

export function listenEverywhere(type, handler, options) {
  document.addEventListener(type, handler, options);
  const bind = () => bindTables(type, handler, options);
  bind();
  customElements.whenDefined("ui-table").then(bind);
  let queued = false;
  new MutationObserver(() => {
    if (queued) return;
    queued = true;
    queueMicrotask(() => {
      queued = false;
      bind();
    });
  }).observe(document.documentElement, { childList: true, subtree: true });
}
