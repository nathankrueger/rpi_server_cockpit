"""What runs on a machine: a loop that prints a sample every few seconds, and
the one-off jobs (start / stop / restart, details, logs).

Everything goes over ssh's stdin, so nothing is installed. The loops wait for
the next sample *on* stdin: a line means "now, please", and its end (we closed
it, we crashed, the connection was cut) ends the loop.

Windows is asked through PowerShell, also when ssh lands in WSL: WSL is a VM
with its own memory and load, and sees none of Windows' services.
"""
import json
import shlex

TICK_S = 3

_ENV = 'export LC_ALL=C PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin:/usr/local/bin"'
UNIT_PROPS = 'Id,LoadState,ActiveState,SubState,NRestarts,ActiveEnterTimestampMonotonic,Result,ControlGroup'

# ---------------------------------------------------------------- Linux

# One CPU sensor, chosen by name: never a sweep of /sys/class/hwmon, which on a
# Pi 5 includes the RP1 ADC whose driver hangs the machine (see CLAUDE.md).
_LINUX_LOOP = r'''
echo "@cores $(nproc)"
echo "@os $(. /etc/os-release 2>/dev/null; echo "$PRETTY_NAME")"
temp=
for z in /sys/class/thermal/thermal_zone*; do
  case $(cat $z/type 2>/dev/null) in cpu-thermal|cpu_thermal|x86_pkg_temp) temp=$z/temp; break;; esac
done
[ -n "$temp" ] || for h in /sys/class/hwmon/hwmon*; do
  case $(cat $h/name 2>/dev/null) in k10temp|coretemp|zenpower) temp=$h/temp1_input; break;; esac
done
nv=$(command -v nvidia-smi)
amd=
for d in /sys/class/drm/card[0-9] /sys/class/drm/card[0-9][0-9]; do
  [ -r $d/device/gpu_busy_percent ] && amd="$amd $d/device"
done
page=$(getconf PAGESIZE)
# the adapter its traffic takes: of the default routes, the one that's preferred
adapter() {
  best= metric=
  while read -r i dest _ _ _ _ m mask _; do
    [ "$dest$mask" = 0000000000000000 ] && { [ -z "$metric" ] || [ "$m" -lt "$metric" ]; } && best=$i metric=$m
  done </proc/net/route
}
units() {
  tag=$1; shift
  systemctl "$@" 2>/dev/null | while IFS= read -r l; do
    echo "@$tag $l"
    case $l in ControlGroup=/*)
      sum=0
      while read -r p; do
        read -r _ rss _ </proc/$p/statm && sum=$((sum + rss * page))
      done 2>/dev/null </sys/fs/cgroup${l#ControlGroup=}/cgroup.procs
      echo "@$tag Rss=$sum";;
    esac
  done
}
wait=0.7      # a share of the time needs two looks: the second one soon
while :; do
  read -r l </proc/stat; echo "@stat $l"
  while read -r k v _; do case $k in MemTotal:|MemAvailable:) echo "@mem $k $v";; esac; done </proc/meminfo
  read -r l </proc/loadavg; echo "@load $l"
  read -r l </proc/uptime; echo "@up $l"
  adapter; [ -n "$best" ] && read -r rx </sys/class/net/$best/statistics/rx_bytes && read -r tx </sys/class/net/$best/statistics/tx_bytes && echo "@net $best $rx $tx"
  [ -n "$temp" ] && read -r l <$temp && echo "@temp $l"
  [ -n "$nv" ] && "$nv" --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits 2>/dev/null | sed 's/^/@nvidia /'
  for d in $amd; do
    echo "@amd $(cat $d/gpu_busy_percent $d/mem_info_vram_used $d/mem_info_vram_total 2>/dev/null | tr '\n' ' ')"
  done
  %(units)s
  echo "@end"
  read -t $wait -r _; rc=$?; wait=%(tick)s
  [ $rc = 0 ] || [ $rc -gt 128 ] || exit 0
done
'''


def linux_loop(services, tick=TICK_S):
    lines = []
    for kind, args in (('systemd', ''), ('systemd-user', '--user ')):
        names = [s['name'] for s in services if s['kind'] == kind]
        if names:
            lines.append(f'units {kind} {args}show --property={UNIT_PROPS} -- {shlex.join(names)}')
    # one group: bash reads the whole script before the loop starts reading stdin
    return '{ ' + _ENV + _LINUX_LOOP % {'units': '\n  '.join(lines) or ':', 'tick': tick} + '}\n'


