"""
How a temperature follows another: Newton's law of cooling, fitted to the
readings. Used by the "Predict from weather" analysis (weather.py) to carry a
weather forecast through to a space indoors.

A space that only exchanges heat with the outside (through walls, a roof,
the ground under it) settles towards the outside temperature at a rate
proportional to the difference: after a step outside it moves 1 − e^(−t/τ)
of the way in time t. A building has more than one such store of heat (its
air and walls answer in hours, its slab and the ground under it in weeks), so
its temperature is a weighted sum of these responses, plus a constant for
heat it gets anyway (a heater, the ground):

    y(t) = w₁·N(x, τ₁)(t) + w₂·N(x, τ₂)(t) + c

N(x, τ) is the response computed exactly for an input that's constant within
each hour (`response()`). This is what building engineers call a grey-box RC
model (a network of thermal resistances and capacities, identified from
measurements); one τ is plain Newton's law.

`fit()` finds τ₁ (1 h – 4 days) by golden-section search and the weights by
least squares, and tries a slow part τ₂ of a week, two or a month, keeping it
only where the data asks for it (BIC). `max_gain` refuses a fit that follows
more of a change than that (a passive space follows at most all of it; a
week of readings fitted a month-long part 2.6 times the outside's swing).
It fits once, drops readings more than
4 robust standard deviations off (someone opened the door, a sensor carried
indoors and back), and fits again. Weights are never negative.

Plain Python: a few hundred filter passes over ~2,000 hours take a fraction
of a second on a Pi.
"""
import math
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

HOUR = 3600.0
FAST_RANGE = (1.0, 96.0)                  # hours
SLOW_CHOICES = (None, 168.0, 336.0, 720.0)
GOLDEN = (math.sqrt(5) - 1) / 2
OUTLIER_SIGMAS = 4.0
OUTLIER_MIN = 0.2                         # degrees: never dropped for being less off than this
PHI_RANGE = (0.8, 0.995)                  # how fast a model's miss fades, per hour


def response(x: Sequence[float], tau: float, s0: Optional[float] = None) -> List[float]:
    """N(x, τ): the first-order response to an hourly input, starting from s0
    (default: settled at the first input)."""
    a = math.exp(-1.0 / tau)
    b = 1.0 - a
    s = x[0] if s0 is None else s0
    out = [0.0] * len(x)
    for i, v in enumerate(x):
        s = a * s + b * v
        out[i] = s
    return out


def _solve(cols: List[List[float]], y: Sequence[Optional[float]], rows: List[int]) -> Optional[Tuple[List[float], float]]:
    """Least squares of y on cols (+ a constant) over `rows`: (weights + [const], sse)."""
    k = len(cols) + 1
    ata = [[0.0] * k for _ in range(k)]
    aty = [0.0] * k
    for i in rows:
        r = [c[i] for c in cols]
        r.append(1.0)
        yi = y[i]
        for p in range(k):
            rp = r[p]
            aty[p] += rp * yi
            row = ata[p]
            for q in range(p, k):
                row[q] += rp * r[q]
    for p in range(k):
        for q in range(p):
            ata[p][q] = ata[q][p]
    # Gaussian elimination with partial pivoting
    m = [ata[p][:] + [aty[p]] for p in range(k)]
    for c in range(k):
        piv = max(range(c, k), key=lambda r_: abs(m[r_][c]))
        if abs(m[piv][c]) < 1e-12:
            return None
        m[c], m[piv] = m[piv], m[c]
        for r_ in range(c + 1, k):
            f = m[r_][c] / m[c][c]
            if f:
                for q in range(c, k + 1):
                    m[r_][q] -= f * m[c][q]
    w = [0.0] * k
    for c in range(k - 1, -1, -1):
        w[c] = (m[c][k] - sum(m[c][q] * w[q] for q in range(c + 1, k))) / m[c][c]
    sse = 0.0
    for i in rows:
        e = y[i] - (sum(w[j] * cols[j][i] for j in range(k - 1)) + w[-1])
        sse += e * e
    return w, sse


@dataclass
class Model:
    taus: List[float]                       # hours, one per part
    weights: List[float]
    const: float
    rmse: float = 0.0                       # of the fit, in the series' units
    phi: float = 0.97                       # a miss carries on as phi**hours
    n: int = 0                              # hours fitted
    dropped_at: List[int] = field(default_factory=list)  # the hours (indices) left out as disturbances
    states: List[float] = field(default_factory=list)   # each part's state after the last input hour

    @property
    def dropped(self) -> int:
        return len(self.dropped_at)

    @property
    def gain(self) -> float:
        """How much of a lasting change in the input it ends up following."""
        return sum(self.weights)

    def run(self, x: Sequence[float], states: Optional[Sequence[float]] = None) -> Tuple[List[float], List[float]]:
        """(output per hour, the parts' states after the last hour)."""
        y = [self.const] * len(x)
        ends = []
        for j, (tau, w) in enumerate(zip(self.taus, self.weights)):
            part = response(x, tau, None if states is None else states[j])
            ends.append(part[-1] if part else (states[j] if states else 0.0))
            for i, v in enumerate(part):
                y[i] += w * v
        return y, ends

    def miss_sigma(self, hours: float) -> float:
        """How far off the model is likely to be `hours` after a reading it was
        corrected to: its misses fade like an AR(1) process."""
        return self.rmse * math.sqrt(max(0.0, 1 - self.phi ** (2 * max(0.0, hours))))


