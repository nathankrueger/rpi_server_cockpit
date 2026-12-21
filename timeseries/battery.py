"""
Battery life: how full a battery is and when it will be empty, from nothing
but its voltage (a sensor node reports millivolts, not current).

The method is the voltage-based fuel gauge of the battery industry (e.g. TI
application note SLUAAA1), for the case it's accurate in: a constant load,
small next to the battery (below C/10, so the voltage under load is the
open-circuit voltage to within a few mV).

1. **Voltage -> state of charge** through a discharge curve: a table of
   voltage against charge left. Voltage doesn't fall evenly (it's steep when
   full, flat in the middle, a cliff at the end), so a straight line through
   the *voltage* gives the wrong date; charge does fall evenly.
2. **State of charge -> time.** A constant load takes the same charge every
   hour, so charge against time is a straight line: fit it (least squares)
   over the present discharge for the rate, and follow that from the charge
   left now to empty.

**Curves.** CURVES are measured ones for the common chemistries. Cells of one
chemistry still differ (halfway down, 10-15 points of charge between an
18650 made for power and one made for capacity), so the best curve is the
battery's own: SLUAAA1 makes it by discharging the battery once, at the load
it will really have, logging the voltage. A node that ran flat with this
dashboard recording it has done exactly that: at a constant load, the share
of the run still to go *is* the charge left. full_discharge() finds such a run
in a series' history. "Automatic" uses the series' own, else the latest from
the same sensor on another node, and any other voltage series can be picked.
Checked by replaying one node's five discharges of 2026 (2-7 days long, one to
flat, four recharged between 3.6 and 3.9 V), asking at every 5% of each from
20% on. With the flat run's curve the other four ended within 2% of their
length of the prediction (median; 80% of the answers within 8%), with the
typical `liion` curve within 7% (14%), and the end fell inside the range given
76% and 81% of the time. The wrong kind of cell's curve is off by a quarter
(median) and right half the time.

**Which readings to fit.** Only those since the battery was last charged
(split_runs(): a rise of CHARGE_RISE), and of those only the last stretch at
one steady load (steady_part()): what follows the last surge (a day at ten
times the load), and from there on only what's straight to within the curve's
own error. A charger's float, new firmware that sleeps longer, or a battery
swapped for a fuller one all bend the line. Dropping the first hours or days
of a run as "settling" was tried and made the backtest no better.

**How sure.** The error is not noise (the fit averages thousands of readings)
but the curve: it's typically off by `sigma` points of charge. The charge left
is off by that much, and the rate by two such errors over the charge used so
far, so an estimate starts vague and tightens as the battery drains. The range
is one such error each way, on a log scale (a time left is a ratio), and holds
the true end about three times in four. Known no better than VAGUE, no end
date is given at the late side, only how long it lasts at least: "between
March and the April after next" is no answer.
"""
import math
from bisect import bisect_left
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from .analysis import DAY, HOUR, Analysis, AnalysisError, Context, Field, register

Points = List[Tuple[float, float]]          # (time, volts per cell or charge %)

CHARGE_RISE = 0.01          # a rise of 1% of the voltage (40 mV on a Li-ion cell) is a charge, not noise
MIN_SPAN_S = 6 * HOUR       # nothing is said about a discharge shorter than this
SETTLED = 0.995             # a charger lets go where the voltage last leaves this share of its peak
STEADY_MIN_S = 6 * HOUR     # a load change is believed once the new load has lasted this long
BEND_RATIO = 2.0            # a load change at least doubles or halves the rate ...
BEND_SIGMAS = 4 / 3         # ... bends further from one line than this many times the curve's error ...
BEND_GAIN = 0.7             # ... and two lines then leave at most this share of one line's squared error
SURGE_S = 12 * HOUR         # a spell at least this long ...
SURGE_RATIO = 10.0          # ... draining this many times faster than everything since is another load,
SURGE_USED = 2.0            # ... whatever the curve, if it took this many points of charge
OWN_SIGMA = 2.5             # points of charge a battery's own recorded curve is typically off by
BORROWED_SIGMA = 3.0        # ... another battery of the same kind
VAGUE = 0.5                 # a time left known no better than this (a factor of 1.6 each way) gets no end date
FULL = 97.0                 # above this charge (%) a battery is on its charger, or just off it
RUN_MIN_S = 12 * HOUR       # shortest recorded discharge worth using as a curve
RUN_KNEE = 0.2              # its last 5% of time drops this share of its voltage: it ran flat
NOW_POINTS = 5              # the charge left is the median of this many latest readings
FORECAST_POINTS = 80
HISTORY_POINTS = 300


