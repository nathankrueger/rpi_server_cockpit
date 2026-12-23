"""
"Predict from weather": where a temperature is headed over the next two
weeks, from the weather forecast (forecast.py) and how this temperature has
followed the outside (thermal.py). Made for a space that must not freeze
(a camper's plumbing closet in an unheated shop), it works for any
temperature series once there's a place with a forecast (Charts → Data →
Sources).

* **At a place** (the `place` setting, "Weather at"): where the sensor is, one
  of forecast.py's places. The space is fitted to the outside there and the
  forecast is that place's. A new one starts at the place last picked for a
  sensor of the same site (`_site()`: a radio gateway's sensors, one weather
  station's readings), else where that site's outdoor temperature is a
  place's outside, else the first place; it's saved with the analysis
  (`Field.keep`), and a place that was removed is refused, never swapped for
  another. With more than one place, the line on the chart names it.
* **A place without a station** (no outdoor series): fitted to the weather
  model's own past there instead (`outlook['past']`), a little rougher
  (numbers in forecast.py).

* **Learned, not configured**: the space's response to the outside (its
  time constants and how much of a change it follows) is fitted to the last
  `window` days of its own readings, every hour, always from the outside.
  Blank is automatic (`steady_fit` over AUTO_DAYS, below); a number is
  exactly that many days, for "I changed the heating 9 days ago", with a
  note if they span a change (it isn't cut short for you: 60 and 90 days
  used to give the same answer without a word). The dialog's chart shows all
  it learned from with the model over it, so changing it is seen.
  Exact days on the same check: 3-5 days 1.0-1.3 / 1.9-2.2 / 1.1-1.9 /
  1.1-1.4, 7 days 0.85 / 0.92 / 0.86 / 1.19, 10 days 0.56 / 0.71 / 0.76 /
  1.05; 30 days, across the closet's November changes, 3.6-4.5.
  Checked on the closet (2026-11-26 to 12-21, a forecast every 12 hours,
  refitted on only what was known then, from NBM's real past forecasts; RMS
  °F at 1 / 3 / 5 / 7 days): 0.62 / 0.72 / 0.72 / 1.20, where "it stays as
  it is" was 1.27 / 1.92 / 1.86 / 1.95.
* **The way things are now** (`steady_fit`): a space's setup changes (a
  sensor moved, a heater turned off for the spring), so the fit is the
  recent RECENT_DAYS, reaching back only as far as earlier days agree with
  them; a fit that follows more of a change than the outside's (MAX_GAIN),
  or a longer one much worse than the recent days alone, means two setups
  were mixed, and the recent days win.
* **Started from now**: the model is corrected to the latest readings, and
  the miss fades as the model's own misses have (thermal.Model.phi); the
  outside forecast's first hours are eased to the station's latest reading.
* **The range** is the ensemble's 51 runs carried through the same model (as
  widened by forecast.py to the station's measured misses), with the model's
  own miss on top; the chance of reaching an alert counts both.
* **No thresholds of its own**: the lines it warns about are the series'
  alerts (Charts → Alerts, `ctx.alerts`). With one, it says when the forecast
  reaches it, or how likely that is in the next two weeks, and marks the
  crossing (drawn on the chart too); with none, it's just the forecast.
* **Away and back** (a camper taken on the road): with no reading for more
  than AWAY_H there is no forecast ("No readings since …"): there's nothing
  to start from, and it may not be where the forecast is for. Back after a
  silence longer than GAP_H (`returns_in()`), what it reads while settling
  is left out by the fit's outlier rule, and for JUST_BACK_H the forecast
  eases from where it is at the space's own pace (its fast time constant),
  not as an everyday miss fades (phi, days). "The last two weeks" counts
  hours it read (`_back`): on the closet (two returns) 0.56 / 0.65 / 0.74 /
  1.10 °F at 1 / 3 / 5 / 7 days (was 0.62 / 0.72 / 0.72 / 1.20).
* A place's outdoor series itself gets its forecast as it is.

Limits, and the pitfall:
* **The wrong place doesn't show.** The dashboard doesn't know where a sensor
  is, and a fit to another place's weather looks fine: on the closet
  (2026-11-26 to 12-22, RMS °F at 1 / 3 / 5 / 7 days), with another town's weather
  0.76 / 0.97 / 1.16 / 1.36 and the same "Model fit" as the right place
  without its station; with a city's two states away 1.38 / 2.04 / 2.42 / 2.76. So it's
  picked by a person, and the answer names it.
* **A sensor that moves** (a camper reporting from a campground through a
  gateway of its own) has a history from two places in one series. Pick the
  new place, and set the days to learn from to those since it got there;
  Automatic only notices a move that changes how it reads.
* **Layers in between are learned, not modelled.** A closet in a camper in a
  shop is fitted to the outside directly: its fast and slow time constants
  take up the layers around it. Going **through** a recorded space around
  it (the shop fitted to the outside, the closet to the shop) was built and
  checked on the closet the same way: 0.57 / 0.65 / 0.73 / 1.05 °F against
  0.56 / 0.65 / 0.74 / 1.10 from the outside, no better, so it was taken
  out (2026-12-22) rather than kept as a setting nobody could choose well.
"""
import math
from typing import Dict, List, Optional, Sequence, Tuple

