# 0005 · Promise to deliver is written in the same atomic step as the booking

Delivery is asynchronous. If the process died between creating the booking and recording
that a message must be sent, the guest would never get a code.

The booking record contains its delivery record (deliveryId, messageId, status, attempts,
attemptLog, lease, ackSecret, nextAttemptAt). One `mutate()` writes booking + code index +
delivery together.

The delivery state machine lives inside the booking doc and is a bit more to explain; the
gain is no fire-and-forget `create_task` that crash loses.

_Status: accepted · 2026-12-30_