def _fit_once(x: Sequence[float], y: Sequence[Optional[float]], rows: List[int], slow_choices,
              max_gain: Optional[float] = None) -> Optional[Model]:
    n = len(rows)
    if n < 24:
        return None
    best = None
    for slow in slow_choices:
        slow_col = response(x, slow) if slow else None

        def sse_at(log_tau, keep=False):
            fast = response(x, math.exp(log_tau))
            cols = [fast] + ([slow_col] if slow_col else [])
            got = _solve(cols, y, rows)
            if not got or any(w < 0 for w in got[0][:-1]) or (max_gain is not None and sum(got[0][:-1]) > max_gain):
                return (math.inf, None) if keep else math.inf
            return (got[1], got[0]) if keep else got[1]

        lo, hi = math.log(FAST_RANGE[0]), math.log(FAST_RANGE[1])
        a, b = hi - GOLDEN * (hi - lo), lo + GOLDEN * (hi - lo)
        fa, fb = sse_at(a), sse_at(b)
        for _ in range(22):
            if fa <= fb:
                hi, b, fb = b, a, fa
                a = hi - GOLDEN * (hi - lo)
                fa = sse_at(a)
            else:
                lo, a, fa = a, b, fb
                b = lo + GOLDEN * (hi - lo)
                fb = sse_at(b)
        log_tau = a if fa <= fb else b
        sse, w = sse_at(log_tau, keep=True)
        if w is None:
            continue
        k = len(w)
        bic = n * math.log(max(sse, 1e-12) / n) + k * math.log(n)
        if best is None or bic < best[0]:
            taus = [math.exp(log_tau)] + ([slow] if slow else [])
            best = (bic, Model(taus=taus, weights=w[:-1], const=w[-1], rmse=math.sqrt(sse / n), n=n))
    return best[1] if best else None


def fit(x: Sequence[float], y: Sequence[Optional[float]], start: int = 0,
        slow_choices=SLOW_CHOICES, max_gain: Optional[float] = None) -> Optional[Model]:
    """Fit y (hourly, None where there was no reading) to the input x (hourly,
    complete), scoring hours from `start` on (the hours before warm the slow
    parts up). None if there's too little to go on."""
    rows = [i for i in range(start, len(y)) if y[i] is not None]
    model = _fit_once(x, y, rows, slow_choices, max_gain)
    if not model:
        return None
    pred, _ = model.run(x)
    res = sorted(abs(y[i] - pred[i]) for i in rows)
    sigma = 1.4826 * res[len(res) // 2] if res else 0
    limit = max(OUTLIER_SIGMAS * sigma, OUTLIER_MIN)
    kept = [i for i in rows if abs(y[i] - pred[i]) <= limit]
    if len(kept) < len(rows):
        again = _fit_once(x, y, kept, slow_choices, max_gain)
        if again:
            model = again
            left = set(kept)
            model.dropped_at = [i for i in rows if i not in left]
            pred, _ = model.run(x)
    model.states = model.run(x)[1]
    # how a miss carries over from one hour to the next (consecutive kept hours)
    keep = set(kept)
    num = den = 0.0
    for i in kept:
        if i - 1 in keep:
            r0, r1 = y[i - 1] - pred[i - 1], y[i] - pred[i]
            num += r0 * r1
            den += r0 * r0
    phi = num / den if den > 0 else PHI_RANGE[1]
    model.phi = min(PHI_RANGE[1], max(PHI_RANGE[0], phi))
    return model


def hourly(points: Sequence[Tuple[float, float]], start_hour: int, n: int) -> List[Optional[float]]:
    """Hour-bucket means [(mean time, mean value)] (query_means at 3600) onto
    a grid of n hours from `start_hour` (epoch hours); None where none."""
    out: List[Optional[float]] = [None] * n
    for t, v in points:
        i = int(t // HOUR) - start_hour
        if 0 <= i < n and v is not None:
            out[i] = v
    return out


def filled(values: Sequence[Optional[float]], max_gap: int = 10 ** 9) -> Optional[List[float]]:
    """The gaps joined by straight lines (the ends held); None if empty."""
    known = [i for i, v in enumerate(values) if v is not None]
    if not known:
        return None
    out = list(values)
    for i in range(known[0]):
        out[i] = values[known[0]]
    for i in range(known[-1] + 1, len(values)):
        out[i] = values[known[-1]]
    for a, b in zip(known, known[1:]):
        if b - a > 1:
            va, vb = values[a], values[b]
            for i in range(a + 1, b):
                out[i] = va + (vb - va) * (i - a) / (b - a)
    return out  # type: ignore[return-value]