@dataclass
class Curve:
    label: str
    points: List[Tuple[float, float]]       # (charge %, volts per cell), falling
    empty: float                            # volts per cell where it's done
    sigma: float                            # points of charge it may be off by
    charging: float = 4.3                   # highest volts per cell ever seen (tells the cells in series)
    cells: Tuple[int, ...] = tuple(range(1, 17))
    note: Optional[str] = None
    _v: list = field(default_factory=list, repr=False)
    _s: list = field(default_factory=list, repr=False)

    def __post_init__(self):
        for s, v in sorted(self.points):    # rising in both, ties in voltage dropped
            if not self._v or v > self._v[-1]:
                self._v.append(v)
                self._s.append(s)

    def charge(self, v: float) -> float:
        """Charge left (%) at a voltage, straight between the table's points."""
        return _interp(self._v, self._s, v)

    def voltage(self, s: float) -> float:
        return _interp(self._s, self._v, s)


def _interp(xs: Sequence[float], ys: Sequence[float], x: float) -> float:
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    i = bisect_left(xs, x)
    x0, x1 = xs[i - 1], xs[i]
    return ys[i - 1] + (ys[i] - ys[i - 1]) * (x - x0) / (x1 - x0)


CURVES = {
    # An energy cell, the kind sensors run on: open-circuit voltage of an LG M50
    # (NMC811) as measured by Chen et al. 2020 (J. Electrochem. Soc. 167 080534,
    # the PyBaMM "Chen2020" set), between its 4.2 V and 2.5 V limits.
    'liion': Curve('Li-ion, high capacity (most 18650, 21700)', [
        (100, 4.200), (95, 4.124), (90, 4.097), (85, 4.081), (80, 4.042), (75, 3.994), (70, 3.948), (65, 3.890),
        (60, 3.841), (55, 3.798), (50, 3.751), (45, 3.705), (40, 3.667), (35, 3.629), (30, 3.581), (25, 3.529),
        (20, 3.485), (15, 3.434), (10, 3.296), (7.5, 3.211), (5, 3.109), (2.5, 2.921), (1, 2.711), (0, 2.499)],
        empty=3.0, sigma=6),
    # Measured: C/20 discharge at 25 °C of a Samsung INR18650-20R (NMC), CALCE
    # (University of Maryland) battery data, "low current OCV" test SP20-1.
    'liion-power': Curve('Li-ion, high power (tool and vape cells)', [
        (100, 4.180), (95, 4.092), (90, 4.029), (85, 3.970), (80, 3.913), (75, 3.860), (70, 3.809), (65, 3.761),
        (60, 3.714), (55, 3.665), (50, 3.634), (45, 3.613), (40, 3.596), (35, 3.582), (30, 3.567), (25, 3.549),
        (20, 3.517), (15, 3.470), (10, 3.429), (7.5, 3.414), (5, 3.378), (2.5, 3.214), (1, 3.013), (0, 2.568)],
        empty=3.0, sigma=6),
    # Measured here: a 3000 mAh, 1S pouch pack (MakerFocus) in a sensor node, run
    # from full to flat in 171 h (C/170) at 65 °F, October 2026. The resting-voltage
    # chart that circulates for hobby LiPo packs read 15 points low against it.
    'lipo': Curve('LiPo pouch', [
        (100, 4.195), (95, 4.101), (90, 4.045), (85, 4.024), (80, 3.999), (75, 3.947), (70, 3.913), (65, 3.886),
        (60, 3.846), (55, 3.780), (50, 3.729), (45, 3.682), (40, 3.652), (35, 3.627), (30, 3.606), (25, 3.574),
        (20, 3.540), (15, 3.496), (10, 3.455), (7.5, 3.435), (5, 3.349), (2.5, 3.151), (1, 2.848), (0, 2.622)],
        empty=3.0, sigma=6),
    # Measured: C/20 discharge at 25 °C of an A123 26650 (LiFePO4), CALCE, OCV25-20120905.
    'lifepo4': Curve('LiFePO4', [
        (100, 3.463), (95, 3.337), (90, 3.328), (85, 3.325), (80, 3.322), (75, 3.315), (70, 3.292), (65, 3.286),
        (60, 3.284), (55, 3.282), (50, 3.281), (45, 3.279), (40, 3.276), (35, 3.262), (30, 3.245), (25, 3.233),
        (20, 3.215), (15, 3.195), (10, 3.178), (7.5, 3.146), (5, 3.067), (2.5, 2.926), (1, 2.749), (0, 2.596)],
        empty=2.8, sigma=12, charging=3.7,
        note='A LiFePO4 cell holds almost the same voltage from 90% to 30%, so this is a rough guide until it nears empty.'),
    # Resting voltages from battery makers' charts (Trojan), flooded lead-acid.
    'lead': Curve('Lead-acid', [
        (100, 2.122), (90, 2.103), (80, 2.083), (70, 2.062), (60, 2.040), (50, 2.017), (40, 1.993), (30, 1.969),
        (20, 1.943), (10, 1.918), (0, 1.75)],
        empty=1.918, sigma=6, charging=2.45, cells=(1, 2, 3, 6, 12, 24)),
}


