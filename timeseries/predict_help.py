"""
What the help page about temperature predictions (/help/predictions,
templates/help_predictions.html) shows besides its words.

* `constants()`: every number the page quotes about how it works, read from the
  code that uses it, so the page can't say one thing and the code do another.
* `examples()`: its charts. The readings are made up (a cold snap, a door left
  open, a heater turned up), the answers aren't: thermal.fit() decides what's
  left out, weather.steady_fit() how far back to learn, and
  WeatherForecast._answer() the range and the chance, as for a real sensor.
  Worked out once per process (about a second on a Pi).

The accuracy figures on the page are measurements (the check described in
weather.py), written into the template by hand: do the same when they're redone.
"""
import functools
import math
import random
from types import SimpleNamespace

from timeseries import thermal, weather
from timeseries.forecast import Place

DAY_H = 24
WARM = weather.WARMUP_DAYS * DAY_H


def constants() -> dict:
    return {
        'warmup_days': weather.WARMUP_DAYS, 'auto_days': weather.AUTO_DAYS, 'learn_days': weather.LEARN_DAYS,
        'min_days': weather.MIN_HOURS // DAY_H, 'asked_min_days': weather.ASKED_MIN_H // DAY_H,
        'recent_days': weather.RECENT_DAYS, 'changed_rmses': weather.CHANGED_RMSES, 'changed_min': weather.CHANGED_MIN,
        'longer_worse': weather.LONGER_WORSE, 'max_gain': weather.MAX_GAIN, 'nowcast_h': weather.NOWCAST_H,
        'away_h': weather.AWAY_H, 'gap_h': weather.GAP_H, 'just_back_h': weather.JUST_BACK_H,
        'outside_gap_h': weather.OUTSIDE_GAP_H, 'low_days': weather.LOW_DAYS,
        'fast': thermal.FAST_RANGE, 'slow_days': [round(t / DAY_H) for t in thermal.SLOW_CHOICES if t],
        'sigmas': thermal.OUTLIER_SIGMAS, 'outlier_min': thermal.OUTLIER_MIN, 'phi': thermal.PHI_RANGE,
        'forecast_h': Place.REFRESH_S / 3600, 'ensemble_h': Place.ENSEMBLE_REFRESH_S / 3600,
        'verify_days': Place.VERIFY_DAYS, 'join_h': Place.JOIN_HOURS, 'max_widen': Place.MAX_WIDEN,
    }


def _outside(rng: random.Random, hours: int, snap_at: int = None, mean: float = 34.0, drop: float = 24.0) -> list:
    """Made-up outdoor hours, °F: a day's swing, weather coming and going, and
    a cold snap from `snap_at` on (half a day down, two days there, two back up)."""
    out, front = [], 0.0
    for h in range(hours):
        front = 0.985 * front + rng.gauss(0, 0.75)
        day = -7.5 * math.cos(2 * math.pi * (h % DAY_H - 4) / DAY_H)
        v = mean + front + day
        if snap_at is not None:
            k = h - snap_at
            v -= drop * (0 if k < 0 else k / 12 if k < 12 else 1 if k < 60 else max(0.0, 1 - (k - 60) / 48))
        out.append(v)
    return out


def _space(rng: random.Random, x: list, const: float = 21.0) -> list:
    """Made-up readings of a space that follows x as thermal.Model says, with a
    little of everyday life on top (what no model knows)."""
    y, _ = thermal.Model(taus=[14.0, 336.0], weights=[0.3, 0.32], const=const).run(x)
    life, out = 0.0, []
    for v in y:
        life = 0.9 * life + rng.gauss(0, 0.13)
        out.append(v + life)
    return out


def _r(values, digits=2) -> list:
    return [None if v is None else round(v, digits) for v in values]


