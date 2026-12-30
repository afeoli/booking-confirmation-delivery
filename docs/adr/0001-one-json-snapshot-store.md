# 0001 · Store state in one JSON snapshot, not a database

The brief rules out a database. The demo is one small process with a handful of bookings,
and the file must be readable with `cat` while the interview walks through it.

One JSON file per process (`data/api_store.json`, `data/guest_store.json`), loaded at
startup into memory, rewritten on every mutation.

Every write rewrites the whole file (fine at demo scale, O(n)) and only one process can
own the file. The store lives behind `JsonFileStore`, so swapping in SQLite or Postgres
touches one module. See `api/store.py`.

_Status: accepted · 2026-12-30_
