"""The shell scripts run on a machine, fed to `bash -s` over stdin.

Hard-won, both found by looking for what a test left behind on the other machine:

  * The whole script is one { ...; } group. bash reads a script from stdin as it
    goes, so the `cat` that waits for stdin to close would otherwise swallow the
    lines after it, the cleanup among them.
  * The job runs with `set +m` inside, `set -m` outside: its own process group,
    but only one. With job control on inside too, bash gives each command in it a
    group of its own, and killing the job misses them.
"""
import shlex

# A non-interactive SSH shell has a short PATH (no sbin, no Homebrew).
_ENV = 'export LC_ALL=C PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin"'

# iperf3's usual port, then the next ones: a machine may already run a server of
# its own on 5201 (whose live numbers we couldn't read).
PORTS = range(5201, 5211)


def job(body, max_seconds):
    """`body` as a job that ends when stdin does (we're done, or gone: a closed
    connection closes it too), and after max_seconds whatever happens."""
    return f'''{{ {_ENV}
set -m
( set +m
{body}
) </dev/null 2>&1 &
job=$!
( set +m; sleep {int(max_seconds)}; kill -TERM -- -$job ) </dev/null >/dev/null 2>&1 &
guard=$!
cat >/dev/null
kill -TERM -- -$job -$guard 2>/dev/null
exit 0; }}
'''


def bind(adapter, bind_dev=True):
    """iperf3's -B value: this adapter's address, held to the adapter itself.
    With two adapters on one network the address alone isn't enough: replies
    leave by whichever has the better route."""
    return f"{adapter['addr']}%{adapter['name']}" if bind_dev else adapter['addr']


def server(bind_to, interval, max_seconds):
    ports = ' '.join(str(p) for p in PORTS)
    return job(f'''for p in {ports}; do
echo "@port $p"
iperf3 -s -p $p -B {shlex.quote(bind_to)} -i {interval} -f m --forceflush
done
echo "@end"''', max_seconds)


def client(target, port, phases, seconds, interval, max_seconds, bind_to=None, streams=1,
           congestion=None, ping_dev=None, linux=True, tailscale=False):
    """Both directions, one after the other, each with a ping running alongside.
    `phases`: 'up' (this machine sends) and/or 'down' (it receives)."""
    addr = shlex.quote(target)
    ping = 'ping -n' + (f' -I {shlex.quote(ping_dev)}' if ping_dev and linux else '')
    cmd = ['iperf3', '-c', target, '-p', str(port), '-t', str(seconds), '-i', str(interval), '-f', 'm', '--forceflush',
           '--connect-timeout', '5000']
    if bind_to:
        cmd += ['-B', bind_to]
    if streams > 1:
        cmd += ['-P', str(streams)]
    if congestion:
        cmd += ['-C', congestion]
    parts = ['echo "@idle"', f'{ping} -c 6 -i 0.2 {"-w 3 " if linux else ""}{addr}']
    for i, phase in enumerate(phases):
        run = shlex.join(cmd + (['-R'] if phase == 'down' else []))
        parts.append(f'''{'sleep 0.6' if i else ''}
echo "@phase {phase}"
{ping} -i 0.25 {addr} & pp=$!
{run}
rc=$?
kill $pp 2>/dev/null; wait $pp 2>/dev/null
echo "@rc $rc"
[ $rc = 0 ] || {{ echo "@end"; exit 1; }}''')
    if tailscale:
        # after the test, so it's the path the traffic settled on
        parts.append(f'echo "@tspath"; tailscale ping -c 1 --timeout 4s {addr} </dev/null')
    parts.append('echo "@end"')
    return job('\n'.join(parts), max_seconds)


# What a machine's network is: one "@key value" line per fact, the adapters'
# between "@if NAME" and the next. Everything here reads without root.
PROBE = '{ ' + _ENV + r'''
os=$(uname -s)
echo "@os $os"
echo "@host $(uname -n)"
echo "@iperf $(iperf3 --version 2>/dev/null | head -1)"
iperf3 --help 2>&1 | grep -q -- --bind-dev && echo "@binddev 1"
if [ "$os" = Linux ]; then
  if [ -r /proc/device-tree/model ]; then echo "@model $(tr -d '\0' </proc/device-tree/model)"
  else echo "@model $(cat /sys/class/dmi/id/product_name 2>/dev/null)"; fi
  grep -qi microsoft /proc/version && echo "@wsl 1"
  echo "@cc $(cat /proc/sys/net/ipv4/tcp_congestion_control)"
  echo "@ccallowed $(cat /proc/sys/net/ipv4/tcp_allowed_congestion_control)"
  echo "@qdisc $(cat /proc/sys/net/core/default_qdisc 2>/dev/null)"
  ip -4 route show default | while read -r line; do echo "@route $line"; done
  for i in $(ip -o -4 addr show up | awk '$2 != "lo" {print $2}' | sort -u); do
    i=${i%%@*}
    s=/sys/class/net/$i
    echo "@if $i"
    echo "@addr $(ip -o -4 addr show dev "$i" | awk '{print $4; exit}')"
    echo "@mtu $(cat $s/mtu)"
    [ -e $s/device ] && echo "@physical 1"
    [ -d $s/wireless ] || [ -e $s/phy80211 ] && echo "@wireless 1"
    echo "@speed $(cat $s/speed 2>/dev/null)"
    echo "@usbspeed $(cat $s/device/../speed 2>/dev/null)"
    udevadm info -q property -p $s 2>/dev/null | grep -E '^ID_(BUS|PATH|NET_DRIVER|VENDOR|MODEL|VENDOR_FROM_DATABASE|MODEL_FROM_DATABASE)=' | sed 's/^/@udev /'
    echo "@driver $(basename "$(readlink -f $s/device/driver 2>/dev/null)" 2>/dev/null)"
    tc qdisc show dev "$i" 2>/dev/null | sed 's/^/@tc /'
    gw=$(ip -4 route show default dev "$i" | awk '{for (n = 1; n < NF; n++) if ($n == "via") {print $(n + 1); exit}}')
    [ -n "$gw" ] && echo "@gw $gw $(ip neigh show "$gw" dev "$i" | awk '{for (n = 1; n < NF; n++) if ($n == "lladdr") print $(n + 1)}')"
    iw dev "$i" link 2>/dev/null | sed 's/^[[:space:]]*/@iw /'
  done
elif [ "$os" = Darwin ]; then
  echo "@model $(sysctl -n hw.model)"
  def=$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')
  gw=$(route -n get default 2>/dev/null | awk '/gateway:/ {print $2}')
  echo "@route default via $gw dev $def"
  ports=$(networksetup -listallhardwareports 2>/dev/null)
  for i in $(ifconfig -lu); do
    [ "$i" = lo0 ] && continue
    a=$(ifconfig "$i" | awk '/inet / {print $2, $4; exit}')
    [ -n "$a" ] || continue
    port=$(printf '%s\n' "$ports" | grep -B1 "^Device: $i\$" | sed -n 's/^Hardware Port: //p')
    echo "@if $i"
    echo "@addr $a"
    echo "@mtu $(ifconfig "$i" | sed -n 's/.* mtu \([0-9]*\).*/\1/p')"
    [ -n "$port" ] && echo "@physical 1" && echo "@port $port"
    [ "$i" = "$def" ] && echo "@gw $gw $(arp -n "$gw" 2>/dev/null | awk '{print $4; exit}')"
  done
fi
echo "@done"
exit 0; }
'''