# ------------------------------------------------------------------ readings
def despike(points: Points) -> Points:
    """Median of three: a single wild reading (an ADC glitch) can't start a run."""
    if len(points) < 3:
        return list(points)
    mid = [(points[i][0], sorted((points[i - 1][1], points[i][1], points[i + 1][1]))[1])
           for i in range(1, len(points) - 1)]
    return [points[0]] + mid + [points[-1]]


def split_runs(points: Points) -> List[Points]:
    """The discharges in a history. A new one starts at each charge (a rise of
    CHARGE_RISE above the lowest point so far), from the last reading at its
    top: the climb there, and the rest at the top until the charger lets go,
    are part of no discharge."""
    if not points:
        return []
    runs = []                               # [first, one past the last]
    start = first = 0                       # its last and first reading at the top
    low = peak = points[0][1]

    def close(end):                         # a voltage that never fell has no last one: keep it all
        runs.append((first if low == peak else start, end))

    for i, (_, v) in enumerate(points):
        if v > low * (1 + CHARGE_RISE):
            close(i)
            start, first, low, peak = i, i, v, v
        elif v > peak:
            start, first, low, peak = i, i, v, v
        elif v == peak:
            start, low = i, v
        else:
            low = min(low, v)
    close(len(points))
    return [points[a:b] for a, b in runs if b - a > 1]


def full_discharge(points: Points, now: float) -> Optional[Points]:
    """The latest run of a battery from full to flat in this history, or None.
    Flat is the cliff at the end of every chemistry's curve; full is near the
    highest voltage the series ever had."""
    if not points:
        return None
    top = max(v for _, v in points)
    for run in reversed(split_runs(points)):
        # A charger holds the voltage at the top for as long as it's plugged in,
        # which is no part of the discharge: start where it lets go.
        run = run[max(i for i, (_, v) in enumerate(run) if v >= run[0][1] * SETTLED):]
        span = run[-1][0] - run[0][0]
        if len(run) < 12 or span < RUN_MIN_S or run[0][1] < top * 0.96:
            continue
        if max(b[0] - a[0] for a, b in zip(run, run[1:])) > span * 0.1:
            continue                        # a hole in the recording: its times say nothing
        if now - run[-1][0] < 6 * HOUR and run[-1][0] == points[-1][0]:
            continue                        # still going
        drop = run[0][1] - run[-1][1]
        knee = _interp([t for t, _ in run], [v for _, v in run], run[-1][0] - span * 0.05)
        if drop > run[0][1] * 0.1 and knee - run[-1][1] >= drop * RUN_KNEE:
            return run
    return None


