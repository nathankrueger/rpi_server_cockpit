"""gunicorn settings, auto-loaded from the working directory (the repo root,
see services/pi-dashboard.service) — no change to the installed unit needed.

graceful_timeout: on restart gunicorn stops accepting connections, then waits
this long for open ones to finish. Every open dashboard tab holds a
socket.io connection that never "finishes", so with the default 30s each
restart left the site unreachable for ~30s (journal: "Handling signal: term"
→ "Shutting down: Master" 26-30s apart whenever a browser was connected).
Clients reconnect on their own, so there's nothing worth waiting for.
"""
graceful_timeout = 3
