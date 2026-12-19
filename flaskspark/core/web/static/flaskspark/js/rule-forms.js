/**
 * The forms of the notification rules, loaded when needed (#19, flaskspark/profile-rules.html): a dialog of an existing
 * rule holds only a placeholder [data-rule-form="<url>"]; its form comes as an HTML fragment
 * (GET /profile/notifications?form=…) when the dialog opens (ui-dialog:show) or a moment before, when the pointer or
 * the focus reaches a button that opens it. Once loaded the form stays until the page is refreshed (refreshPage puts
 * the placeholder back, the next opening loads the form as it is saved then). On an error the placeholder shows its
 * data-error text, and the next opening tries again.
 */

const pending = new WeakMap();

/** Loads the form of the dialog's placeholder (once at a time); true when it was put in place. */
export function loadRuleForm(dialog, { fetchImpl = globalThis.fetch, doc = globalThis.document } = {}) {
  const placeholder = dialog?.querySelector?.("[data-rule-form]");
  if (!placeholder) return Promise.resolve(false);
  if (pending.has(placeholder)) return pending.get(placeholder);
  const work = (async () => {
    try {
      const response = await fetchImpl(placeholder.dataset.ruleForm, {
        headers: { Accept: "text/html" },
        credentials: "same-origin",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const template = doc.createElement("template");
      template.innerHTML = await response.text();
      placeholder.replaceWith(template.content);
      return true;
    } catch (error) {
      console.warn("rule form:", error);
      if (placeholder.dataset.error) placeholder.textContent = placeholder.dataset.error;
      return false;
    } finally {
      pending.delete(placeholder);
    }
  })();
  pending.set(placeholder, work);
  return work;
}

/** The dialog a trigger opens (data-bs-toggle="dialog" data-bs-target="#id"), null for anything else. */
export function dialogOf(trigger, doc = globalThis.document) {
  const target = trigger?.getAttribute?.("data-bs-target");
  if (trigger?.getAttribute?.("data-bs-toggle") !== "dialog" || !target?.startsWith("#")) return null;
  return doc.getElementById(target.slice(1));
}

if (typeof document !== "undefined" && !document.documentElement.dataset.ruleForms) {
  document.documentElement.dataset.ruleForms = "1";
  document.addEventListener("ui-dialog:show", (event) => loadRuleForm(event.target));
  const early = (event) => {
    // composedPath: a button in a <ui-table> is retargeted to the table at the document
    const trigger = event.composedPath().find((el) => el instanceof Element && el.matches("[data-bs-toggle='dialog']"));
    const dialog = trigger ? dialogOf(trigger) : null;
    if (dialog) loadRuleForm(dialog);
  };
  document.addEventListener("pointerover", early);
  document.addEventListener("focusin", early);
}
