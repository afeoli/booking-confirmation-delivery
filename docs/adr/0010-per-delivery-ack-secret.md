# 0010 · Each delivery carries an ackSecret that the guest must echo back

The confirmation code is shown to the operator and included in `GET /{code}`; without a
secret, anyone holding the code and the messageId could acknowledge a booking early.

`ackSecret` is 32 random bytes (hex) minted per booking and sent in the delivery message.
The ACK body must echo it; the handler compares with `hmac.compare_digest` and returns 401
on a missing or wrong value. It is never included in operator responses.

The secret travels in the message body over plain HTTP in this demo (localhost); it proves
the sender had the message, not that it is a specific device (an HMAC signing key would).
Also: 409 messageId/reservationId mismatch and 404 unknown code stay separate.

_Status: accepted · 2026-12-30_