def _systemctl(svc, sudo):
    if svc['kind'] == 'systemd-user':
        return 'systemctl --user'
    return 'sudo -n systemctl' if sudo else 'systemctl'


def linux_control(svc, action):
    # exactly what a sudoers line says (service.control): sudo compares every argument, a `--` too
    return f"{{ {_ENV}; {_systemctl(svc, True)} {action} {shlex.quote(svc['name'])}; exit $?; }}\n"


def linux_details(svc):
    quiet = '--lines=0 ' if svc.get('logs') is False else ''    # status ends with the journal's last lines
    return f"{{ {_ENV}; {_systemctl(svc, False)} status --no-pager {quiet}-- {shlex.quote(svc['name'])}; exit 0; }}\n"


def linux_logs(svc, lines):
    unit = '--user-unit' if svc['kind'] == 'systemd-user' else '--unit'
    return (f"{{ {_ENV}; journalctl {unit}={shlex.quote(svc['name'])} -n {int(lines)} "
            f"-o short-iso --no-hostname --no-pager 2>&1; exit 0; }}\n")


# ---------------------------------------------------------------- Windows

# Reads the real script from stdin, so it can be any length (a command line
# can't) and stdin stays open for the loop. No double quotes in here: it has to
# survive cmd.exe, bash and PowerShell.
_BOOT = ("$in=New-Object IO.StreamReader([Console]::OpenStandardInput());$s='';"
         "while(($l=$in.ReadLine()) -cne '#go'){if($l -eq $null){exit};$s+=$l+[char]10};"
         ". ([ScriptBlock]::Create($s))")
_POWERSHELL = '-NoProfile -NonInteractive -Command'


def windows_command():
    """The command for an sshd whose shell is Windows' own (shell_type cmd)."""
    return f'powershell.exe {_POWERSHELL} "{_BOOT}"'


def windows_script(body, wsl):
    """`body` as what ssh's stdin gets. In WSL a bash comes first."""
    script = body.strip('\n') + '\n#go\n'
    if not wsl:
        return script
    return ('cd /mnt/c; exec "$(command -v powershell.exe || echo /mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe)" '
            f'{_POWERSHELL} {shlex.quote(_BOOT)}\n' + script)


def _ps(value):
    """A PowerShell string literal."""
    return "'" + str(value).replace("'", "''") + "'"


_WIN_COMMON = r'''
$ErrorActionPreference = 'SilentlyContinue'; $ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
$out = [Console]::Out
$sched = New-Object -ComObject Schedule.Service; $sched.Connect(); $root = $sched.GetFolder('\')
function Listeners {
  $h = @{}
  foreach ($l in (netstat.exe -ano -p tcp) + (netstat.exe -ano -p tcpv6)) {
    $f = $l.Trim() -split '\s+'
    # this machine's own listeners: `tailscale serve` has the same port on the tailnet address
    if ($f.Count -ge 5 -and $f[2] -match ':0$' -and $f[1] -match '^(127\.0\.0\.1|0\.0\.0\.0|\[::1?\]):(\d+)$') { $h[[int]$Matches[2]] = [int]$f[-1] }
  }
  $h
}
'''

