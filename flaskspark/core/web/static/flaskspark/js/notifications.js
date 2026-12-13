/**
 * «Profile › Notifications» (flaskspark/notifications.html): its forms post JSON with an «action» and refresh the page
 * (<form data-fetch>, flaskspark/forms.js); a form with data-confirm asks first.
 */
import "flaskspark/forms.js";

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
