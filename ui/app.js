/* Booking flow simulator: creates bookings through the API and watches the guest device. */
"use strict";

const GUEST_BASE = `${location.protocol}//${location.hostname}:3001`;
const POLL_MS = 1000;

const $ = (id) => document.getElementById(id);

const form = $("booking-form");
const faultControls = {
  offline: $("f-offline"),
  dropAck: $("f-dropAck"),
  dropMessage: $("f-dropMessage"),
  ackDelay: $("f-ackDelay"),
};

/* ---------- rendering ---------- */

function badge(status) {
  return h("span", { class: `badge ${String(status).toLowerCase()}` }, status);
}

function renderBookingResponse(result) {
  const box = $("booking-response");
  if (result.status === 0) {
    box.replaceChildren(h("div", { class: "error" }, `Request failed: ${result.error}`));
    return;
  }
  const labels = {
    200: "OK — idempotent replay, same booking and delivery",
    202: "Accepted — delivery is pending, out-of-band",
    409: "Conflict — reservationId already exists with another guest",
    422: "Validation error",
  };
  const head = h(
    "div",
    { class: "result-head" },
    h("span", { class: `status-pill ${result.ok ? "ok" : "err"}` }, `HTTP ${result.status}`),
    h("span", { class: "muted" }, labels[result.status] || "")
  );
  const body = h("pre", {}, typeof result.body === "string" ? result.body : pretty(result.body));
  const hasCode = result.body && typeof result.body === "object" && "confirmationCode" in result.body;
  const note =
    result.status === 202 && !hasCode
      ? h("div", { class: "hint" }, "No confirmationCode in this response: the code reaches the guest out-of-band.")
      : null;
  box.replaceChildren(head, body, note);
}

function renderDeliveries(payload) {
  const list = $("deliveries");
  const rows = [...(payload.bookings || [])].sort((a, b) => (a.createdAt < b.createdAt ? 1 : -1));
  if (!rows.length) {
    list.replaceChildren(h("div", { class: "empty" }, "No bookings yet. Create one on the left."));
    return;
  }
  list.replaceChildren(
    ...rows.map((booking) =>
      h(
        "div",
        { class: "row" },
        h(
          "div",
          { class: "row-head" },
          h("span", { class: "mono strong" }, booking.reservationId),
          badge(booking.deliveryStatus),
          booking.needsAttention ? h("span", { class: "badge stalled", title: "attempts reached ATTENTION_AFTER_ATTEMPTS" }, "needs attention") : null,
          h("span", { class: "muted small" }, "code"),
          h("span", { class: "code-chip", title: "confirmation code (operator view)" }, booking.confirmationCode)
        ),
        h(
          "div",
          { class: "row-meta" },
          h("span", {}, booking.guest),
          h("span", {}, `${booking.attempts} attempt${booking.attempts === 1 ? "" : "s"}`),
          h("span", {}, `created ${timeOfDay(booking.createdAt)}`)
        ),
        booking.lastError ? h("div", { class: "row-error" }, `last error: ${booking.lastError}`) : null
      )
    )
  );
}

function renderInbox(payload) {
  const list = $("inbox");
  const messages = [...(payload.messages || [])].reverse();
  $("inbox-count").textContent = String(payload.count);
  if (!messages.length) {
    list.replaceChildren(h("div", { class: "empty" }, "The guest has received nothing yet."));
    return;
  }
  list.replaceChildren(
    ...messages.map((message) =>
      h(
        "div",
        { class: "row" },
        h(
          "div",
          { class: "row-head" },
          h("span", { class: "inbox-code" }, message.confirmationCode),
          h("span", { class: "mono strong" }, message.reservationId),
          message.duplicateDeliveries > 0
            ? h("span", { class: "badge dup", title: "retries acknowledged but not stored again" }, `${message.duplicateDeliveries} retr${message.duplicateDeliveries === 1 ? "y" : "ies"} absorbed`)
            : null
        ),
        h(
          "div",
          { class: "row-meta" },
          h("span", {}, `received ${timeOfDay(message.receivedAt)}`),
          h("span", { class: "mono small" }, message.messageId)
        )
      )
    )
  );
}

function syncFaultInputs(settings) {
  if (!settings) return;
  faultControls.offline.checked = Boolean(settings.offline);
  faultControls.dropAck.checked = Boolean(settings.dropAck);
  faultControls.dropMessage.checked = Boolean(settings.dropMessage);
  faultControls.ackDelay.value = String(settings.ackDelayMs ?? 0);
}

/* ---------- data loading ---------- */

let refreshing = false;

async function refreshBookings() {
  const result = await request("/bookings");
  if (result.ok && result.body && typeof result.body === "object") renderDeliveries(result.body);
}

async function refreshGuest({ syncInputs = false } = {}) {
  const [inbox, health] = await Promise.all([
    request(`${GUEST_BASE}/inbox`),
    request(`${GUEST_BASE}/health`),
  ]);
  if (inbox.ok && inbox.body && typeof inbox.body === "object") {
    renderInbox(inbox.body);
  } else {
    $("inbox-count").textContent = "?";
    $("inbox").replaceChildren(
      h("div", { class: "empty error" }, `Guest simulator unreachable at ${GUEST_BASE}. Is it running?`)
    );
  }
  if (health.ok && health.body && typeof health.body === "object") {
    $("guest-state").textContent = `guest :3001 · ${health.body.status}`;
    if (syncInputs) syncFaultInputs(health.body.simulate);
  } else {
    $("guest-state").textContent = "guest :3001 · unreachable";
  }
}

async function refresh(options) {
  if (refreshing) return;
  refreshing = true;
  try {
    await Promise.all([refreshBookings(), refreshGuest(options)]);
  } finally {
    refreshing = false;
  }
}

/* ---------- actions ---------- */

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = form.querySelector("button");
  button.disabled = true;
  const payload = { reservationId: $("reservationId").value, guest: $("guest").value };
  const result = await request("/bookings", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  button.disabled = false;
  renderBookingResponse(result);
  await refresh();
});

function faultPayload() {
  return {
    offline: faultControls.offline.checked,
    dropAck: faultControls.dropAck.checked,
    dropMessage: faultControls.dropMessage.checked,
    ackDelayMs: Math.max(0, Math.round(Number(faultControls.ackDelay.value) || 0)),
  };
}

async function applyFaults() {
  const result = await request(`${GUEST_BASE}/simulate`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(faultPayload()),
  });
  if (result.ok && result.body && result.body.simulate) {
    $("fault-status").textContent = `applied: ${JSON.stringify(result.body.simulate)}`;
  } else if (result.status === 0) {
    $("fault-status").textContent = `guest simulator unreachable at ${GUEST_BASE}`;
  } else {
    $("fault-status").textContent = `HTTP ${result.status}: ${JSON.stringify(result.body)}`;
  }
  await refresh();
}

faultControls.offline.addEventListener("change", applyFaults);
faultControls.dropAck.addEventListener("change", applyFaults);
faultControls.dropMessage.addEventListener("change", applyFaults);
faultControls.ackDelay.addEventListener("change", applyFaults);

$("fault-reset").addEventListener("click", async () => {
  await request(`${GUEST_BASE}/reset`, { method: "POST" });
  syncFaultInputs({ offline: false, dropAck: false, dropMessage: false, ackDelayMs: 0 });
  $("fault-status").textContent = "reset: inbox cleared, switches back to defaults";
  await refresh();
});

/* ---------- boot ---------- */

refresh({ syncInputs: true });
setInterval(refresh, POLL_MS);
