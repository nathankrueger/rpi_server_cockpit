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


def on_exit(server):
    """The master is exiting after its workers stopped: a normal stop, which is
    how systemd stops the dashboard on every clean shutdown or reboot. Recorded
    so the next boot can tell a clean reboot from a crash or power loss
    (notify/host_state.py). host_state is stdlib-only; this must never raise."""
    try:
        from notify import host_state
        host_state.mark_clean_stop()
    except Exception as e:
        server.log.warning('could not record the clean stop: %s', e)
