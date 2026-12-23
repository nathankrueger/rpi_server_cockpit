"""
Analyses: a question asked of a series ("how long will this battery last?"),
answered from its stored readings. The Charts page can put any analysis on any
series of any chart (static/analysis.js); routes are analysis_routes.py.

An analysis is one Analysis subclass, registered with @register. It declares
what it needs as a `fields` schema (the dialog renders its form from it, and
clean_params() checks against it) and answers with a result in one generic
shape, so a new kind of analysis needs no route and no frontend:

    @register
    class Trend(Analysis):
        type = 'trend'
        label = 'Trend'
        icon = 'trend-up'
        units = None                      # any series
        fields = [Field('window', 'Fit to', 'select', default='7', options=[...])]
        def run(self, ctx, params): return {...}

**The result** (`run()`'s dict; every key but `state` optional):
  state     'ok', or 'waiting': no answer yet, `headline` says why
  tone      'ok' | 'warn' | 'bad' | 'info' | 'idle' (colors the icon, never text alone)
  headline  the answer, as text parts
  summary   the same in a few words, for the strip on the chart's card
  stats     [{label, value: parts, sub: parts, tone}]
  notes     [parts]: what it assumed, what makes it unsure
  chart     {history: [[t, v]] (v null: a break in the line), fit: [[t, v]], forecast: [[t, v]],
             left_out: [[t, v]] (readings the fit left out: a dotted line, v null between stretches),
             band: [[t, low, high]], levels: [{value, label}], marks: [{t, label, value?, alert?, tone?}]}
            in the series' own units; `forecast` is also drawn on the chart itself,
            and so are the marks with `alert: true` (where the forecast reaches one of
            the series' alerts, in the color of `tone`)
  data      the numbers behind the text, for tests and other programs
  placeholders  {field: text} shown in an empty number field: its automatic value

**Text parts**: a string, or a list of strings and {time: t} / {date: t} /
{dates: [t1, t2]} / {duration: seconds} / {durations: [s1, s2]}, which the browser writes out in the viewer's own
time zone and locale (the server never formats a time).

**A setting that must be right** (`Field(keep=True)`, a choice): saved with the
analysis even when it's the default, since the default may change (which
place a sensor is at), and one that's no longer offered is refused, never
swapped for the default. An AnalysisError carries the `fields`, so the dialog
can still offer the others.

**Alerts**: an analysis has no thresholds of its own. `ctx.alerts` are the
series' enabled above/below alert rules (Charts → Alerts), and one that
forecasts says when, and how likely, its series reaches them.
"""
import math
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional

HOUR = 3600.0
DAY = 86400.0


class AnalysisError(ValueError):
    """An analysis that can't be run as asked; the message is for people.
    `field` names the setting it's about, if any; `fields` are the settings on
    offer, once they're known."""

    def __init__(self, message: str, field: Optional[str] = None):
        super().__init__(message)
        self.field = field
        self.fields: List[dict] = []


@dataclass
class Field:
    name: str
    label: str
    kind: str = 'select'                    # select | number
    default: Any = None                     # number: None = automatic
    options: Optional[List[dict]] = None    # select: [{value, label, group?, short?}] (short: to tell two analyses apart)
    help: str = ''
    placeholder: str = ''
    unit: str = ''
    min: Optional[float] = None
    max: Optional[float] = None
    keep: Optional[bool] = None             # select: saved even when it's the default, refused when no longer offered
    gone: str = ''                          # keep: what to say then

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in (None, '')}


class Context:
    """What an analysis may read: one series' readings (and, by id, others')."""

    def __init__(self, db, sid: str, meta: dict, now: Optional[float] = None,
                 all_series: Callable[[], List[dict]] = lambda: [], cache: Optional[dict] = None,
                 alerts: Optional[List[dict]] = None, others: Optional[List[dict]] = None):
        self.db = db
        self.sid = sid
        self.name = meta['name']
        self.units = (meta.get('units') or '').strip()
        self.now = time.time() if now is None else now
        self.all_series = all_series        # () -> [{id, name, units, kind}] of stored series; kind: see analysis_routes._kind
        # Things worked out from a whole history, for the next analysis too
        # (the routes keep one dict for a while; its keys name series and purpose).
        self.cache = {} if cache is None else cache
        # The series' enabled threshold alerts: [{op: 'below' | 'above', value, name}]
        self.alerts = list(alerts or [])
        # The other analyses of this kind on the charts, [{series_id, params}]: what a
        # new one can start from (only for a kind with `suggests`)
        self.others = list(others or [])

    def means(self, width: float, start: float = 0, end: Optional[float] = None,
              sid: Optional[str] = None) -> List[tuple]:
        """[(time, mean value)] of a series, one per `width` seconds that has readings."""
        return self.db.query_means(sid or self.sid, start, self.now if end is None else end, width)


