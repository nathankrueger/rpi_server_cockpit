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


# A TLS handshake on this plain-HTTP port is refused at once, instead of
# waiting out the keep-alive timeout.
#
# Safari tries https:// first for an http:// address (an "HTTPS upgrade") and
# falls back to http:// when that fails. gunicorn read the TLS ClientHello as
# the start of an HTTP request line, waited for a line ending that never comes,
# and closed the connection only when `keepalive` (2 s) ran out: every launch of
# the iPhone home-screen app at http://pi5server.<tailnet>.ts.net:5000 sat 2 s
# on that before Safari fell back (journal: "Invalid HTTP method: '\x16\x03\x01").
# No HTTP request starts with 0x16, the first byte of a TLS handshake record, so
# peeking at the first byte (without consuming it) is enough: such a client gets
# a fatal TLS alert and the connection closes, and its fallback starts right
# away. Anything else is handed to gunicorn exactly as before.
TLS_HANDSHAKE = b'\x16'
TLS_FATAL_ALERT = b'\x15\x03\x01\x00\x02\x02\x28'  # alert record: fatal, handshake_failure


def _refuse_tls_handshakes():
    try:
        import socket
        from gunicorn.workers import base_async
    except Exception:
        return
    original = base_async.AsyncWorker.handle
    if getattr(original, 'refuses_tls', False):
        return

    def handle(self, listener, client, addr):
        if not self.cfg.is_ssl:
            first = b''
            try:
                with self.timeout_ctx():  # keepalive, as gunicorn waits for a request
                    first = client.recv(1, socket.MSG_PEEK)
            except OSError:
                pass
            if first == TLS_HANDSHAKE:
                try:
                    client.sendall(TLS_FATAL_ALERT)
                except OSError:
                    pass
                client.close()
                peer = addr[0] if isinstance(addr, tuple) and addr else addr
                self.log.info('Refused a TLS handshake on the HTTP port from %s (a browser '
                              'trying https:// first; it falls back to http:// at once)', peer)
                return
            if not first:  # closed, or nothing sent within keepalive: gunicorn would close it too
                client.close()
                return
        return original(self, listener, client, addr)

    handle.refuses_tls = True
    base_async.AsyncWorker.handle = handle


_refuse_tls_handshakes()
