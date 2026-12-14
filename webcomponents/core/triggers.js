/**
 * Bootstrap's data API for components with shadow trees: one delegated click listener on the document for
 * `data-bs-toggle="<kind>"` triggers. The target is `data-bs-target` (a selector) or the trigger's `href`
 * ("#id"); `data-bs-*` options on the trigger are passed on (data-bs-backdrop="static" → { backdrop: "static" }).
 * A trigger in the rows of a <ui-table> works too: the table moves the page's <table> into its shadow tree.
 */

/** Hosts whose shadow tree holds the page's own markup (moved there, not the component's): their triggers count. */
const AUTHOR_HOSTS = new Set(["ui-table"]);

const handlers = new Map();
let installed = false;

/** The options a trigger passes on: its data-bs-* attributes except toggle and target. */
export function triggerOptions(trigger) {
  const options = {};
  for (const [key, value] of Object.entries(trigger.dataset)) {
    if (key.startsWith("bs") && key !== "bsToggle" && key !== "bsTarget") {
      const name = key.slice(2, 3).toLowerCase() + key.slice(3);
      options[name] = value;
    }
  }
  return options;
}

/** The element a trigger controls, or null. */
export function triggerTarget(trigger) {
  const selector = trigger.getAttribute("data-bs-target") || trigger.getAttribute("href") || "";
  if (!selector || selector === "#") {
    return null;
  }
  try {
    return trigger.getRootNode().querySelector(selector) || document.querySelector(selector);
  } catch {
    return null;
  }
}

/** The data-bs-toggle element a click came from: in the page, or in the shadow tree of an AUTHOR_HOSTS element
 *  (the click is retargeted to that host at the document); never one inside another component. Else null. */
export function findTrigger(event) {
  for (const element of event.composedPath()) {
    if (!(element instanceof Element) || !element.hasAttribute("data-bs-toggle")) {
      continue;
    }
    const root = element.getRootNode();
    if (root === document || AUTHOR_HOSTS.has(root?.host?.localName)) {
      return element;
    }
  }
  return null;
}

/** Calls handler(target, trigger, options, event) for clicks on data-bs-toggle="<kind>" triggers. */
export function registerToggle(kind, handler) {
  handlers.set(kind, handler);
  if (installed) {
    return;
  }
  installed = true;
  document.addEventListener("click", (event) => {
    const trigger = findTrigger(event);
    const handle = trigger && handlers.get(trigger.getAttribute("data-bs-toggle"));
    if (!handle || trigger.hasAttribute("disabled")) {
      return;
    }
    const target = triggerTarget(trigger);
    if (target) {
      if (trigger.localName === "a") {
        event.preventDefault();
      }
      handle(target, trigger, triggerOptions(trigger), event);
    }
  });
}
