# 0012 · One messageId per delivery, stable across every retry

Retries must be recognizable as the same logical message by the receiver, otherwise a
receiver can only dedupe by content (the code) and cannot tell a retry from a resend.

`messageId` is generated once at booking creation; every attempt sends the same value (plus
`attempt` for information). The guest dedupes by `messageId`; a second guard refuses to
store a different messageId with an already-seen code. The ACK is matched against the same
messageId.

One identifier more in the record; it makes the guest's dedupe rule simple and exact.

_Status: accepted · 2026-12-30_
