# 0011 · The guest persists its inbox and dedupe map

"Never display the same confirmation twice" must hold across restarts, including a restart
with an unanswered retry still in the outbox.

The guest's inbox, seen-messageId set and code guard live in `data/guest_store.json`
(same `JsonFileStore`). The e2e test `test_api_restart_resumes_pending_delivery` asserts the
inbox stays at one entry across an API restart and that the resumed delivery is not stored
twice.

More disk writes on the guest; the guest is a simulator here, a real device would persist
its own state regardless.

_Status: accepted · 2026-12-30_
