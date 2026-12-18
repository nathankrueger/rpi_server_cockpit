"""System statistics collection utilities."""
import os
import socket
import time

from utils.subprocess_helper import run as subprocess_run

import psutil

from app_state import DISK_MOUNT_POINT, network_stats_lock, network_stats_cache

# Cache for uname result
_uname_cache = None


def get_uname() -> str:
    """Get kernel version string."""
    global _uname_cache
    if not _uname_cache:
        _uname_cache = subprocess_run(
            ['uname', '-r'],
            capture_output=True,
            text=True,
            timeout=2
        ).stdout.strip()
    return _uname_cache


def _parse_top_processes(ps_output, n, sampler_parent_pid):
    """Parse `ps -eo pid,ppid,pcpu,comm` output into the top-N list.

    Drops the `ps` process that produced the output: it is our own child
    (ppid == sampler_parent_pid) and, since ps's %CPU is lifetime CPU time over
    lifetime wall time, a process that has done nothing but run for a few
    milliseconds always reads ~100% - it used to top the list on every sample.
    Any other `ps` (a user's, or one an automation runs) is kept.
    """
    processes = []
    for line in ps_output.strip().split('\n'):
        if len(processes) >= n:
            break
        parts = line.split(None, 3)  # pid, ppid, pcpu, comm (comm may contain spaces)
        if len(parts) < 4:
            continue
        pid, ppid, cpu, name = parts
        try:
            pid, ppid, cpu = int(pid), int(ppid), float(cpu)
        except ValueError:
            continue
        if name == 'ps' and ppid == sampler_parent_pid:
            continue
        processes.append({
            'name': name,
            'pid': pid,
            'cpu_percent': round(cpu, 1),
        })
    return processes


def get_top_cpu_processes(n=5):
    """Get top N processes by CPU usage using ps command (non-blocking).

    Uses ps which gives a coherent snapshot of CPU usage across all processes.
    Note ps's %CPU is averaged over each process's lifetime, not instantaneous.
    """
    try:
        result = subprocess_run(
            ['ps', '-eo', 'pid,ppid,pcpu,comm', '--sort=-pcpu', '--no-headers'],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode != 0:
            return []
        return _parse_top_processes(result.stdout, n, os.getpid())
    except Exception as e:
        print(f"Error getting top CPU processes: {e}")
        return []


def get_system_stats():
    """Get CPU, RAM, disk, and network statistics."""
    stats = {}

    stats['uname'] = get_uname()

    # CPU Usage - overall and per-core (non-blocking)
    # interval=None returns CPU usage since last call (or since module import on first call)
    stats['cpu_percent'] = psutil.cpu_percent(interval=None)
    stats['cpu_per_core'] = psutil.cpu_percent(interval=None, percpu=True)

    # Load average over 1, 5 and 15 minutes (reads /proc/loadavg; no subprocess)
    try:
        stats['load_avg'] = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        stats['load_avg'] = None

    # CPU Temperature (convert C to F)
    try:
        with open('/sys/class/thermal/thermal_zone0/temp', 'r') as f:
            cpu_temp_c = float(f.read().strip()) / 1000.0
            cpu_temp_f = (cpu_temp_c * 9/5) + 32
            stats['cpu_temp'] = round(cpu_temp_f, 1)
    except Exception as e:
        stats['cpu_temp'] = None
        print(f"Error reading CPU temperature: {e}")

    # GPU Temperature (convert C to F)
    try:
        result = subprocess_run(
            ['vcgencmd', 'measure_temp'],
            capture_output=True,
            text=True,
            timeout=2
        )
        if result.returncode == 0:
            # Parse output like "temp=46.6'C"
            temp_str = result.stdout.strip().split('=')[1].split("'")[0]
            gpu_temp_c = float(temp_str)
            gpu_temp_f = (gpu_temp_c * 9/5) + 32
            stats['gpu_temp'] = round(gpu_temp_f, 1)
        else:
            stats['gpu_temp'] = None
    except Exception as e:
        stats['gpu_temp'] = None
        print(f"Error reading GPU temperature: {e}")

    # RAM Usage
    ram = psutil.virtual_memory()
    stats['ram_percent'] = ram.percent
    stats['ram_used_gb'] = round(ram.used / (1024**3), 2)
    stats['ram_total_gb'] = round(ram.total / (1024**3), 2)

    # Disk Usage for specified mount point
    try:
        disk = psutil.disk_usage(DISK_MOUNT_POINT)
        stats['disk_percent'] = disk.percent
        stats['disk_free_gb'] = round(disk.free / (1024**3), 2)
        stats['disk_total_gb'] = round(disk.total / (1024**3), 2)
        stats['disk_mount'] = DISK_MOUNT_POINT
    except Exception as e:
        stats['disk_percent'] = 0
        stats['disk_free_gb'] = 0
        stats['disk_total_gb'] = 0
        stats['disk_mount'] = DISK_MOUNT_POINT
        print(f"Error reading disk stats: {e}")

    # Network Speed - read from cache (updated by background thread)
    with network_stats_lock:
        stats['upload_mbps'] = network_stats_cache['upload_mbps']
        stats['download_mbps'] = network_stats_cache['download_mbps']
        stats['network_interface'] = network_stats_cache['network_interface']

    # Get hostname and IP address
    try:
        stats['hostname'] = socket.gethostname()
        # IP of the primary interface, so it matches the speeds reported above
        addrs = psutil.net_if_addrs().get(stats['network_interface'], [])
        ipv4_addr = next((addr.address for addr in addrs if addr.family == socket.AF_INET), 'N/A')
        stats['ip_address'] = ipv4_addr
    except Exception as e:
        stats['hostname'] = 'Unknown'
        stats['ip_address'] = 'N/A'
        print(f"Error reading hostname/IP: {e}")

    # Get system uptime
    try:
        boot_time = psutil.boot_time()
        uptime_seconds = time.time() - boot_time
        days = int(uptime_seconds // 86400)
        hours = int((uptime_seconds % 86400) // 3600)
        minutes = int((uptime_seconds % 3600) // 60)
        stats['uptime'] = f"{days}d {hours}h {minutes}m"
    except Exception as e:
        stats['uptime'] = 'Unknown'
        print(f"Error reading uptime: {e}")

    # Get top CPU processes
    stats['top_cpu_processes'] = get_top_cpu_processes(5)

    return stats