_WIN_LOOP = _WIN_COMMON + r'''
$spec = ConvertFrom-Json %(spec)s
$util = New-Object Diagnostics.PerformanceCounter('Processor Information', '%% Processor Utility', '_Total'); [void]$util.NextValue()
$busy = New-Object Diagnostics.PerformanceCounter('Processor Information', '%% Processor Time', '_Total'); [void]$busy.NextValue()
$queue = New-Object Diagnostics.PerformanceCounter('System', 'Processor Queue Length')
Add-Type -AssemblyName Microsoft.VisualBasic; $info = New-Object Microsoft.VisualBasic.Devices.ComputerInfo
$os = Get-CimInstance Win32_OperatingSystem
$smi = (Get-Command nvidia-smi.exe).Source
# Windows has no CPU temperature (its thermal zone is often a constant). Alienware's firmware
# does, for its Command Center; operation 4 only reads, sensor 1 is the CPU
# (Linux: Documentation/wmi/devices/alienware-wmi.rst, drivers/platform/x86/dell).
$awcc = Get-CimInstance -Namespace root/wmi AWCCWmiMethodFunction
$pids = @{}
# the adapter its traffic takes: of the default routes, the one that's preferred
function Adapter {
  $i = (Get-CimInstance Win32_IP4RouteTable -Filter 'Destination="0.0.0.0"' | sort Metric1 | select -First 1).InterfaceIndex
  foreach ($a in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) { try { if ($a.GetIPProperties().GetIPv4Properties().Index -eq $i) { return $a } } catch {} }
}
function Traffic { if ($nic) { $n = $nic.GetIPStatistics(); $nic.Name, $n.BytesReceived, $n.BytesSent, $clock.Elapsed.TotalSeconds } }
$clock = [Diagnostics.Stopwatch]::StartNew(); $looks = 0; $nic = Adapter
$out.WriteLine('@win ' + (ConvertTo-Json -Compress @{ os = $os.Caption; cores = [Environment]::ProcessorCount; net = @(Traffic) }))
function Tree($id, $kids, $ws) { $n = $ws[$id]; foreach ($k in $kids[$id]) { if ($k -ne $id) { $n += Tree $k $kids $ws } }; $n }
$next = $in.ReadLineAsync(); $wait = 700
while ($true) {
  if ($next.Wait($wait)) { if ($next.Result -eq $null) { exit }; $next = $in.ReadLineAsync() }
  $wait = %(tick)s * 1000
  $now = Get-Date; $looks++; if ($looks %% 20 -eq 0) { $nic = Adapter }
  $s = @{ net = @(Traffic); cpu = $util.NextValue(); busy = $busy.NextValue(); queue = $queue.NextValue()
          mem = @($info.TotalPhysicalMemory, $info.AvailablePhysicalMemory); up = ($now - $os.LastBootUpTime).TotalSeconds
          gpu = @(); svc = @{} }
  if ($awcc) { $s.temp = (Invoke-CimMethod -InputObject $awcc -MethodName Thermal_Information -Arguments @{ arg2 = [uint32]0x0104 }).argr }
  if ($smi) { $s.gpu = @(& $smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits) }
  if ($spec.Count) {
    $ws = @{}; $kids = @{}; $born = @{}
    foreach ($p in Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, WorkingSetSize, CreationDate) {
      $id = [int]$p.ProcessId; $ws[$id] = [double]$p.WorkingSetSize; $born[$id] = $p.CreationDate
      if (-not $kids[[int]$p.ParentProcessId]) { $kids[[int]$p.ParentProcessId] = @() }
      $kids[[int]$p.ParentProcessId] += $id
    }
    $ports = @{}; if ($spec | ? { $_.port }) { $ports = Listeners }
    foreach ($x in $spec) {
      $r = @{}; $id = 0
      if ($x.kind -eq 'windows-task') {
        $t = $null; $t = $root.GetTask($x.name)
        if ($t) { $r.state = [int]$t.State; $r.result = $t.LastTaskResult; if ($t.State -eq 4) { $r.age = ($now - $t.LastRunTime).TotalSeconds } }
      } else {
        $v = $null; $v = Get-Service -Name $x.name
        if ($v) {
          $r.state = [string]$v.Status
          if ($v.Status -eq 'Running') {
            if (-not $pids[$x.name] -or -not $ws[$pids[$x.name]]) { $pids[$x.name] = [int](Get-CimInstance -Query ('SELECT ProcessId FROM Win32_Service WHERE Name="' + $v.Name + '"')).ProcessId }
            $id = $pids[$x.name]
          } else { $pids.Remove($x.name) }
        }
      }
      if ($x.port) { $id = [int]$ports[[int]$x.port]; $r.listening = [bool]$id }
      if ($id) { $r.mem = Tree $id $kids $ws; if ($born[$id]) { $r.age = ($now - $born[$id]).TotalSeconds } }
      $s.svc[$x.id] = $r
    }
  }
  $out.WriteLine('@sample ' + (ConvertTo-Json -Compress -Depth 4 $s)); $out.Flush()
}
'''


def windows_loop(services, tick=TICK_S):
    spec = [{k: s.get(k) for k in ('id', 'kind', 'name', 'port')} for s in services]
    return _WIN_LOOP % {'spec': _ps(json.dumps(spec)), 'tick': tick}


