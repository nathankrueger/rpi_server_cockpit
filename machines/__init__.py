"""Remote machines, watched: CPU, memory, GPU and chosen services of each.

  config.py   which machines and which services (per machine: `monitor`, `services`)
  scripts.py  what runs there: a loop printing samples, and the one-off jobs
  parse.py    those samples, read (Linux and Windows)
  watcher.py  one machine's held-open connection and what's known of it
  service.py  the web server's one instance; start / stop / restart, details, logs

Nothing is installed on a machine or left running there. Shown under Devices, a
card per machine (static/machines.js).
"""
