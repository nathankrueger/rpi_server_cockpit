"""Reading what the machines print: the network look (scripts.PROBE), iperf3's
interval and summary lines, ping replies. Pure functions."""
import ipaddress
import re

_IFACE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,30}$')
_TAILNET = ipaddress.ip_network('100.64.0.0/10')

# ------------------------------------------------------------------- iperf3

_LINE = re.compile(r'^\[\s*(\d+|SUM)\](?:\[[^\]]*\])?\s+([\d.]+)-([\d.]+)\s+sec\s+[\d.]+\s+\w*Bytes\s+'
                   r'([\d.]+)\s+Mbits/sec\s*(.*)$')


def iperf_line(line, streams=1):
    """One interval or summary line as {start, end, mbps, retr, role}, else None.
    role: 'sender' / 'receiver' on a summary line, None on an interval. With more
    than one stream only the [SUM] lines count. Needs `-f m`."""
    m = _LINE.match(line.strip())
    if not m or (m.group(1) == 'SUM') != (streams > 1):
        return None
    rest = m.group(5).split()
    role = rest[-1] if rest and rest[-1] in ('sender', 'receiver') else None
    retr = int(rest[0]) if rest and rest[0].isdigit() else None
    return {'start': float(m.group(2)), 'end': float(m.group(3)), 'mbps': float(m.group(4)), 'retr': retr, 'role': role}


def listening_port(line):
    m = re.match(r'^Server listening on (\d+)', line)
    return int(m.group(1)) if m else None


def iperf_error(line):
    m = re.match(r'^iperf3: (?:error - )?(.*)$', line.strip())
    return m.group(1).strip() if m and 'error' in line else None


def ping_ms(line):
    m = re.search(r'\btime[=<]([\d.]+)\s*ms', line)
    return float(m.group(1)) if m else None


def tailscale_path(line):
    """'pong from X (100.…) via 1.2.3.4:41641 in 23ms' -> how it got there:
    {'type': 'lan' | 'direct' | 'relay', 'relay': 'sea' | None}. Never the
    address: across the internet it's someone's public one."""
    m = re.search(r'\bpong from .* via (?:DERP\(([^)]*)\)|(\S+)) in ', line)
    if not m:
        return None
    if m.group(1) is not None:
        return {'type': 'relay', 'relay': m.group(1)}
    host = m.group(2).rsplit(':', 1)[0].strip('[]')
    try:
        private = ipaddress.ip_address(host).is_private
    except ValueError:
        private = False
    return {'type': 'lan' if private else 'direct', 'relay': None}


# ------------------------------------------------------- a machine's network

def probe(text):
    """scripts.PROBE's output as facts, or None if it isn't (cut short, or some
    other shell's words)."""
    top, adapters, cur, routes, done = {}, [], None, [], False
    for line in text.splitlines():
        if not line.startswith('@'):
            continue
        key, _, value = line[1:].partition(' ')
        value = value.strip()
        if key == 'done':
            done = True
        elif key == 'route':
            routes.append(value)
        elif key == 'if':
            cur = {'name': value, 'udev': {}, 'tc': [], 'iw': []}
            adapters.append(cur)
        elif cur is None:
            top[key] = value
        elif key == 'udev':
            k, _, v = value.partition('=')
            cur['udev'][k] = v
        elif key in ('tc', 'iw'):
            cur[key].append(value)
        else:
            cur[key] = value
    if not done or not top.get('os'):
        return None
    metrics = _route_metrics(routes)
    model = _model(top.get('model'))
    out = [a for a in (_adapter(a, metrics, model) for a in adapters) if a]
    # the router's hardware address tells two networks with the same numbers
    # apart; an idle second adapter may not have asked for it lately
    for a in out:
        if a['gw_ip'] and not a['gw']:
            a['gw'] = next((b['gw'] for b in out if b['gw'] and b['net'] == a['net'] and b['gw_ip'] == a['gw_ip']), None)
    out.sort(key=lambda a: (a['kind'] == 'tailscale', a['metric'], a['name']))
    iperf = re.search(r'\b(\d+\.\d+)', top.get('iperf', ''))
    return {
        'os': {'Darwin': 'macOS'}.get(top['os'], top['os']), 'host': top.get('host') or None, 'model': model,
        'wsl': 'wsl' in top, 'iperf': iperf.group(1) if iperf else None, 'bind_dev': 'binddev' in top,
        'cc': top.get('cc') or None, 'cc_allowed': (top.get('ccallowed') or '').split(),
        'qdisc': top.get('qdisc') or None, 'adapters': out,
    }


