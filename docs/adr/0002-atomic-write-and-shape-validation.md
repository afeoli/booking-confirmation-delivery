# 0002 · Write atomically, fsync the directory, validate the shape on load

A crash or kill mid-write must never leave a half-written JSON file, and a hand-edited
file must fail loudly instead of being silently replaced with an empty state.

`mutate()` writes to a temp file in the same directory, flushes + fsyncs, renames over
the original, then fsyncs the directory (`os.replace` + directory fd sync). On load the
parsed state is checked by a validator (`ensure_state_shape`) and a bad shape raises
`StoreCorruptError` with the file path.

More syscalls per write than a plain `json.dump`; the startup failure needs a manual fix.
The alternative of starting empty would erase recoverable bookings.

_Status: accepted · 2026-12-30_