def filter_example() -> dict:
    """Three weeks with a cold snap (kept) and a door left open (left out)."""
    rng = random.Random(4)
    days = 21
    x = _outside(rng, WARM + days * DAY_H, snap_at=WARM + 7 * DAY_H)
    y = _space(rng, x)
    door = WARM + 15 * DAY_H + 13
    for k, off in enumerate((-2.6, -5.2, -5.6, -3.1, -1.7)):
        y[door + k] += off
    seen = [None] * WARM + y[WARM:]
    model = thermal.fit(x, seen, start=WARM)
    pred, _ = model.run(x)
    kept = [abs(y[i] - pred[i]) for i in range(WARM, len(y)) if i not in set(model.dropped_at)]
    # the same limit fit() used: on what every hour missed by the first time round
    first = thermal._fit_once(x, seen, list(range(WARM, len(y))), thermal.SLOW_CHOICES)
    p0, _ = first.run(x)
    off = sorted(abs(y[i] - p0[i]) for i in range(WARM, len(y)))
    sigma = 1.4826 * off[len(off) // 2]
    limit = max(thermal.OUTLIER_SIGMAS * sigma, thermal.OUTLIER_MIN)
    snap = (7 * DAY_H, 7 * DAY_H + 84)
    inside = y[WARM + snap[0]:WARM + snap[1]]
    return {
        'outside': _r(x[WARM:], 1), 'read': _r(y[WARM:]), 'model': _r(pred[WARM:]),
        'diff': _r([a - b for a, b in zip(y[WARM:], p0[WARM:])]), 'limit': round(limit, 2), 'sigma': round(sigma, 2),
        'left_out': [i - WARM for i in model.dropped_at],
        'snap': snap, 'door': (door - WARM, door - WARM + 5),
        'snap_swing': round(max(inside) - min(inside), 1),
        'snap_miss': round(max(abs(y[i] - p0[i]) for i in range(WARM + snap[0], WARM + snap[1])), 1),
        'door_miss': round(max(abs(y[i] - p0[i]) for i in range(door, door + 5)), 1),
        'rmse': round(model.rmse, 2), 'worst_kept': round(max(kept), 2),
        'taus': _r(model.taus, 0), 'weights': _r(model.weights), 'const': round(model.const, 1),
    }


def change_example() -> dict:
    """A month with a heater turned up on the way: where learning starts over."""
    rng = random.Random(11)
    days = weather.AUTO_DAYS
    x = _outside(rng, WARM + days * DAY_H)
    y = _space(rng, x)
    turned = WARM + 11 * DAY_H + 8
    for i in range(turned, len(y)):
        y[i] += 6.5 * (1 - math.exp(-(i - turned) / 14.0))
    seen = [None] * WARM + y[WARM:]
    model, cut = weather.steady_fit(x, seen, WARM, 'F')
    pred, _ = model.run(x)
    return {'read': _r(y[WARM:]), 'model': _r(pred[WARM:]), 'turned': turned - WARM, 'cut': cut - WARM,
            'limit': round(max(weather.CHANGED_RMSES * model.rmse, weather.CHANGED_MIN['F']), 1),
            'rmse': round(model.rmse, 2), 'left_out': [i - WARM for i in model.dropped_at if i >= cut]}


def sure_example() -> dict:
    """Two weeks ahead: 51 outside forecasts through one fitted model, an alert,
    and what the prediction says of it."""
    rng = random.Random(8)
    back, ahead = 21 * DAY_H, 15 * DAY_H
    x = _outside(rng, WARM + back + ahead, snap_at=WARM + back + 5 * DAY_H, drop=15.0)
    past, future = x[:WARM + back], x[WARM + back:]
    y = _space(rng, past, const=17.5)
    model = thermal.fit(past, [None] * WARM + y[WARM:], start=WARM)
    pred, states = model.run(past)
    miss = sum(y[-k] - pred[-k] for k in (1, 2, 3)) / 3

    def carried(inp):
        out, _ = model.run(inp, states)
        return [v + miss * model.phi ** (k + 1) for k, v in enumerate(out)]

    runs = []
    for _ in range(51):
        off, run, lean = 0.0, [], rng.gauss(0, 1)
        for k, v in enumerate(future):
            grown = min(1.0, k / (9 * DAY_H))
            off = 0.97 * off + rng.gauss(0, 0.35 + 1.15 * grown)
            run.append(v + off + 3.2 * lean * grown)
        runs.append(run)
    mean = [sum(r[k] for r in runs) / len(runs) for k in range(ahead)]
    runs = [[v - m + f for v, m, f in zip(r, mean, future)] for r in runs]
    centre, members = carried(future), [carried(r) for r in runs]
    now_h = 0
    alert = {'op': 'below', 'value': 32.0, 'name': ''}
    answer = weather.WeatherForecast()._answer(
        SimpleNamespace(units='°F', now=3600.0, alerts=[alert]), {'issued': 0, 'models': []},
        {'id': '', 'name': '', 'one_of': 1}, now_h, now_h - len(y) + 1, y, pred, list(range(1, ahead + 1)),
        centre, members, model.miss_sigma, y[-1], [], {})
    shown = 3 * DAY_H
    lows = sorted(min(m) for m in members)
    return {
        'read': _r(y[-shown:]), 'centre': _r(centre), 'runs': [_r(m[::3], 1) for m in members], 'runs_every': 3,
        'band': [[round(t / 3600 - 0.5), lo, hi] for t, lo, hi in answer['chart']['band'][1:]],
        'alert': alert['value'], 'chance': round(100 * answer['data']['alerts'][0]['chance']),
        'low': round(min(centre), 1), 'runs_below': sum(1 for v in lows if v < alert['value']),
        'run_lows': (round(lows[0], 1), round(lows[-1], 1)), 'miss': round(model.rmse, 2),
    }


def try_example() -> list:
    """Ten days outside for the page's sliders, with the days before to settle on."""
    return _r(_outside(random.Random(21), 40 * DAY_H, snap_at=34 * DAY_H, mean=36.0), 1)


@functools.lru_cache(maxsize=1)
def examples() -> dict:
    return {'filter': filter_example(), 'change': change_example(), 'sure': sure_example(), 'try': try_example()}
