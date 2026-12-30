# 0009 · The ACK is its own endpoint; a 200 from /messages is not an ACK

If the 200 response to the guest delivery meant "acknowledged", a lost response and a lost
ACK would be indistinguishable and the "retry until acknowledged" rule would be blurred.

`POST /confirmations/{code}/ack` is the only transition to `DELIVERED`. The guest returns
200 after persisting, then sends the ACK from a background task (`create_task`, never
awaited in the handler), so `ackDelayMs` delays only the ACK.

Slightly more protocol (two calls) and the guest must handle ACK failure (logged; the next
retry re-ACKs; ACK is idempotent). This is what makes "lost ACK" a reproducible fault.

_Status: accepted · 2026-12-30_