class Analysis:
    type = ''
    label = ''
    icon = 'activity'
    description = ''
    units: Optional[tuple] = None           # the units it understands (None = any)
    units_help = ''                         # "a voltage (V or mV)", for the refusal
    help_url = ''                           # a page that explains how it works, linked from the dialog
    suggests: tuple = ()                    # the settings whose default takes after the others of its kind (Context.others)
    fields: List[Field] = []

    @classmethod
    def info(cls) -> dict:
        return {'type': cls.type, 'label': cls.label, 'icon': cls.icon, 'description': cls.description,
                'units': list(cls.units) if cls.units else None, 'units_help': cls.units_help,
                'suggests': list(cls.suggests), 'help_url': cls.help_url}

    @classmethod
    def accepts(cls, units: str) -> bool:
        return cls.units is None or (units or '').strip().lower() in {u.lower() for u in cls.units}

    @classmethod
    def version(cls) -> Any:
        """Changes when something outside the series that answers depend on does
        (a weather forecast arriving): kept answers from before it aren't used."""
        return None

    def resolve_fields(self, ctx: Context) -> List[Field]:
        """The fields as they apply to this series (a subclass can add options
        that depend on the data)."""
        return [replace(f) for f in self.fields]

    def run(self, ctx: Context, params: dict) -> dict:
        raise NotImplementedError


REGISTRY: Dict[str, type] = {}


def register(cls):
    REGISTRY[cls.type] = cls
    return cls


def clean_params(fields: List[Field], raw: Any) -> dict:
    """Known settings only, checked; a missing or blank one gets its default.
    A choice that's no longer offered (a recording whose data was cleared)
    also falls back to the default, so a saved analysis never breaks, unless
    the field says it must be right (`keep`)."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise AnalysisError('Settings must be an object')
    out = {}
    for f in fields:
        v = raw.get(f.name)
        if v is None or v == '':
            out[f.name] = f.default
        elif f.kind == 'number':
            if isinstance(v, bool):
                raise AnalysisError(f'{f.label} must be a number', f.name)
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise AnalysisError(f'{f.label} must be a number', f.name) from None
            low, high = f.min, f.max
            if not math.isfinite(v) or (low is not None and v < low) or (high is not None and v > high):
                span = (f'between {low:g} and {high:g}' if low is not None and high is not None
                        else f'at least {low:g}' if low is not None else f'at most {high:g}' if high is not None
                        else 'a finite number')
                raise AnalysisError(f'{f.label} must be {span}', f.name)
            out[f.name] = v
        else:
            v = str(v)
            known = any(o['value'] == v for o in f.options or [])
            if f.keep and not known:
                raise AnalysisError(f.gone or f'{f.label}: that choice is gone. Pick another.', f.name)
            out[f.name] = v if known else f.default
    return out


def analyze(ctx: Context, type_: Any, raw_params: Any) -> dict:
    """Run one analysis: {type, label, icon, series_id, series_name, units,
    fields, params, + its result}. Raises AnalysisError."""
    cls = REGISTRY.get(type_) if isinstance(type_, str) else None
    if cls is None:
        raise AnalysisError('No such analysis')
    if not cls.accepts(ctx.units):
        raise AnalysisError(f'{cls.label} needs {cls.units_help or "another kind of series"}; '
                            f'{ctx.name} is in {ctx.units or "no units"}.')
    a = cls()
    fields = a.resolve_fields(ctx)
    result = {'state': 'ok', 'tone': 'info', 'headline': [], 'summary': [], 'stats': [], 'notes': [], 'chart': {}}
    try:
        params = clean_params(fields, raw_params)
        result.update(a.run(ctx, params))
    except AnalysisError as e:
        e.fields = [f.to_dict() for f in fields]
        raise
    result.update({'type': cls.type, 'label': cls.label, 'icon': cls.icon, 'series_id': ctx.sid,
                   'series_name': ctx.name, 'units': ctx.units, 'at': ctx.now, 'params': params,
                   'fields': [f.to_dict() for f in fields]})
    return result


from . import battery  # noqa: E402,F401  (registers BatteryLife)
from . import weather  # noqa: E402,F401  (registers WeatherForecast)
