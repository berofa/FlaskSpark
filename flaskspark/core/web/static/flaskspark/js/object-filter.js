/**
 * The filter of the monitored objects (flaskspark/settings-objects.html, «Settings › Objects»): does a row fit?
 * A row carries data-search (key, name and dependencies, lower case), data-kind and data-state ("on", "found", "off").
 *
 *   rowFits(row.dataset, { text: "web", kind: "guest", state: "" })
 */

/** True when the row's data fits every part of the filter that is set (text: contained, any case). */
export function rowFits(data, { text = "", kind = "", state = "" } = {}) {
  const wanted = String(text).trim().toLowerCase();
  return (!wanted || String(data.search || "").includes(wanted))
    && (!kind || data.kind === kind)
    && (!state || data.state === state);
}