def curve_from_run(run: Points, label: str, sigma: float) -> Curve:
    """A recorded discharge as a curve: at a constant load, the share of its
    time still to go is the charge left."""
    t0, t1 = run[0][0], run[-1][0]
    step = max(1, len(run) // 100)
    picked = [p for i, p in enumerate(run) if i % step == 0 or i >= len(run) - 12]
    low = math.inf
    points = []
    for t, v in picked:                     # never rising, so a voltage has one charge
        low = min(low, v)
        points.append((100 * (t1 - t) / (t1 - t0), low))
    return Curve(label, points, empty=points[-1][1], sigma=sigma)


# ----------------------------------------------------------------------- fit
class _Line:
    """Least-squares lines through any stretch of points, from prefix sums."""

    def __init__(self, points: Points):
        self.t0 = points[0][0]
        n = sx = sy = sxx = sxy = syy = 0.0
        self.sums = [(n, sx, sy, sxx, sxy, syy)]
        for t, y in points:
            x = (t - self.t0) / DAY
            n, sx, sy, sxx, sxy, syy = n + 1, sx + x, sy + y, sxx + x * x, sxy + x * y, syy + y * y
            self.sums.append((n, sx, sy, sxx, sxy, syy))

    def fit(self, i: int, j: int) -> Tuple[float, float, float]:
        """(slope per day, value at t0, sum of squared errors) over points[i:j]."""
        n, sx, sy, sxx, sxy, syy = (b - a for a, b in zip(self.sums[i], self.sums[j]))
        dx = sxx - sx * sx / n
        slope = (sxy - sx * sy / n) / dx if dx > 1e-12 else 0.0
        icept = (sy - slope * sx) / n
        return slope, icept, max(0.0, syy - icept * sy - slope * sxy)


def after_surge(points: Points, line: _Line) -> int:
    """Index where the last spell of a far heavier load ended (a day of testing,
    a radio stuck on): no curve is wrong enough to look like one, so this holds
    even with a curve that fits badly. 0 if there's none."""
    n, end_t = len(points), points[-1][0]
    found = i = 0
    for k in range(3, n - 3):
        if end_t - points[k][0] < 2 * STEADY_MIN_S:
            break
        while points[k][0] - points[i + 1][0] >= SURGE_S:
            i += 1
        if points[k][0] - points[i][0] < SURGE_S or k - i < 3:
            continue
        before, after = -line.fit(i, k + 1)[0], -line.fit(k, n)[0]
        used = before * (points[k][0] - points[i][0]) / DAY
        if used >= SURGE_USED and before >= SURGE_RATIO * max(after, 1e-9):
            found = k
    return found


def steady_part(points: Points, sigma: float) -> int:
    """Index where the last stretch at one steady load starts: past the last
    surge, and then, while the readings bend away from one line by more than
    the curve's own error (`sigma` points of charge) could explain and the rates
    each side differ like two loads, cut at the bend and keep the later piece."""
    line = _Line(points)
    start, n = after_surge(points, line), len(points)
    end_t = points[-1][0]
    while True:
        slope, icept, sse = line.fit(start, n)
        if max(abs(y - icept - slope * (t - line.t0) / DAY) for t, y in points[start:]) <= BEND_SIGMAS * sigma:
            return start
        best = None
        for k in range(start + 3, n - 3):
            if end_t - points[k][0] < STEADY_MIN_S:
                break
            total = line.fit(start, k)[2] + line.fit(k, n)[2]
            if best is None or total < best[0]:
                best = (total, k)
        if best is None or best[0] > sse * BEND_GAIN:
            return start
        before, after = -line.fit(start, best[1])[0], -line.fit(best[1], n)[0]
        if max(before, after) < BEND_RATIO * max(1e-9, min(before, after)):
            return start
        start = best[1]


@dataclass
class Estimate:
    charge: float           # % of the usable charge left at the last reading
    rate: float             # % of the usable charge per day
    err: float              # how far off the time left may be, as a log ratio: likely within a factor e^±err
    used: float             # % used over the fitted stretch
    fit_from: float         # % where the fitted line starts
    start: float            # the fitted stretch
    last: float             # time of the last reading
    empty_at: float
    soonest: float
    latest: float


def estimate(points: Points, curve: Curve, empty: float) -> Estimate:
    """Fit charge against time over `points` (volts per cell) and follow it to `empty`."""
    floor = curve.charge(empty)
    usable = max(1e-6, 100 - floor)
    soc = [(t, (curve.charge(v) - floor) * 100 / usable) for t, v in points]
    slope, icept, _ = _Line(soc).fit(0, len(soc))
    rate = -slope
    last = soc[-1][0]
    # Where it is now is read off the latest readings (a median, so one noisy
    # reading doesn't move the date), only how fast it's going off the line.
    recent = sorted(s for _, s in soc[-NOW_POINTS:])
    now = recent[len(recent) // 2]
    used = rate * (last - soc[0][0]) / DAY
    # The time left is (charge left / charge used) x the time that took. The curve
    # may be off by sigma at each end of the fitted stretch: at this end that moves
    # the charge left and, the same way, the rate; at the other end only the rate.
    here = 1 / max(now, 1.0) + 1 / max(used, 0.1)
    err = curve.sigma * math.hypot(here, 1 / max(used, 0.1))
    left = max(0.0, now) / max(rate, 1e-9) * DAY
    spread = math.exp(min(err, 5.0))
    return Estimate(now, rate, err, used, icept, soc[0][0], last, last + left, last + left / spread, last + left * spread)


# ------------------------------------------------------------------ analysis
WINDOWS = [('auto', 'Since it was last charged'), ('3', 'Last 3 days'), ('7', 'Last 7 days'),
           ('14', 'Last 14 days'), ('30', 'Last 30 days'), ('90', 'Last 90 days')]


@register
class BatteryLife(Analysis):
    type = 'battery'
    label = 'Battery life'
    icon = 'battery'
    description = 'Charge left and when it runs out, for a battery with a steady load, from its voltage.'
    units = ('mV', 'V')
    units_help = 'a voltage (V or mV)'
    fields = [
        Field('curve', 'Battery', 'select', default='auto'),
        Field('window', 'Fit to', 'select', default='auto',
              options=[{'value': v, 'label': label} for v, label in WINDOWS]),
        Field('empty', 'Empty at', 'number', min=0,
              help='The voltage where it stops working. Blank: the end of the battery’s curve.'),
    ]

    @staticmethod
    def _scale(units: str) -> float:
        return 0.001 if (units or '').strip().lower() == 'mv' else 1.0

    def __init__(self):
        self._read = {}         # one object answers one question: nothing is read twice for it

    def _history(self, ctx: Context, sid: str, scale: float) -> Points:
        if sid not in self._read:
            self._read[sid] = [(t, v * scale) for t, v in despike(ctx.means(HOUR, sid=sid)) if v is not None and v > 0]
        return self._read[sid]

    def _recorded(self, ctx: Context, sid: str, scale: float) -> Optional[Points]:
        key = f'battery-run:{sid}'
        cache = ctx.cache
        if key not in cache:
            cache[key] = full_discharge(self._history(ctx, sid, scale), ctx.now)
        return cache[key]

    def resolve_fields(self, ctx: Context) -> List[Field]:
        fields = super().resolve_fields(ctx)
        options = []
        for s in ctx.all_series():
            if not self.accepts(s.get('units')):
                continue
            run = self._recorded(ctx, s['id'], self._scale(s['units']))
            if run:
                options.append({'value': s['id'], 'label': s['name'], 'group': 'Recorded running flat',
                                'dates': [run[0][0], run[-1][0]]})
        found = self._automatic(ctx)
        # (short: the select is narrow, and the note under the answer says whose)
        auto = 'Automatic' if not found else 'Automatic (own curve)' if found[0] == ctx.sid else 'Automatic (recorded)'
        options.insert(0, {'value': 'auto', 'label': auto})
        options += [{'value': k, 'label': c.label, 'group': 'Typical'} for k, c in CURVES.items()]
        by_name = {f.name: f for f in fields}
        by_name['curve'].options = options
        by_name['empty'].unit = ctx.units
        return fields

    def _automatic(self, ctx: Context) -> Optional[Tuple[str, str, Points]]:
        """(id, name, run) of the recording "Automatic" goes by: this series' own, else
        the latest from the same sensor on another node, which are mostly built alike
        (`kind`: a series id without its node's name), if this one has been in its range."""
        series = {s['id']: s for s in ctx.all_series()}
        me = series.get(ctx.sid)
        if not me:
            return None
        runs = []
        for s in series.values():
            own = s['id'] == ctx.sid
            if own or (me.get('kind') and s.get('kind') == me['kind'] and s['units'] == me['units']):
                run = self._recorded(ctx, s['id'], self._scale(s['units']))
                if run:
                    runs.append((own, run[-1][0], s['id'], s['name'], run))
        for own, _, sid, name, run in sorted(runs, key=lambda r: r[:2], reverse=True):
            if own:
                return sid, name, run
            seen = [v for _, v in self._history(ctx, ctx.sid, self._scale(me['units']))]
            if seen and 0.85 * run[0][1] < max(seen) < 1.03 * run[0][1]:
                return sid, name, run
        return None

    def _curve(self, ctx: Context, choice: str, volts: Points) -> Tuple[Curve, Optional[Points], int]:
        """(curve per cell, the recording it came from or None, cells in series)."""
        top = max(v for _, v in volts)
        if choice not in CURVES:
            if choice == 'auto':
                found = self._automatic(ctx)
            else:
                meta = next(s for s in ctx.all_series() if s['id'] == choice)
                found = choice, meta['name'], self._recorded(ctx, choice, self._scale(meta['units']))
            if found:
                # A run is of the whole pack, so its voltages are used as they are.
                sid, name, run = found
                curve = curve_from_run(run, name, sigma=OWN_SIGMA if sid == ctx.sid else BORROWED_SIGMA)
                if sid != ctx.sid and not 0.7 < top / run[0][1] < 1.3:
                    raise AnalysisError(f'{name} is a different battery: it’s full at {run[0][1]:.2f} V, '
                                        f'this one has been at {top:.2f} V.', 'curve')
                return curve, run, 1
            choice = 'lead' if 10 <= top <= 15 else 'liion'
        curve = CURVES[choice]
        cells = next((n for n in curve.cells if top / n <= curve.charging), curve.cells[-1])
        return curve, None, cells

    def run(self, ctx: Context, params: dict) -> dict:
        scale = self._scale(ctx.units)
        volts = self._history(ctx, ctx.sid, scale)
        if len(volts) < 2:
            return {'state': 'waiting', 'tone': 'idle', 'headline': ['No readings yet'], 'summary': ['No readings yet']}
        curve, recorded, cells = self._curve(ctx, params['curve'], volts)

        runs = split_runs(volts)
        run = runs[-1] if runs else volts[-1:]
        full = [i for i, (_, v) in enumerate(run) if curve.charge(v / cells) >= FULL]
        run = run[full[-1]:] if full else run
        charged_at = run[0][0]
        if params['window'] != 'auto':
            cutoff = volts[-1][0] - float(params['window']) * DAY
            run = [p for p in run if p[0] >= cutoff]
        history = [[round(t), round(v / scale, 4)] for t, v in volts if t >= charged_at]
        chart = {'history': _thin(history, HISTORY_POINTS)}
        out = {'chart': chart, 'notes': self._notes(ctx, params, curve, recorded, cells)}
        # A recorded run is read off hourly means, a short one needs finer ones
        if run[-1][0] - run[0][0] < 2 * DAY:
            run = [(t, v * scale) for t, v in ctx.means(300, run[0][0], run[-1][0] + 1) if v]
        span = run[-1][0] - run[0][0] if run else 0
        if span < MIN_SPAN_S or len(run) < 6:
            return {**out, 'state': 'waiting', 'tone': 'idle',
                    'headline': ['Charged ', {'duration': max(0, ctx.now - charged_at)}, ' ago. An estimate needs ',
                                 {'duration': MIN_SPAN_S}, ' of discharge.'],
                    'summary': ['Just charged']}

        empty = params['empty'] * scale / cells if params['empty'] is not None else curve.empty
        cell = [(t, v / cells) for t, v in run]
        full_v = curve.voltage(100)
        if not empty < full_v:
            raise AnalysisError(f'Empty at must be below a full battery ({full_v * cells / scale:.4g} {ctx.units})', 'empty')
        if params['window'] == 'auto':
            soc = [(t, curve.charge(v)) for t, v in cell]
            cell = cell[steady_part(soc, curve.sigma):]
        e = estimate(cell, curve, empty)

        out['data'] = {'charge': e.charge, 'used': e.used, 'fitted_from': e.start, 'last_reading': e.last}
        out['placeholders'] = {'empty': f'{curve.empty * cells / scale:.4g}'}
        now_v = f'{volts[-1][1] / scale:.4g} {ctx.units}'
        if cell[-1][1] <= empty or e.charge <= 0:
            return {**out, 'tone': 'bad', 'headline': ['Empty'], 'summary': ['Empty'],
                    'stats': [{'label': 'Charge left', 'value': ['0%'], 'sub': [now_v], 'tone': 'bad'}]}
        charge = {'label': 'Charge left', 'value': [f'{e.charge:.0f}%'], 'sub': [now_v], 'tone': 'ok'}
        if e.used < max(1.0, curve.sigma / 4):
            out['stats'] = [charge, {'label': 'Used', 'value': [f'{e.used:.0f}%' if e.used >= 1 else 'Under 1%'],
                                     'sub': ['in ', {'duration': e.last - e.start}]}]
            return {**out, 'state': 'waiting', 'tone': 'ok',
                    'headline': [f'{e.charge:.0f}% left. Too little used so far to say when it runs out.'],
                    'summary': [f'{e.charge:.0f}%, holding']}

        left = e.empty_at - ctx.now
        tone = 'bad' if left < 3 * DAY or e.charge < 5 else 'warn' if left < 14 * DAY or e.charge < 15 else 'ok'
        charge['tone'] = tone
        out['data'].update(rate=e.rate, empty_at=e.empty_at, soonest=e.soonest, latest=e.latest)
        # A range of a year either way says nothing. What is known then is how long it lasts at least.
        vague = e.err > VAGUE
        at_least = max(0, e.soonest - ctx.now)
        out['data']['vague'] = vague
        out['stats'] = [
            charge,
            {'label': 'Lasts at least until', 'value': [{'date': e.soonest}],
             'sub': [{'duration': at_least}, ' from now']} if vague else
            {'label': 'Empty between', 'value': [{'dates': [e.soonest, e.latest]}],
             'sub': [{'durations': [at_least, max(0, e.latest - ctx.now)]}, ' from now']},
            {'label': 'Uses', 'value': [f'{e.rate:.2g}%' if e.rate < 10 else f'{e.rate:.0f}%', ' a day'],
             'sub': [f'{e.used:.0f}% in ', {'duration': e.last - e.start}]},
            {'label': 'Full charge lasts', 'value': [{'duration': 100 / e.rate * DAY}], 'sub': ['at this load']},
        ]
        if ctx.now - e.last > DAY:
            out['notes'].insert(0, ['The last reading was ', {'duration': ctx.now - e.last}, ' ago.'])
        if vague:
            out['notes'].insert(0, [f'Only {e.used:.0f}% used so far, too little to say when it ends at the latest. '
                                    'That comes as it drains, or sooner with a recorded curve of the same battery.'])
        if params['window'] == 'auto' and e.start - charged_at > DAY / 4:
            out['notes'].insert(0, ['Fitted from ', {'date': e.start}, ', when the load last changed.'])

        self._draw(chart, e, curve, empty, cells / scale)
        gone = left <= 0
        if vague and at_least > 0:
            return {**out, 'tone': tone,
                    'headline': ['At least ', {'duration': at_least}, ' left, more likely about ', {'duration': left}],
                    'summary': [f'{e.charge:.0f}%, at least ', {'duration': at_least}, ' left']}
        return {**out, 'tone': tone,
                'headline': (['Should be empty by now: it was due ', {'date': e.empty_at}] if gone else
                             ['About ', {'duration': left}, ' left, empty around ', {'date': e.empty_at}]),
                'summary': [f'{e.charge:.0f}%, ', *(['due empty ', {'date': e.empty_at}] if gone else
                                                    [{'duration': left}, ' left'])]}

    def _notes(self, ctx: Context, params: dict, curve: Curve, recorded: Optional[Points], cells: int) -> list:
        notes = []
        if recorded and curve.label == ctx.name:
            notes.append(['Uses this battery’s own discharge curve, recorded when it ran flat ',
                          {'dates': [recorded[0][0], recorded[-1][0]]}, '.'])
        elif recorded:
            notes.append([f'Uses the discharge curve recorded from {curve.label}, ', {'dates': [recorded[0][0], recorded[-1][0]]},
                          '. Right if it’s the same kind of battery; if not, pick its kind above.'
                          if params['curve'] == 'auto' else '.'])
        else:
            pack = f', {cells} in series' if cells > 1 else ''
            how = 'Assumes a' if params['curve'] == 'auto' else 'Uses a'
            better = params['curve'] != 'auto' and self._automatic(ctx)
            notes.append([f'{how} typical {curve.label} curve{pack}. ' + (
                f'Automatic is closer: it goes by {"this battery’s own curve" if better[0] == ctx.sid else "the curve"} recorded '
                f'{"when it" if better[0] == ctx.sid else f"when {better[1]}"} ran flat.' if better else
                'Real cells vary: once this battery has run flat with the dashboard recording, its own curve is used instead.')])
        if curve.note:
            notes.append([curve.note])
        return notes

    def _draw(self, chart: dict, e: Estimate, curve: Curve, empty: float, k: float):
        """The fitted line and the forecast as voltages (through the curve),
        the range around it, and where it's empty. `k`: volts per cell -> the series' units."""
        floor = curve.charge(empty)

        def volts(soc):
            return round(max(empty, curve.voltage(floor + max(0.0, min(100.0, soc)) * (100 - floor) / 100)) * k, 4)

        def path(t0, t1, s0, rate, n):
            return [[round(t0 + (t1 - t0) * i / n), volts(s0 - rate * (t1 - t0) * i / n / DAY)] for i in range(n + 1)]

        chart['fit'] = path(e.start, e.last, e.fit_from, e.rate, FORECAST_POINTS)
        chart['forecast'] = path(e.last, e.empty_at, e.charge, e.rate, FORECAST_POINTS)
        # The two edges are the soonest and the latest course, each straight in charge
        # (with no telling how late, only a little past the likely end)
        late = max(1.0, e.latest - e.last)
        span = min(late, 1.3 * (e.empty_at - e.last)) if e.err > VAGUE else late
        lows, highs = [], []
        for i in range(FORECAST_POINTS + 1):
            t = e.last + span * i / FORECAST_POINTS
            soon = max(1.0, e.soonest - e.last)
            lows.append(volts(e.charge * (1 - (t - e.last) / soon)))
            highs.append(volts(e.charge * (1 - (t - e.last) / late)))
        chart['band'] = [[round(e.last + span * i / FORECAST_POINTS), lo, hi]
                         for i, (lo, hi) in enumerate(zip(lows, highs))]
        chart['levels'] = [{'value': round(empty * k, 4), 'label': 'Empty'}]
        chart['marks'] = [{'t': e.empty_at, 'label': 'Empty'}]


def _thin(points: list, n: int) -> list:
    if len(points) <= n:
        return points
    step = len(points) / n
    return [points[int(i * step)] for i in range(n)] + [points[-1]]
