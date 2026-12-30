# 0019 · Lookup and ACK ignore code case; storage and responses stay uppercase

A guest may retype the code from a message or read it aloud; `k7m2q` returning 404 when
`K7M2Q` exists is a surprising failure for a human-facing handle.

The path parameter is uppercased in `GET /{code}` and `POST /confirmations/{code}/ack`
before validation and lookup. Codes are still generated, stored, and returned as
`[A-Z0-9]{5}`; the 5-char space is unchanged.

One normalisation step, no entropy change. Malformed inputs (wrong length, symbols) still
404.

_Status: accepted · 2026-12-30_
