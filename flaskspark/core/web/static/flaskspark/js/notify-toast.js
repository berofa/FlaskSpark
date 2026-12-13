/**
 * Notifications of the event log in the open pages of the signed-in user: the channel kind «toast»
 * (flaskspark.core.eventlog.channels) emits ev.user.<id>.notify {title, message, priority, severity, click}; each one
 * becomes a toast (notice() of flaskspark/ui.js). Loaded by the layout for signed-in users.
 */
import { pushChannel } from "flaskspark/push-channel.js";
import { notice } from "flaskspark/ui.js";

const VARIANTS = { critical: "danger", warning: "warning", info: "info" };

pushChannel().subscribe("ev.user.{user}.notify", (data) => {
  if (!data || !data.title) return;
  const text = data.message ? `${data.title}: ${data.message}` : data.title;
  notice(text, VARIANTS[data.severity] || (data.priority >= 4 ? "warning" : "info"));
});
