"""Guard against reading every hwmon sensor.

psutil.sensors_temperatures() reads all of /sys/class/hwmon, which on a Pi 5
includes the RP1 ADC (rp1_adc). On some kernels (seen on 6.12.47) that driver
leaks a spinlock: the next read spins forever, RCU stalls, and the machine
hangs or OOMs after days. Read the specific sensor you need instead (e.g.
/sys/class/thermal/thermal_zone0/temp for CPU temperature).
"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP_DIRS = {'.venv', 'venv', 'node_modules', '.git', '__pycache__'}


def test_no_sensors_temperatures_calls():
    offenders = []
    for path in ROOT.rglob('*.py'):
        if SKIP_DIRS & set(path.relative_to(ROOT).parts) or path.name == pathlib.Path(__file__).name:
            continue
        for n, line in enumerate(path.read_text(errors='ignore').splitlines(), 1):
            if 'sensors_temperatures(' in line and not line.lstrip().startswith('#'):
                offenders.append(f'{path.relative_to(ROOT)}:{n}')
    assert not offenders, 'psutil.sensors_temperatures() reads rp1_adc on a Pi 5 (kernel hang risk): ' + ', '.join(offenders)
