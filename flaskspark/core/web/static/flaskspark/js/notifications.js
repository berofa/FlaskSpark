/**
 * The profile's tabs «Channels» and «Rules» (flaskspark/profile-channels.html, profile-rules.html): their forms post JSON with an «action» and refresh the page
 * (<form data-fetch>, flaskspark/forms.js); a form with data-confirm asks first.
 *
 * Browser push ([data-webpush], flaskspark/notify-webpush.html): «Enable on this device» registers the service worker
 * (data-sw, default /sw.js), asks for the permission, subscribes with the application's key (data-key) and posts the
 * subscription (action enable_webpush, named after the browser and system); «Disable on this device» unsubscribes and
 * removes the device's channel (disable_webpush). The row of this device's channel gets its badge [data-this-device].
 */
import { submitForm } from "flaskspark/forms.js";

document.addEventListener(
  "submit",
  (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.hasAttribute("data-confirm")) return;
    if (!window.confirm(form.dataset.confirm)) {
      event.preventDefault();
      event.stopPropagation(); // before forms.js (it listens while the event bubbles)
    }
  },
  true,
);

// --- browser push ------------------------------------------------------------------------------------------------------
const supported = () =>
  window.isSecureContext && "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

/** The application server key (base64url) as the bytes the Push API wants. */
function keyBytes(text) {
  const base64 = (text + "=".repeat((4 - (text.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
}

/** The hash the server keeps of a subscription's endpoint (SHA-256, hex). */
async function endpointHash(endpoint) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(endpoint));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** A name for this device: browser and system, e.g. «Firefox on Linux». */
export function deviceName(agent = navigator.userAgent) {
  const browsers = [
    ["Edge", /Edg\//],
    ["Opera", /OPR\//],
    ["Firefox", /Firefox\//],
    ["Chrome", /Chrome\//],
    ["Safari", /Safari\//],
  ];
  const systems = [
    ["Android", /Android/],
    ["iOS", /iPhone|iPad|iPod/],
    ["macOS", /Mac OS X|Macintosh/],
    ["Windows", /Windows/],
    ["Linux", /Linux/],
  ];
  const browser = browsers.find(([, re]) => re.test(agent))?.[0] || "Browser";
  const system = systems.find(([, re]) => re.test(agent))?.[0];
  return system ? `${browser} · ${system}` : browser;
}

async function registration(box) {
  const url = box.dataset.sw || "/sw.js";
  await navigator.serviceWorker.register(url, { scope: "/" });
  return navigator.serviceWorker.ready;
}

/** Show whether this device receives notifications, and mark its row. */
async function showState(box) {
  const state = box.querySelector("[data-webpush-state]");
  const enable = box.querySelector("[data-webpush-enable]");
  const disable = box.querySelector("[data-webpush-disable]");
  if (!state || !enable) return;
  if (!supported()) {
    state.textContent = box.dataset.textUnsupported;
    enable.setAttribute("disabled", "");
    return;
  }
  const current = await (await navigator.serviceWorker.getRegistration("/"))?.pushManager.getSubscription();
  const hash = current ? await endpointHash(current.endpoint) : "";
  const row = hash ? document.querySelector(`[data-channel-endpoint="${hash}"]`) : null;
  document.querySelectorAll("[data-this-device]").forEach((badge) => {
    badge.hidden = !row || !row.contains(badge);
  });
  const on = Boolean(row) && Notification.permission === "granted";
  if (Notification.permission === "denied") state.textContent = box.dataset.textDenied;
  else state.textContent = on ? box.dataset.textOn : box.dataset.textOff;
  disable.hidden = !row;
}

async function enable(box) {
  const form = box.querySelector("[data-webpush-form]");
  const state = box.querySelector("[data-webpush-state]");
  try {
    if ((await Notification.requestPermission()) !== "granted") {
      state.textContent = box.dataset.textDenied;
      return;
    }
    const reg = await registration(box);
    const options = { userVisibleOnly: true, applicationServerKey: keyBytes(box.dataset.key) };
    let subscription;
    try {
      subscription = await reg.pushManager.subscribe(options);
    } catch (error) {
      // subscribed before with another key: start over
      const old = await reg.pushManager.getSubscription();
      if (!old) throw error;
      await old.unsubscribe();
      subscription = await reg.pushManager.subscribe(options);
    }
    await submitForm(form, {
      body: { action: "enable_webpush", subscription: subscription.toJSON(), name: deviceName() },
    });
  } catch (error) {
    state.textContent = box.dataset.textFailed.replace("{error}", error.message || String(error));
    return;
  }
  await showState(document.querySelector("[data-webpush]") || box);
}

async function disable(box) {
  const form = box.querySelector("[data-webpush-form]");
  const subscription = await (await navigator.serviceWorker.getRegistration("/"))?.pushManager.getSubscription();
  if (!subscription) return showState(box);
  const endpoint = await endpointHash(subscription.endpoint);
  await subscription.unsubscribe();
  await submitForm(form, { body: { action: "disable_webpush", endpoint } });
  await showState(document.querySelector("[data-webpush]") || box);
}

document.addEventListener("click", (event) => {
  const button = event.target.closest?.("[data-webpush-enable], [data-webpush-disable]");
  const box = button?.closest("[data-webpush]");
  if (!box) return;
  event.preventDefault();
  if (button.hasAttribute("data-webpush-enable")) enable(box);
  else disable(box);
});

const box = document.querySelector("[data-webpush]");
if (box) showState(box);
