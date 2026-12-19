/**
 * The brand of the page as the server renders it now (Module.branding(): run-time tokens and logos), taken over
 * without a reload, e.g. after the admins changed a module's logo colours in «Settings».
 *
 *   import { syncBranding } from "flaskspark/branding.js";
 *   syncBranding(document, new DOMParser().parseFromString(html, "text/html"));
 *
 * - <style id="app-theme-tokens">: replaced, added (at the end of <head>, after theme.css) or removed;
 * - every .brand-logo (sidebar, drawer, screen head): replaced where it differs, when the page has as many.
 * Returns true when something changed.
 */

const TOKENS = "app-theme-tokens";

export function syncBranding(doc, page) {
  let changed = false;
  const fresh = page.getElementById(TOKENS);
  const current = doc.getElementById(TOKENS);
  if (fresh && current) {
    if (current.textContent !== fresh.textContent) {
      current.textContent = fresh.textContent;
      changed = true;
    }
  } else if (fresh) {
    doc.head.append(doc.importNode(fresh, true));
    changed = true;
  } else if (current) {
    current.remove();
    changed = true;
  }
  const logos = [...doc.querySelectorAll(".brand-logo")];
  const freshLogos = [...page.querySelectorAll(".brand-logo")];
  if (logos.length === freshLogos.length) {
    logos.forEach((logo, i) => {
      if (logo.outerHTML !== freshLogos[i].outerHTML) {
        logo.replaceWith(doc.importNode(freshLogos[i], true));
        changed = true;
      }
    });
  }
  return changed;
}
