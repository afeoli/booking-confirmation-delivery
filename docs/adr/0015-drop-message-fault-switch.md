# 0015 · The guest has a dropMessage switch, separate from offline and dropAck

The fault matrix needed the case where the server receives a 200 but the message never
reaches the guest's inbox (a lost delivery after a 200), which looks different from an
offline guest (503) and from a stored message whose ACK is lost (dropAck).

`dropMessage: true` in `POST /simulate` makes the guest answer `200 {received, duplicate,
dropped: true}` and store nothing, sending no ACK. The worker waits `ACK_TIMEOUT_MS` and
retries the same messageId; once the switch is off the message is stored and acknowledged
once.

One more persisted switch in the guest (also in the UI). Covered by a guest unit test and
the e2e `test_dropped_message_is_retried_until_the_guest_keeps_it`.

_Status: accepted · 2026-12-30_
