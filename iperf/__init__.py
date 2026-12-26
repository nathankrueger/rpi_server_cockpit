"""iPerf cockpit: iperf3 between any two of your machines, live (page: /iperf).

  scripts.py  the shell scripts sent to a machine: the look at its network, the
              server's and the client's half of a test
  parse.py    what comes back, read: adapters and settings, iperf3 and ping lines
  nodes.py    which machines there are (this one, the remote machines, your own
              Tailscale machines), what's known of each, and which adapter of one
              reaches which of another
  session.py  one shell on a machine (local, or over SSH), its output line by line
  runner.py   one test at a time: server up, client run, the live state, history
  store.py    config/iperf.json (SSH logins) and iperf_state.json (past tests)
  service.py  the web server's one instance of all this

Nothing is installed or left on the machines: both halves run over SSH and end
with the session, however it ends.
"""
