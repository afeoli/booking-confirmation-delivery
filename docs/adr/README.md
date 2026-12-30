# Decision records

One short note per design choice: context, choice, trade-off.

- [0001 · Store state in one JSON snapshot, not a database](0001-one-json-snapshot-store.md)
- [0002 · Write atomically, fsync the directory, validate the shape on load](0002-atomic-write-and-shape-validation.md)
- [0003 · One API process, one in-process asyncio lock](0003-single-process-in-process-lock.md)
- [0004 · Random 5-character codes from a CSPRNG, retry on collision, 503 when exhausted](0004-random-codes-with-collision-retry.md)
- [0005 · Promise to deliver is written in the same atomic step as the booking](0005-durable-outbox-in-booking.md)
- [0006 · Lease claims, and fence the post-send update on the claimed attempt](0006-leased-claims-with-attempt-fence.md)
- [0007 · Bound concurrent sends with a semaphore](0007-bounded-concurrent-sends.md)
- [0008 · Run the guest simulator as its own process on its own port](0008-separate-guest-process.md)
- [0009 · The ACK is its own endpoint; a 200 from /messages is not an ACK](0009-explicit-ack-endpoint.md)
- [0010 · Each delivery carries an ackSecret that the guest must echo back](0010-per-delivery-ack-secret.md)
- [0011 · The guest persists its inbox and dedupe map](0011-guest-persists-inbox-and-dedupe.md)
- [0012 · One messageId per delivery, stable across every retry](0012-stable-message-id.md)
- [0013 · Cap the attempt log; compute needsAttention on read](0013-attempt-log-and-computed-attention.md)
- [0014 · Operator retry is keyed by reservationId](0014-reservation-keyed-retry.md)
- [0015 · The guest has a dropMessage switch, separate from offline and dropAck](0015-drop-message-fault-switch.md)
- [0016 · Per-IP rate limit in-process, two buckets, 429 with Retry-After](0016-in-process-rate-limit.md)
- [0017 · Operator routes take an optional shared key via x-ops-key](0017-optional-ops-key.md)
- [0018 · Request bodies reject unknown fields (extra=forbid), 422 with field detail](0018-strict-request-bodies.md)
- [0019 · Lookup and ACK ignore code case; storage and responses stay uppercase](0019-case-insensitive-code-lookup.md)
- [0020 · Every response carries x-request-id and every request logs one line](0020-request-id-and-access-log.md)
- [0021 · Metrics: nearest-rank percentiles and fixed attempt buckets](0021-metrics-shape.md)

Implementation map: each record names the module it governs.
