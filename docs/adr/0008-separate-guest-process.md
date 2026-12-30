# 0008 · Run the guest simulator as its own process on its own port

The brief asks for out-of-band delivery to a simulated guest channel. A stub inside the
API process cannot be "offline" in a real sense and never exercises a real HTTP boundary.

`guest/` is a second FastAPI app on `:3001` (`--workers 1`). Stopping it is a real offline
device; its faults are HTTP-level (503, delayed ACK, dropped ACK, dropped message); it keeps
its own JSON file and sends the ACK over real HTTP.

One more process to run (the demo script starts both) and one more README section. The gain:
genuine transport failure modes, no in-process stubs.

_Status: accepted · 2026-12-30_
