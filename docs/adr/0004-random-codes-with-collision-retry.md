# 0004 · Random 5-character codes from a CSPRNG, retry on collision, 503 when exhausted

Codes are the only handle the guest gets, so they must be unpredictable (not sequential)
and short enough to read over the phone.

`secrets.choice` over `A-Z` + `0-9` (36^5 = 60,466,176), uniqueness checked against the
store index, up to 20 retries per booking, then `503` if no unique code can be allocated
(`api/codes.py`, `CodeAllocationError`).

No ambiguous-character remapping (0/O, 1/I) — a caller that needs phone-friendly codes can
change the alphabet in one place. A 5-char code is enumerable over time, mitigated by the
per-IP rate limit on lookup.

_Status: accepted · 2026-12-30_