_WIN_CONTROL = _WIN_COMMON + r"""
$x = ConvertFrom-Json %(svc)s; $act = %(action)s
function Fail($m) { $out.WriteLine('@err ' + (($m + '') -replace '\s+', ' ')); exit 1 }
function Owner { if ($x.port) { [int](Listeners)[[int]$x.port] } else { 0 } }
function Task { $t = $null; $t = $root.GetTask($x.name); if (-not $t) { Fail ('Windows has no scheduled task named ' + $x.name) }; $t }
function StopTask {
  (Task).Stop(0)
  $end = (Get-Date).AddSeconds(25)
  while ($true) {
    $o = Owner
    if ((Task).State -ne 4 -and -not $o) { return }
    $p = $null; if ($o) { $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $o) }
    # started by hand, not by the task: only what the config says is this program
    if ($p -and $x.process -and ($p.CommandLine + '').IndexOf($x.process, [StringComparison]::OrdinalIgnoreCase) -ge 0) { Stop-Process -Id $o -Force }
    elseif ((Get-Date) -gt $end.AddSeconds(-10) -and $p -and (Task).State -ne 4) { Fail ('Its task ended, but ' + $p.Name + ' still has port ' + $x.port) }
    if ((Get-Date) -gt $end) { Fail 'It is still running' }
    Start-Sleep -Milliseconds 400
  }
}
function StartTask {
  if (Owner) { return }
  [void](Task).Run($null)
  $end = (Get-Date).AddSeconds(5)
  while ((Task).State -ne 4 -and (Get-Date) -lt $end) { Start-Sleep -Milliseconds 150 }
  Start-Sleep -Milliseconds 1200
  $t = Task; if ($t.State -ne 4) { Fail ('It ended right away (exit code ' + $t.LastTaskResult + ')') }
}
if ($x.kind -eq 'windows-task') {
  if ($act -ne 'start') { StopTask }
  if ($act -ne 'stop') { StartTask }
} else {
  try {
    if ($act -eq 'start') { Start-Service -Name $x.name -ErrorAction Stop }
    if ($act -eq 'stop') { Stop-Service -Name $x.name -Force -ErrorAction Stop }
    if ($act -eq 'restart') { Restart-Service -Name $x.name -Force -ErrorAction Stop }
  } catch { Fail $_.Exception.Message }
}
$out.WriteLine('@ok')
"""

_WIN_DETAILS = _WIN_COMMON + r"""
$x = ConvertFrom-Json %(svc)s
function Say($k, $v) { if ($v -ne $null -and $v -ne '') { $out.WriteLine('@out ' + ($k + ':').PadRight(14) + $v) } }
$id = 0
if ($x.kind -eq 'windows-task') {
  $t = $null; $t = $root.GetTask($x.name)
  Say 'Task' $x.name
  if (-not $t) { Say 'State' 'Not found' } else {
    Say 'State' (@('Unknown', 'Disabled', 'Queued', 'Ready (not running)', 'Running')[$t.State])
    if ($t.LastRunTime.Year -gt 2000) { Say 'Last start' $t.LastRunTime }
    Say 'Last result' ('0x{0:X}' -f $t.LastTaskResult)
    foreach ($a in $t.Definition.Actions) { Say 'Program' $a.Path; Say 'Arguments' $a.Arguments; Say 'Folder' $a.WorkingDirectory }
  }
} else {
  $v = $null; $v = Get-CimInstance -Query ('SELECT * FROM Win32_Service WHERE Name="' + $x.name + '"')
  Say 'Service' $x.name
  if (-not $v) { Say 'State' 'Not found' } else { Say 'Name' $v.DisplayName; Say 'State' $v.State; Say 'Starts' $v.StartMode; Say 'Program' $v.PathName; $id = [int]$v.ProcessId }
}
if ($x.port) { $id = [int](Listeners)[[int]$x.port]; Say 'Port' ([string]$x.port + $(if ($id) { ', answering' } else { ', nothing there' })) }
if ($id) {
  $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $id)
  Say 'Process' ($p.Name + ' (pid ' + $id + ')'); Say 'Since' $p.CreationDate; Say 'Command' $p.CommandLine
}
"""

_WIN_LOGS = _WIN_COMMON + r"""
$f = %(file)s
if (Test-Path -LiteralPath $f) { Get-Content -LiteralPath $f -Tail %(lines)d -Encoding UTF8 | %% { $out.WriteLine('@out ' + $_) } }
else { $out.WriteLine('@out No log yet: ' + $f) }
"""


def _svc_json(svc):
    return _ps(json.dumps({k: svc.get(k) for k in ('kind', 'name', 'port', 'process')}))


def windows_control(svc, action):
    return _WIN_CONTROL % {'svc': _svc_json(svc), 'action': _ps(action)}


def windows_details(svc):
    return _WIN_DETAILS % {'svc': _svc_json(svc)}


def windows_logs(svc, lines):
    return _WIN_LOGS % {'file': _ps(svc['log_file']), 'lines': int(lines)}