def _route_metrics(routes):
    """{adapter: metric} of the default routes (no metric = 0, the best)."""
    out = {}
    for r in routes:
        dev = re.search(r'\bdev (\S+)', r)
        metric = re.search(r'\bmetric (\d+)', r)
        if dev:
            m = int(metric.group(1)) if metric else 0
            out[dev.group(1)] = min(m, out.get(dev.group(1), m))
    return out


def _model(raw):
    s = re.sub(r'\s+', ' ', raw or '').strip()
    s = re.sub(r'\s+Rev [\d.]+$', '', s)
    return s or None


def _adapter(a, metrics, model):
    name = a['name']
    net = _network(a.get('addr', ''))
    if not _IFACE.match(name) or net is None:
        return None
    u = a['udev']
    path, driver = u.get('ID_PATH', ''), a.get('driver') or u.get('ID_NET_DRIVER') or None
    port = a.get('port', '')                                # macOS: "Wi-Fi", "USB 10/100/1000 LAN"
    if net.ip in _TAILNET and re.match(r'(tailscale|utun|ts)\d*$', name):
        kind = 'tailscale'
    elif 'wireless' in a or port == 'Wi-Fi':
        kind = 'wifi'
    elif 'physical' in a:
        kind = 'ethernet'
    elif name in metrics:
        kind = 'virtual'                                    # WSL's, a VM's: its only way out
    else:
        return None                                         # containers, bridges, other VPNs
    if kind in ('tailscale', 'virtual'):
        bus = None
    elif u.get('ID_BUS') == 'usb' or '-usb-' in path or 'USB' in port:
        bus = 'usb'
    elif u.get('ID_BUS') == 'pci' or path.startswith('pci-'):
        bus = 'pci'
    else:
        bus = 'onboard'
    gw = (a.get('gw') or '').split()
    speed = _int(a.get('speed'))
    return {
        'name': name, 'kind': kind, 'bus': bus, 'label': _label(kind, bus),
        'product': _product(u, driver) if bus in ('usb', 'pci') else None,
        'driver': driver if kind in ('wifi', 'ethernet') else None,
        'addr': str(net.ip), 'net': 'tailnet' if kind == 'tailscale' else str(net.network),
        'metric': metrics.get(name, 1 << 30), 'default': name in metrics and metrics[name] == min(metrics.values()),
        'mtu': _int(a.get('mtu')), 'qdisc': _qdisc(a['tc']),
        'speed': speed if kind == 'ethernet' and speed and speed > 0 else None,
        'usb': _usb(a.get('usbspeed')) if bus == 'usb' else None,
        'wifi': _wifi(a['iw']) if kind == 'wifi' else None,
        'gw_ip': gw[0] if gw else None, 'gw': _mac(gw[1]) if len(gw) > 1 else None,
    }


def _network(value):
    """'192.168.1.45/24' (Linux) or '192.168.1.45 0xffffff00' (macOS)."""
    addr, _, mask = value.replace('/', ' ').partition(' ')
    try:
        bits = bin(int(mask, 16)).count('1') if mask.startswith('0x') else int(mask)
        return ipaddress.IPv4Interface(f'{addr}/{bits}')
    except ValueError:
        return None


def _mac(s):
    parts = s.lower().split(':')                            # macOS drops leading zeros
    if len(parts) != 6 or not all(re.match(r'^[0-9a-f]{1,2}$', p) for p in parts):
        return None
    return ':'.join(p.zfill(2) for p in parts)