from timeseries import thermal
from timeseries.analysis import DAY, HOUR, Analysis, AnalysisError, Context, Field, register
from timeseries.forecast import get_places, temp_unit

AUTO_DAYS = 30              # how far back Automatic looks (steady_fit may stop sooner)
LEARN_DAYS = (3, 90)        # what can be asked for instead
ASKED_MIN_H = 48            # readings it takes to fit to a stretch that was asked for
WARMUP_DAYS = 60            # outside readings before the fitted ones, to settle the slow parts
HISTORY_DAYS = 7            # readings shown in the dialog for the outside itself (else what it learned from)
SHOWN_POINTS = 360          # at most, however many days
LOW_DAYS = 7                # "lowest" looks this far ahead
MIN_HOURS = 7 * 24          # readings it takes to fit
NOWCAST_H = 6.0             # the outside forecast's miss at the start fades over this
OUTSIDE_GAP_H = 6           # a target hour in a longer outside gap isn't fitted to
RECENT_DAYS = 14            # what's taken to be the way things are now (steady_fit)
CHANGED_RMSES = 6           # an earlier day this many misses off (daily mean) was another setup
CHANGED_MIN = {'F': 3.0, 'C': 1.7}
MAX_GAIN = 1.2              # a space that swings more than the outside: two setups mixed
LONGER_WORSE = 1.6          # a longer fit this much worse than the recent days': setups mixed
AWAY_H = 6                  # no reading for longer than this: no forecast (it may not be here)
GAP_H = 6                   # a silence longer than this, then readings again: a return
JUST_BACK_H = 24            # this soon after a return, the miss fades at the space's own pace
Z90 = 1.2816                # the 10th–90th percentile range of a normal miss
MODEL_NAMES = {'ncep_nbm_conus': 'NOAA’s National Blend of Models', 'ensemble': 'ECMWF’s ensemble',
               'ecmwf_ifs025': 'ECMWF', 'gfs_seamless': 'GFS'}


