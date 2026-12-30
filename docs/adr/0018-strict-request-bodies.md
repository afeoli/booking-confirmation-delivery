# 0018 · Request bodies reject unknown fields (extra=forbid), 422 with field detail

Silently ignoring a misspelled field (`guests` instead of `guest`) hides caller bugs and
produces confusing missing-field errors further on.

`BookingRequest` and `AckRequest` set `extra="forbid"` in their Pydantic config; unknown
fields return 422 with `type: extra_forbidden` and the field name in `loc`. Validation stays
FastAPI's native 422 rather than a custom 400 envelope.

Clients evolving their payloads with extra fields get a 422; the schema documents that
(`additionalProperties: false`). Existing fields keep their whitespace trimming and length
limits.

_Status: accepted · 2026-12-30_