def _int(s):
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def _label(kind, bus):
    if kind == 'tailscale':
        return 'Tailscale'
    if kind == 'virtual':
        return 'Virtual adapter'
    what = {'wifi': 'WiFi', 'ethernet': 'Ethernet'}[kind]
    return {'usb': f'USB {what} adapter', 'pci': f'Built-in {what}', 'onboard': f'On-board {what}'}[bus]


_GENERIC = re.compile(r'^(?:wireless|wlan|wi-?fi|802\.?11\w*|usb|network|ethernet|nic|adapter|device|controller|lan|[\s/.-])+$', re.I)
_COMPANY = re.compile(r',?\s+(?:Inc|Corp|Corporation|Co|Ltd|Limited|Semiconductor|Technologies|Technology|Systems)\b\.?,?', re.I)


def _product(udev, driver):
    """What the adapter calls itself: 'MediaTek MT7921U', 'Realtek RTL8125 2.5GbE Controller'."""
    vendor = udev.get('ID_VENDOR_FROM_DATABASE') or udev.get('ID_VENDOR') or ''
    vendor = _COMPANY.sub('', ' ' + vendor.replace('_', ' ')).strip(' ,.')
    if vendor.upper() == 'MEDIATEK':
        vendor = 'MediaTek'
    if re.match(r'^(0x)?[0-9a-f]{4}$', vendor):
        vendor = ''
    model = (udev.get('ID_MODEL_FROM_DATABASE') or udev.get('ID_MODEL') or '').replace('_', ' ').strip()
    if not model or _GENERIC.match(model) or re.match(r'^(0x)?[0-9a-f]{4}$', model):
        # a USB stick that calls itself "Wireless Device": its driver names the chip
        chip = re.match(r'^(?:rt[wl]\w*_)?((?:mt|rtl?|ath)?\d{3,}\w*|ath\w+)$', driver or '')
        model = chip.group(1).upper() if chip else ''
    return ' '.join(p for p in (vendor, model) if p) or None


def _usb(speed):
    n = _int(speed)
    if not n:
        return None
    if n >= 5000:
        return f'USB 3 ({n // 1000} Gbps)'
    return f'USB 2 ({n} Mbps)' if n == 480 else f'USB ({n} Mbps)'


def _qdisc(lines):
    """The adapter's own packet scheduler; under `mq` it's its queues' that counts."""
    kinds = []
    for line in lines:
        m = re.match(r'^qdisc (\S+)', line)
        if m and m.group(1) not in kinds:
            kinds.append(m.group(1))
    if len(kinds) > 1 and kinds[0] == 'mq':
        return kinds[1]
    return kinds[0] if kinds else None


def _wifi(lines):
    """`iw dev X link`, in short. bssid says which access point: two machines on
    one share its air time."""
    text = '\n'.join(lines)
    bssid = re.search(r'^Connected to ([0-9a-f:]{17})', text, re.M)
    if not bssid:
        return None
    freq = re.search(r'^freq: ([\d.]+)', text, re.M)
    signal = re.search(r'^signal: (-?\d+)', text, re.M)
    rates = {d: re.search(rf'^{d} bitrate: ([\d.]+) MBit/s(.*)$', text, re.M) for d in ('tx', 'rx')}
    info = ' '.join(m.group(2) for m in rates.values() if m)
    mhz = float(freq.group(1)) if freq else 0
    width = re.search(r'(\d+)MHz', info)
    gen = next((g for tag, g in (('EHT', 7), ('HE-', 6), ('VHT', 5), ('MCS', 4)) if tag in info), None)
    if gen == 6 and mhz >= 5925:
        gen = '6E'
    return {
        'bssid': bssid.group(1), 'band': None if not mhz else '2.4 GHz' if mhz < 3000 else '5 GHz' if mhz < 5925 else '6 GHz',
        'width': int(width.group(1)) if width else None, 'gen': f'WiFi {gen}' if gen else None,
        'signal': int(signal.group(1)) if signal else None,
        'tx': round(float(rates['tx'].group(1))) if rates['tx'] else None,
        'rx': round(float(rates['rx'].group(1))) if rates['rx'] else None,
    }