def _phi(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def _hour_means(times: Sequence[float], values: Sequence[Optional[float]]) -> Dict[int, float]:
    """Instantaneous hourly values → the mean of each hour (its two ends)."""
    out = {}
    for t0, t1, a, b in zip(times, times[1:], values, values[1:]):
        if a is not None and b is not None and t1 - t0 <= HOUR:
            out[int(t0 // HOUR)] = (a + b) / 2
    return out


def _robust_miss(m: thermal.Model, x: List[float], y: List[Optional[float]], start: int) -> float:
    """How far off a model is from `start` on (a robust RMS: a door left open
    for an hour doesn't count)."""
    pred, _ = m.run(x)
    res = sorted(abs(y[i] - pred[i]) for i in range(start, len(y)) if y[i] is not None)
    return 1.4826 * res[len(res) // 2] if res else 0.0


def steady_fit(x: List[float], y: List[Optional[float]], start: int, unit: str):
    """(model, index it was fitted from): fitted to the way things are now.

    The recent RECENT_DAYS, unless the last week alone says it changed within
    them (a fit that follows more than all of the outside's swing, or one
    that misses the last week by much more than the week's own fit: a heater
    turned off ten days ago); then reaching back day by day as long as the
    earlier readings agree (2026-11-13 the closet's sensor went from a 66 °F
    room into the closet, and a 60-day fit across it had the closet swinging
    2.8× as much as the outside)."""
    n = len(y)
    recent = max(start, _back(y, RECENT_DAYS * 24))
    week = max(start, _back(y, MIN_HOURS))
    base = thermal.fit(x, y, start=recent)
    if week > recent:
        alt = thermal.fit(x, y, start=week, max_gain=MAX_GAIN)
        if alt is not None and (base is None or base.gain > MAX_GAIN or _robust_miss(base, x, y, week) >
                                max(LONGER_WORSE * alt.rmse, alt.rmse + CHANGED_MIN.get(unit, 3.0) / 3)):
            base, recent = alt, week
    if base is None or base.gain > MAX_GAIN:
        return None, start
    pred, _ = base.run(x)
    limit = max(CHANGED_RMSES * base.rmse, CHANGED_MIN.get(unit, 3.0))
    cut = start
    i = recent
    while i - 24 >= start:
        day = [y[j] - pred[j] for j in range(i - 24, i) if y[j] is not None]
        if len(day) >= 6 and abs(sum(day) / len(day)) > limit:
            cut = i
            break
        i -= 24
    if cut == recent:
        return base, cut
    model = thermal.fit(x, y, start=cut, max_gain=MAX_GAIN)
    if model is None or model.gain >= MAX_GAIN * 0.999 or model.rmse > LONGER_WORSE * base.rmse:
        # held at the cap, or much worse than the recent days alone: setups mixed
        # that no single day gave away (2026-11-27: 6.8 °F off three days on)
        return base, recent
    return model, cut


def _back(y: Sequence[Optional[float]], hours: int) -> int:
    """The index from which the last `hours` readings of y begin (0 if there
    are fewer): "the last two weeks" counts the hours it read, so a camper
    away for ten of the last fourteen days still has two weeks to go on."""
    have = 0
    for i in range(len(y) - 1, -1, -1):
        if y[i] is not None:
            have += 1
            if have >= hours:
                return i
    return 0


def returns_in(y: Sequence[Optional[float]]) -> List[Tuple[int, int]]:
    """Each time readings start again after a silence longer than GAP_H (a
    camper back from the road, a node back from an outage), as (index of the
    first reading back, hours silent).

    What it reads while it settles (12.8 °F warmer than the model on
    2026-12-13, 14 hours to settle) is where it was, not how it follows its
    surroundings; the fit's outlier rule leaves those hours out (it dropped
    exactly those 15). Leaving out the first day back as well was tried and
    dropped: on the closet's two returns it made the forecasts worse (RMS
    0.54 → 1.14 °F a day ahead with `_back`, since the shorter stretch since
    the return reached back across the silence into another setup)."""
    out = []
    last = None
    for i, v in enumerate(y):
        if v is None:
            continue
        if last is not None and i - last > GAP_H:
            out.append((i, i - last))
        last = i
    return out


def two_lines(seen: Sequence[Optional[float]], first: int, left: Sequence[int], thin: int) -> Tuple[List[int], List[int]]:
    """Every reading from `first` on as two lines to draw: those learned from,
    and those left out (`left`), as indices into `seen`, with -i for a break
    at i. The first is thinned to every `thin`th, always keeping where a run
    starts and ends; the second is whole, and joined to the readings beside
    it. Neither crosses a silence longer than GAP_H."""
    left = set(left)
    runs: List[Tuple[bool, List[int], bool]] = []           # (left out, its readings, right after the run before)
    last = None
    for i in range(first, len(seen)):
        if seen[i] is None:
            continue
        joined = last is not None and i - last <= GAP_H
        if runs and joined and runs[-1][0] == (i in left):
            runs[-1][1].append(i)
        else:
            runs.append((i in left, [i], joined))
        last = i
    solid: List[int] = []
    dotted: List[int] = []
    for k, (out, run, joined) in enumerate(runs):
        if out:
            line = dotted
            points = list(run)
            if joined:
                points.insert(0, runs[k - 1][1][-1])
            if k + 1 < len(runs) and runs[k + 1][2]:
                points.append(runs[k + 1][1][0])
        else:
            line = solid
            points = [i for n, i in enumerate(run) if n % thin == 0 or i == run[-1]]
        if line:
            line.append(-(line[-1] + 1))
        line += points
    return solid, dotted


def _fmt(v: float, units: str) -> str:
    return f'{v:.1f} {units}'.rstrip()


def _level(v: float, units: str) -> str:
    """A threshold as it was typed: 32 °F, 4.5 °C."""
    return f'{round(v, 1) + 0.0:g} {units}'.rstrip()


def _located() -> List[dict]:
    """The places a forecast can be for."""
    return [c for c in get_places().configs() if c['latitude'] is not None]


def _site(meta: Optional[dict]):
    """What a series shares with others in the same spot: its radio gateway
    (whose sensors are within a few km), or for a weather-station source, whose
    stations can be anywhere, the station. None if it says neither."""
    from timeseries.sources import TYPES
    gateway = (meta or {}).get('gateway')
    if not gateway:
        return None
    return gateway, meta.get('node_id') if gateway in {cls.GATEWAY for cls in TYPES.values()} else None


def _likely_place(ctx: Context, places: List[dict]) -> str:
    """Where a series probably is: where another of its site was said to be,
    else where its site's outdoor temperature is the outside, else the first."""
    series = {m['id']: m for m in ctx.all_series()}
    here = _site(series.get(ctx.sid))
    if here:
        ids = {c['id'] for c in places}
        for o in reversed(ctx.others):
            if o['params'].get('place') in ids and _site(series.get(o['series_id'])) == here:
                return o['params']['place']
        for c in places:
            if c['series'] and _site(series.get(c['series'])) == here:
                return c['id']
    return places[0]['id']


@register
class WeatherForecast(Analysis):
    type = 'weather'
    label = 'Predict from weather'
    icon = 'cloud-sun'
    description = 'Where a temperature is headed, from the weather forecast and how it has followed the outside.'
    units = ('°F', '°C', 'F', 'C')
    units_help = 'a temperature (°F or °C)'
    help_url = '/help/predictions'
    suggests = ('place',)
    fields = [
        Field('window', 'Learn from the last', 'number', placeholder='Automatic', unit='days',
              min=LEARN_DAYS[0], max=LEARN_DAYS[1],
              help='Changed the heating, or moved the sensor? Enter the days since. Blank is automatic: as far back '
                   f'as it has behaved the same, up to {AUTO_DAYS} days.'),
    ]

    @classmethod
    def version(cls):
        return get_places().version()

    # ------------------------------------------------------------ settings
    def resolve_fields(self, ctx: Context) -> List[Field]:
        places = _located()
        if any(c['series'] == ctx.sid for c in places):
            return []                                       # a place's outside: its forecast as it is
        fields = super().resolve_fields(ctx)
        if not places:
            return fields
        return [Field('place', 'Weather at', default=_likely_place(ctx, places), keep=True,
                      options=[{'value': c['id'], 'label': c['name']} for c in places],
                      gone='The place this was for has been removed. Pick where the sensor is.',
                      help='Where this sensor is: that place’s forecast and outside temperature are used. '
                           'It can’t tell if it’s the wrong place. Add places in Charts → Data → Sources.'),
                *fields]

    # ------------------------------------------------------------ the answer
    def run(self, ctx: Context, params: dict) -> dict:
        places = get_places()
        err = places.config_error()
        if err:
            raise AnalysisError(f'The weather forecast’s settings can’t be read: {err}')
        located = _located()
        if not located:
            raise AnalysisError('Add a place for the weather forecast first: Charts → Data → Sources.')
        where = next((c for c in located if c['series'] == ctx.sid), None) or \
            next(c for c in located if c['id'] == params['place'])
        where = dict(where, one_of=len(located))
        outside = None
        if where['series']:
            outside = next((m for m in ctx.all_series() if m['id'] == where['series']), None)
            if not outside:
                raise AnalysisError(f'The outdoor temperature at {where["name"]} is gone. Pick another for it, or none, '
                                    'in Charts → Data → Sources.')
        # without one, the outside is worked out in this series' own units
        outside = outside or {'id': None, 'name': where['name'], 'units': ctx.units}
        outlook = places.get(where['id']).outlook(outside['units'], now=ctx.now)
        if not outlook:
            msg = ['Waiting for the first weather forecast'] if where['enabled'] else \
                [f'The forecast for {where["name"]} is paused']
            return {'state': 'waiting', 'tone': 'idle', 'headline': msg, 'summary': msg}
        if ctx.sid == outside['id']:
            return self._outside(ctx, outlook, where)
        return self._space(ctx, params, outlook, outside, where)

    # The forecast's future, by hour, eased at the start to the latest reading
    def _ahead(self, outlook: dict, now_h: int, seen: Optional[tuple]):
        """seen: (epoch hour, value) of the outside's latest reading, or None."""
        centre = _hour_means(outlook['times'], outlook['center'])
        hours = [h for h in sorted(centre) if h > now_h]
        if not hours:
            return [], [], []
        shift, h0 = 0.0, now_h
        if seen is not None and seen[0] in centre and seen[0] >= now_h - 3:
            h0 = seen[0]
            shift = seen[1] - centre[h0]          # the forecast's miss for that same hour
        ease = [shift * math.exp(-(h - h0) / NOWCAST_H) for h in hours]
        xc = [centre[h] + e for h, e in zip(hours, ease)]
        members = []
        for m in outlook['members']:
            mm = _hour_means(outlook['times'], m)
            members.append([mm.get(h, centre[h]) + e for h, e in zip(hours, ease)])
        return hours, xc, members

    def _outside(self, ctx: Context, outlook: dict, where: dict) -> dict:
        now_h = int(ctx.now // HOUR)
        start_h = now_h - HISTORY_DAYS * 24
        seen = thermal.hourly(ctx.means(HOUR, start_h * HOUR, ctx.now), start_h, now_h - start_h + 1)
        latest = next(((start_h + i, v) for i, v in reversed(list(enumerate(seen))) if v is not None), None)
        last = latest[1] if latest else None
        hours, xc, members = self._ahead(outlook, now_h, latest)
        if not hours:
            msg = ['The forecast has nothing ahead yet']
            return {'state': 'waiting', 'tone': 'idle', 'headline': msg, 'summary': msg}
        sigma = lambda k: 0.0                                       # noqa: E731 (the members carry it)
        return self._answer(ctx, outlook, where, now_h, start_h, seen, None, hours, xc, members, sigma,
                            last, notes=[self._source_note(outlook, ctx.units, where, ctx.name)], data={})

    def _space(self, ctx: Context, params: dict, outlook: dict, outside: dict, where: dict) -> dict:
        asked = params.get('window')                # exactly these days, else as far back as steady_fit finds
        days = int(math.ceil(asked or AUTO_DAYS))
        now_h = int(ctx.now // HOUR)
        fit_h = now_h - days * 24
        start_h = fit_h - WARMUP_DAYS * 24
        n = now_h - start_h + 1
        if outside['id']:
            out_raw = thermal.hourly(ctx.means(HOUR, start_h * HOUR, ctx.now, outside['id']), start_h, n)
        else:
            past = _hour_means(*zip(*outlook['past'])) if outlook['past'] else {}
            out_raw = [past.get(start_h + i) for i in range(n)]
        x_out = thermal.filled(out_raw)
        if x_out is None:
            msg = [f'No {"readings of" if outside["id"] else "past temperatures for"} {outside["name"]} yet']
            return {'state': 'waiting', 'tone': 'idle', 'headline': msg, 'summary': msg}
        gap = [False] * n                       # inside a long outside gap: not fitted to
        run_start = None
        for i, v in enumerate(out_raw + [0.0]):
            if v is None and run_start is None:
                run_start = i
            elif v is not None and run_start is not None:
                if i - run_start > OUTSIDE_GAP_H:
                    for j in range(run_start, i):
                        gap[j] = True
                run_start = None
        y = thermal.hourly(ctx.means(HOUR, fit_h * HOUR, ctx.now), start_h, n)
        latest = next((i for i in range(n - 1, -1, -1) if y[i] is not None), None)
        if latest is not None and n - 1 - latest > AWAY_H:
            # away (a camper on the road) or silent: nothing to start from, and
            # it may not be where the forecast is for
            msg = ['No readings since ', {'time': (start_h + latest) * HOUR + HOUR / 2}]
            return {'state': 'waiting', 'tone': 'idle', 'headline': msg, 'summary': msg,
                    'notes': [['Its forecast picks up with its next reading. While it isn’t reporting it may be '
                               f'somewhere else, and the forecast is for {where["name"]}.']]}
        returns = returns_in(y)                     # silences of its own, not the outside's
        read = y
        y = [None if g else v for v, g in zip(y, gap)]
        have = sum(1 for v in y if v is not None)
        if have < (ASKED_MIN_H if asked else MIN_HOURS):
            return {'state': 'waiting', 'tone': 'idle',
                    'headline': [f'Learning how it follows the outside: it takes {"two days" if asked else "a week"} of readings, ',
                                 {'duration': have * HOUR}, ' so far.'],
                    'summary': ['Learning']}
        source = outside['id'] or (where['id'], where['latitude'], where['longitude'])
        cache_key = ('weather-fit', ctx.sid, source, asked, now_h // 6)
        fits = ctx.cache.get(cache_key)
        if fits is None:
            first = fit_h - start_h
            steady, since = steady_fit(x_out, y, first, temp_unit(ctx.units)) if not asked or asked > 7 else (None, first)
            # asked for: exactly those days, and `since` only to say if they span a change
            fits = (thermal.fit(x_out, y, start=first, max_gain=MAX_GAIN), first, since) if asked else (steady, since, since)
            ctx.cache[cache_key] = fits
        model, cut, since = fits
        if model is None:
            msg = ['Can’t tell yet how it follows the outside']
            return {'state': 'waiting', 'tone': 'idle', 'headline': msg, 'summary': msg}

        hours, xc, members = self._ahead(outlook, now_h, next(((start_h + i, v) for i, v in reversed(list(enumerate(out_raw)))
                                                              if v is not None), None))
        if not hours:
            msg = ['The forecast has nothing ahead yet']
            return {'state': 'waiting', 'tone': 'idle', 'headline': msg, 'summary': msg}

        def correction(m: thermal.Model, inp: List[float], seen: List[Optional[float]], back: list):
            """(states now, the miss now, hours since it was seen, how the miss fades
            per hour, the model over history). Just back from a silence, the miss is
            where it was, not the model's everyday miss: it fades at the space's own
            pace (its fast time constant) rather than the everyday one (phi)."""
            pred, states = m.run(inp)
            recent = [i for i in range(n - 1, max(-1, n - 7), -1) if seen[i] is not None][:3]
            miss = sum(seen[i] - pred[i] for i in recent) / len(recent) if recent else 0.0
            age = (n - 1 - recent[0]) if recent else 0
            fade = m.phi
            if back and n - 1 - back[-1][0] < JUST_BACK_H:
                fade = math.exp(-1.0 / m.taus[0])
            return states, miss, age, fade, pred

        def ahead(m, states, miss, age, fade, inp_future):
            out, _ = m.run(inp_future, states)
            return [v + miss * fade ** (k + 1 + age) for k, v in enumerate(out)]

        st, miss, age, fade, pred = correction(model, x_out, y, returns)
        path = lambda x: ahead(model, st, miss, age, fade, x)              # noqa: E731
        sigma = model.miss_sigma
        yc = path(xc)
        ym = [path(x) for x in members]
        last = next((v for v in reversed(read) if v is not None), None)
        fitted_out = [v for v in out_raw[cut:] if v is not None]
        learned = max(1, round((n - 1 - cut) / 24))
        notes = [self._source_note(outlook, outside['units'], where, outside['name'] if outside['id'] else None)]
        if fitted_out and min(xc) < min(fitted_out) - (2 if temp_unit(outside['units']) == 'F' else 1):
            notes.append(['The forecast goes colder outside (', _fmt(min(xc), outside['units']),
                          f') than anything in the {learned} days it learned from (', _fmt(min(fitted_out), outside['units']),
                          '), so this is less sure.'])
        notes.append(self._model_note(model))
        if not asked and cut > fit_h - start_h + 48:
            notes.append(['Learned from ', {'date': (start_h + cut) * HOUR}, ' on: before that it read differently '
                          '(e.g. a sensor moved, a heater set otherwise).'])
        if asked and since > cut + 48:
            notes.append(['It behaved differently before ', {'date': (start_h + since) * HOUR}, ' (e.g. a sensor moved, '
                          f'a heater set otherwise): learning from the last {int((n - 1 - since) // 24)} days leaves that out.'])
        if asked and asked < 7:
            notes.append(['Learned from less than a week, so it’s rougher: expect about twice the usual miss.'])
        notes.append(['Assumes things stay as they were while it learned (e.g. a heater that was on stays on, at the same setting).'])
        if returns and n - 1 - returns[-1][0] < JUST_BACK_H:
            i, silent = returns[-1]
            notes.append(['Reading again since ', {'time': (start_h + i) * HOUR}, ' after ', {'duration': silent * HOUR},
                          ' without: it’s taken to settle back at its own pace.'])
        unmatched = [i for i in range(cut, n) if gap[i] and read[i] is not None]
        if unmatched:
            notes.append([f'Left out {len(unmatched)} hours of readings from while there were none from outside to compare, dotted above.'])
        if model.dropped:
            notes.append([f'Left out {model.dropped} hours of readings that didn’t fit, dotted above (e.g. a door left open).'])
        data = {'model': self._describe(model), 'since': (start_h + cut) * HOUR, 'outside_series': outside['id']}
        out = self._answer(ctx, outlook, where, now_h, start_h, read, pred, hours, yc, ym, sigma, last, notes, data, cut,
                           model.dropped_at + unmatched)
        if not asked:
            out['placeholders'] = {'window': str(learned)}
        return out

    # ------------------------------------------------------------ the answer's parts
    @staticmethod
    def _reach(alert: dict, centre: list, members: list, sigma, ahead: list, last: Optional[float]) -> dict:
        """When the forecast reaches an alert's line, and how likely it is to
        within the forecast: each run's lowest (highest) with the model's miss on top."""
        below = alert['op'] == 'below'
        v = alert['value']
        past = (lambda x: x < v) if below else (lambda x: x > v)          # noqa: E731
        crossing = next((k for k, c in enumerate(centre) if past(c)), None)
        runs = members or [centre]
        chance = 0.0
        for m in runs:
            k = (min if below else max)(range(len(m)), key=m.__getitem__)
            s = sigma(ahead[k])
            chance += _phi(((v - m[k]) if below else (m[k] - v)) / s) if s > 0 else float(past(m[k]))
        chance /= len(runs)
        now = last is not None and past(last)
        back = next((k for k, c in enumerate(centre) if not past(c)), None) if now else None
        return {'op': alert['op'], 'value': v, 'name': alert.get('name') or '', 'crossing': crossing,
                'chance': chance, 'now': now, 'back': back}

    def _answer(self, ctx, outlook, where, now_h, start_h, seen, pred, hours, centre, members, sigma, last,
                notes, data, cut=None, dropped=()) -> dict:
        """cut: the index in `seen` the model learned from (all of it is shown);
        dropped: those in it that the fit left out."""
        units = ctx.units
        t_of = lambda h: h * HOUR + HOUR / 2                                       # noqa: E731
        ahead = [k + 1 for k in range(len(hours))]                                 # hours from now
        # the range: the runs' 10th–90th percentile, and the model's own miss on top
        lows, highs = [], []
        for k, c in enumerate(centre):
            vals = sorted(m[k] for m in members) if members else []
            p10 = vals[int(0.1 * (len(vals) - 1))] if vals else c
            p90 = vals[int(math.ceil(0.9 * (len(vals) - 1)))] if vals else c
            s = Z90 * sigma(ahead[k])
            lows.append(c - math.hypot(c - p10, s))
            highs.append(c + math.hypot(p90 - c, s))
        horizon = hours[-1] * HOUR + HOUR - ctx.now
        soon = [k for k, h in enumerate(hours) if h <= now_h + LOW_DAYS * 24]
        k_low = min(soon, key=lambda k: centre[k])
        k_high = max(soon, key=lambda k: centre[k])
        low_t, low_v = t_of(hours[k_low]), centre[k_low]
        high_t, high_v = t_of(hours[k_high]), centre[k_high]

        # the series' alerts: the most pressing one leads (reached now, then
        # the soonest crossing, then the likeliest)
        reach = [self._reach(a, centre, members, sigma, ahead, last) for a in ctx.alerts]
        reach.sort(key=lambda r: (0 if r['now'] else 1 if r['crossing'] is not None else 2,
                                  r['crossing'] if r['crossing'] is not None else 0, -r['chance']))
        lead = reach[0] if reach else None
        # without the ensemble's runs there's no telling how likely (it would read as certain)
        sure = bool(members)
        likely = lead['chance'] if lead and sure else 0.0
        word = lambda r: 'Below ' if r['op'] == 'below' else 'Above '              # noqa: E731
        if lead and lead['now']:
            b = _level(lead['value'], units)
            tone = 'bad'
            if lead['back'] is None:
                headline = [word(lead), b, ' now, and for the ', {'duration': horizon}, ' the forecast covers']
                summary = [word(lead), b]
            else:
                headline = [word(lead), b, ' now, until about ', {'time': t_of(hours[lead['back']])}]
                summary = [word(lead), b, ' until ', {'time': t_of(hours[lead['back']])}]
        elif lead and lead['crossing'] is not None:
            b = _level(lead['value'], units)
            cross_t = t_of(hours[lead['crossing']])
            tone = 'bad' if cross_t - ctx.now < 3 * DAY else 'warn'
            headline = [word(lead), b, ' from ', {'time': cross_t}]
            summary = [word(lead), b, ' ', {'time': cross_t}]
        elif lead and lead['op'] == 'above':
            b = _level(lead['value'], units)
            tone = 'info' if not sure else 'warn' if likely >= 0.2 else 'ok'
            headline = ['Highest ', _fmt(high_v, units), ' around ', {'time': high_t},
                        *([f', with a {likely:.0%} chance of going above {b}'] if likely >= 0.05 else [])]
            summary = ['High ', _fmt(high_v, units), ' ', {'time': high_t}]
        else:
            b = _level(lead['value'], units) if lead else None
            tone = ('warn' if likely >= 0.2 else 'ok') if lead and sure else 'info'
            headline = ['Lowest ', _fmt(low_v, units), ' around ', {'time': low_t},
                        *([f', with a {likely:.0%} chance of going below {b}'] if likely >= 0.05 else [])]
            summary = ['Low ', _fmt(low_v, units), ' ', {'time': low_t}]

        if where['one_of'] > 1:                      # which weather it is, on the chart too
            summary = [*summary, f' · {where["name"]}']

        stats = [{'label': 'Now', 'value': [_fmt(last, units) if last is not None else '—'],
                  'sub': ['forecast issued ', {'date': outlook['issued']}]}]
        lows_alert = [r for r in reach if r['op'] == 'below']
        highs_alert = [r for r in reach if r['op'] == 'above']
        low_stat = {'label': 'Lowest, next 7 days', 'value': [_fmt(low_v, units)], 'sub': [{'time': low_t}],
                    **({'tone': 'bad' if any(low_v < r['value'] for r in lows_alert) else 'ok'} if lows_alert else {})}
        high_stat = {'label': 'Highest, next 7 days', 'value': [_fmt(high_v, units)], 'sub': [{'time': high_t}],
                     **({'tone': 'bad' if any(high_v > r['value'] for r in highs_alert) else 'ok'} if highs_alert else {})}
        if lead and sure:
            stats.append(high_stat if lead['op'] == 'above' else low_stat)
            c = lead['chance']
            stats.append({'label': f'Chance {word(lead).strip().lower()} {_level(lead["value"], units)}',
                          'value': ['Under 1%' if c < 0.01 else 'Over 99%' if c > 0.99 else f'{c:.0%}'],
                          'sub': ['within ', {'duration': horizon}],
                          'tone': 'bad' if c >= 0.5 else 'warn' if c >= 0.2 else 'ok'})
        else:
            stats += [low_stat, high_stat]
        if data.get('model'):
            stats.append({'label': 'Model fit', 'value': [f'±{data["model"]["rmse"]:.1f} {units}'.rstrip()],
                          'sub': [f'to {data["model"]["hours"] // 24} days of readings']})
        if not sure:
            notes.append(['How sure the outside forecast is couldn’t be fetched, so there’s no likely range or chance for now.'])
        if not reach:
            notes.append(['No alert on this series: add one (the chart’s bell) and this says when it would go off, '
                          'and how likely that is.'])

        # what it learned from, and the model over it: how well it fits is there to see
        first = cut if cut is not None else max(0, now_h - HISTORY_DAYS * 24 - start_h)
        thin = max(1, math.ceil((len(seen) - first) / SHOWN_POINTS))
        shown = range(first + (len(seen) - 1 - first) % thin, len(seen), thin)          # the latest is always one
        at = lambda i: ([round(t_of(start_h + abs(i))), None] if i < 0 else                    # noqa: E731
                        [round(t_of(start_h + i)), round(seen[i], 2)])
        solid, dotted = two_lines(seen, first, dropped, thin)
        history, left_out = [at(i) for i in solid], [at(i) for i in dotted]
        fit = [[round(t_of(start_h + i)), round(pred[i], 2)] for i in shown] if pred else []
        step = 2
        idx = list(range(0, len(hours), step))
        if idx[-1] != len(hours) - 1:
            idx.append(len(hours) - 1)
        start_pt = [[round(ctx.now), round(last, 2)]] if last is not None else []
        forecast = start_pt + [[round(t_of(hours[k])), round(centre[k], 2)] for k in idx]
        band = ([[round(ctx.now), round(last, 2), round(last, 2)]] if last is not None else []) + \
            [[round(t_of(hours[k])), round(lows[k], 2), round(highs[k], 2)] for k in idx]
        if not sure:
            band = []
        # where the forecast reaches an alert (not one it's past already): drawn on the chart too
        marks = []
        for r in reach:
            if r['crossing'] is not None and not r['now']:
                t = t_of(hours[r['crossing']])
                marks.append({'t': t, 'label': f'{word(r)}{_level(r["value"], units)}', 'value': r['value'],
                              'alert': True, 'tone': 'bad' if t - ctx.now < 3 * DAY else 'warn'})
        if not marks:
            marks = [{'t': high_t, 'label': 'Highest', 'value': round(high_v, 2)} if lead and lead['op'] == 'above'
                     else {'t': low_t, 'label': 'Lowest', 'value': round(low_v, 2)}]
        data.update(place=where['id'], lowest=[low_t, low_v], highest=[high_t, high_v], issued=outlook['issued'], models=outlook['models'],
                    alerts=[{'op': r['op'], 'value': r['value'], 'now': r['now'], 'chance': r['chance'] if sure else None,
                             'crossing': t_of(hours[r['crossing']]) if r['crossing'] is not None else None}
                            for r in reach])
        return {
            'tone': tone, 'headline': headline, 'summary': summary, 'stats': stats, 'notes': notes, 'data': data,
            'chart': {'history': history, 'fit': fit, 'left_out': left_out, 'forecast': forecast, 'band': band,
                      'levels': [{'value': r['value'], 'label': f'Alert {r["op"]}'} for r in reach],
                      'marks': marks},
        }

    @staticmethod
    def _describe(m: thermal.Model) -> dict:
        return {'taus': [round(t, 2) for t in m.taus], 'weights': [round(w, 4) for w in m.weights],
                'const': round(m.const, 3), 'rmse': round(m.rmse, 3), 'phi': round(m.phi, 4),
                'hours': m.n, 'dropped': m.dropped, 'gain': round(m.gain, 3)}

    @staticmethod
    def _source_note(outlook: dict, units: str, where: dict, station: Optional[str]) -> list:
        """station: the name of the outdoor series the forecast is checked against, if any."""
        names = [MODEL_NAMES.get(m, m) for m in outlook['models']]
        text = ['Outside: ', names[0] + (f', then {" and ".join(names[1:2])}' if len(names) > 1 else ''),
                f' (Open-Meteo) for {where["name"]}, issued ', {'date': outlook['issued']}, '.']
        checked = outlook.get('verification') or {}
        leads = {l['day']: l for l in checked.get('leads') or []}
        if not station:
            text.append(' There’s no thermometer outdoors there, so its own temperatures for the days gone by stand in for one.')
        if 1 in leads and 7 in leads:
            off = f'±{leads[1]["rmse"]:.1f} {units} a day ahead and ±{leads[7]["rmse"]:.1f} {units} a week ahead'
            text.append((f' At {station} it has been off by {off}' if station else
                         f' It has been off by {off}, against what it said on the day itself')
                        + f' (the last {checked["days"]} days).')
        return text

    @staticmethod
    def _model_note(m: thermal.Model) -> list:
        parts = ['within about ', {'duration': m.taus[0] * HOUR}]
        if len(m.taus) > 1:
            parts += [' and, more slowly, over ', {'duration': m.taus[1] * HOUR}]
        return ['Learned from its readings: it follows a change outside ', *parts,
                f' ({min(m.gain, 9.99):.0%} as much in the end).']
