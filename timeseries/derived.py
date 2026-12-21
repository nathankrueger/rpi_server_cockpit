"""
Formula series ("derived"): a series computed from other series, e.g.
"Inside − outside" = A − B, with A and B two stored series.

A formula series has an id of its own (`fx_<slug>`), so anything that reads a
series by id gets it: charts, Monitor tiles, alert rules and their backtest,
CSV export. Nothing is stored but the definition; every read computes it from
its inputs (TimeseriesDB.query_range / query_latest / query_before /
query_minmax_batch branch on the `fx_` prefix), so a formula covers all the
history its inputs have, and editing it rewrites the past too.

* **Formulas** are arithmetic over the inputs A-H: + - * / ** (also ^, ×, ÷,
  −), parentheses, numbers, `pi` and a few functions (FUNCS). They are parsed
  with `ast` and turned into closures over a whitelist of node types: there
  is no eval(), no attribute access, no names but the inputs, so a formula
  can't reach anything but arithmetic. A point whose arithmetic fails
  (division by zero, sqrt of a negative, overflow, a non-finite result) is
  left out, which draws as a gap.
* **Inputs are matched in time.** Sensors report on their own schedules
  (A every 60 s, B every 90 s), so the inputs are put on one time grid, the
  union of their timestamps over the span they all cover, and each input is
  interpolated linearly at every grid time between its two neighbouring
  readings, but only if they are at most a gap apart (max(GAP_FLOOR_S, 5 ×
  that input's median step)); across a longer silence there is no value, so
  the result has a gap too.
* **Derivatives** (`deriv(x[, order[, minutes]])`): the rate of change of
  any expression x per hour, its 2nd or 3rd derivative (per hour², hour³),
  and they nest (`deriv(deriv(A - B))`) and sit inside bigger formulas
  (`A + 2 * deriv(A)`). A derivative needs the series around a point, not
  just the point, so each one is a *stage*: worked out over the whole time
  grid before the rest of the formula (evaluate()), as the least-squares
  slope of x's values within ± half the window (30 minutes by default) of
  each point. A point-to-point difference would turn a sensor's 0.1° step a
  minute into a 6°/h spike, and a 2nd derivative of that is pure noise; the
  fitted slope is exact for a straight line and smooths quantization out.
  Readings that move in steps (a 0.1° sensor on a slowly changing value) are
  turned back into the ramp they came from first, and each point's window
  widens until it holds a few of the steps (_staircase(), _stair_windows()):
  otherwise the slope is 0 between steps and a spike at each.
  The window widens to DERIV_MIN_STEPS grid steps where the grid is coarse
  (a long range read as bucket means), at the ends of the data the window is
  one-sided (the latest value is the slope over the last 15 minutes), and a
  window that covers less than half its width (a gap) gives no value. The
  reads are padded by the formula's `reach` so a range's first points have
  their full window.
* **Inputs are stored series** (built-in or external), never other formulas,
  so there are no cycles.
* **Renames follow.** A node rename/merge (Charts → Data) remaps the formula's
  inputs in the same transaction that moves the series (remap_inputs()).
"""
import ast
import json
import math
import re
import time
from bisect import bisect_left, bisect_right
from typing import Callable, Dict, Iterable, List, Optional, Tuple

PREFIX = 'fx_'
VARIABLES = 'ABCDEFGH'
MAX_INPUTS = len(VARIABLES)
MAX_EXPR_CHARS = 300
MAX_NODES = 120
MAX_NAME_CHARS = 64
MAX_UNITS_CHARS = 24
# Interpolation never bridges a silence longer than this, or 5x the input's
# own median step if that's longer (a series downsampled to 20-minute buckets
# still lines up).
GAP_FLOOR_S = 900
GAP_STEPS = 5
# Derivatives: per hour, fitted over this many minutes by default; at most
# DERIV_MAX_ORDER in one call and MAX_DERIV_PASSES in one formula (each is a
# pass over the whole grid).
DERIV = 'deriv'
DERIV_UNIT_S = 3600.0
DERIV_WINDOW_MIN = 30
DERIV_MAX_WINDOW_MIN = 1440
DERIV_MAX_ORDER = 3
MAX_DERIV_PASSES = 6
DERIV_MIN_STEPS = 4
# A staircase (a sensor's 0.1° steps, see dequantize()) widens each point's
# window until it holds this many of the steps, at most DERIV_STAIR_MAX_HALF_S
# each side: a slope it can't see in fewer steps isn't there to draw.
DERIV_STAIR_STEPS = 6
DERIV_STAIR_MAX_HALF_S = 3 * 3600.0

SCHEMA = '''CREATE TABLE IF NOT EXISTS derived_series (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    units TEXT NOT NULL DEFAULT '',
    expr TEXT NOT NULL,
    inputs TEXT NOT NULL,          -- JSON {"A": "series_id", ...}
    created_at REAL,
    updated_at REAL
)'''


class FormulaError(ValueError):
    """A formula or definition that can't be used; the message is for people.
    `field` names the part of the form it's about (expr, name, inputs, units)."""

    def __init__(self, message: str, field: str = 'expr'):
        super().__init__(message)
        self.field = field


def is_derived_id(sid) -> bool:
    return isinstance(sid, str) and sid.startswith(PREFIX)


def ensure_schema(conn):
    conn.execute(SCHEMA)


# ------------------------------------------------------------------ formulas
def _round(x, n=0):
    return float(round(x, int(n)))


def _avg(*xs):
    return sum(xs) / len(xs)


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def _log(x, base=None):
    return math.log(x) if base is None else math.log(x, base)


# name -> (function, min args, max args or None)
FUNCS: Dict[str, Tuple[Callable, int, Optional[int]]] = {
    'abs': (abs, 1, 1),
    'min': (min, 2, None),
    'max': (max, 2, None),
    'avg': (_avg, 1, None),
    'round': (_round, 1, 2),
    'floor': (lambda x: float(math.floor(x)), 1, 1),
    'ceil': (lambda x: float(math.ceil(x)), 1, 1),
    'sqrt': (math.sqrt, 1, 1),
    'exp': (math.exp, 1, 1),
    'log': (_log, 1, 2),
    'log10': (math.log10, 1, 1),
    'clamp': (_clamp, 3, 3),
}
CONSTANTS = {'pi': math.pi}

_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.Pow: lambda a, b: a ** b,
    ast.Mod: lambda a, b: a % b,
}
_BINOP_WORDS = {ast.BitXor: '^ (use ** or ^ for powers)', ast.FloorDiv: '//', ast.MatMult: '@',
                ast.LShift: '<<', ast.RShift: '>>', ast.BitAnd: '&', ast.BitOr: '|'}


def normalize(expr: str) -> str:
    """The forms people type, as Python: × ÷ − and ^ for a power."""
    return (expr.replace('×', '*').replace('·', '*').replace('÷', '/').replace('−', '-')
            .replace('–', '-').replace('^', '**'))


def _parse(expr) -> ast.Expression:
    if not isinstance(expr, str) or not expr.strip():
        raise FormulaError('Enter a formula, like A - B')
    if len(expr) > MAX_EXPR_CHARS:
        raise FormulaError(f'A formula can be at most {MAX_EXPR_CHARS} characters')
    try:
        tree = ast.parse(normalize(expr).strip(), mode='eval')
    except SyntaxError as e:
        where = f' near character {e.offset}' if e.offset else ''
        raise FormulaError(f'That isn’t a formula{where}: check the brackets and operators') from None
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise FormulaError('That formula is too long')
    return tree


def _var_name(name: str, variables: Iterable[str]) -> Optional[str]:
    """An input letter, as typed (A) or lowercase (a)."""
    up = name.upper()
    return up if len(name) == 1 and up in variables else None


def compile_formula(expr: str, variables: Iterable[str]) -> Tuple["Formula", List[str]]:
    """(Formula, the input letters the formula uses, in order of first use).
    Raises FormulaError with a message for people."""
    variables = tuple(variables)
    tree = _parse(expr)
    used: List[str] = []
    stages: List[Tuple[str, Callable, float]] = []

    def build(node):
        if isinstance(node, ast.Expression):
            return build(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise FormulaError('Only numbers can appear in a formula')
            value = float(node.value)
            return lambda env: value
        if isinstance(node, ast.Name):
            var = _var_name(node.id, variables)
            if var:
                if var not in used:
                    used.append(var)
                return lambda env: env[var]
            if node.id in CONSTANTS:
                value = CONSTANTS[node.id]
                return lambda env: value
            if node.id in FUNCS or node.id == DERIV:
                raise FormulaError(f'{node.id} is a function: write {node.id}(…)')
            if len(node.id) == 1 and node.id.upper() in VARIABLES:
                raise FormulaError(f'{node.id.upper()} isn’t one of the inputs')
            letters = f'{variables[0]}–{variables[-1]}' if len(variables) > 1 else (variables[0] if variables else 'A')
            raise FormulaError(f'Unknown name “{node.id}”: the inputs are {letters}')
        if isinstance(node, ast.BinOp):
            op = _BINOPS.get(type(node.op))
            if not op:
                raise FormulaError(f'The operator {_BINOP_WORDS.get(type(node.op), type(node.op).__name__)} isn’t supported')
            left, right = build(node.left), build(node.right)
            return lambda env: op(left(env), right(env))
        if isinstance(node, ast.UnaryOp):
            inner = build(node.operand)
            if isinstance(node.op, ast.USub):
                return lambda env: -inner(env)
            if isinstance(node.op, ast.UAdd):
                return inner
            raise FormulaError('Only + and - can come before a value')
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == DERIV:
            order, half = _deriv_args(node)
            if len(stages) + order > MAX_DERIV_PASSES:
                raise FormulaError(f'At most {MAX_DERIV_PASSES} derivatives in one formula (deriv(A, 3) counts 3)')
            inner = build(node.args[0])
            for _ in range(order):
                key = f'#d{len(stages)}'
                stages.append((key, inner, half))
                inner = (lambda k: lambda env: env[k])(key)
            return inner
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCS:
                name = node.func.id if isinstance(node.func, ast.Name) else 'that'
                raise FormulaError(f'Unknown function {name}(): use {", ".join(sorted([*FUNCS, DERIV]))}')
            if node.keywords:
                raise FormulaError(f'{node.func.id}() takes plain values, no name=value')
            fn, lo, hi = FUNCS[node.func.id]
            n = len(node.args)
            if n < lo or (hi is not None and n > hi):
                want = str(lo) if lo == hi else (f'{lo} or more' if hi is None else f'{lo}–{hi}')
                raise FormulaError(f'{node.func.id}() takes {want} value{"" if want == "1" else "s"}')
            args = [build(a) for a in node.args]
            return lambda env: fn(*[a(env) for a in args])
        if isinstance(node, ast.Compare):
            raise FormulaError('Comparisons (<, >, ==) aren’t supported')
        if isinstance(node, ast.IfExp):
            raise FormulaError('if … else isn’t supported')
        raise FormulaError('Only numbers, the inputs, + - * / ^ and functions can appear in a formula')

    fn = build(tree)
    if not used:
        raise FormulaError('The formula has to use at least one input')
    return Formula(fn, stages), used


class Formula:
    """A compiled formula. Called with {letter: value} for one point; its
    `stages` are the derivatives in it, (key, inner, half window in seconds)
    in the order they have to be worked out (inner ones first), each over the
    whole time grid, its result put in the point's env under `key` (which is
    no letter, so a formula can't name it). `reach` is how far around a range
    the derivatives look (seconds)."""
    __slots__ = ('fn', 'stages', 'reach')

    def __init__(self, fn, stages):
        self.fn = fn
        self.stages = tuple(stages)
        self.reach = sum(max(half, DERIV_STAIR_MAX_HALF_S) for _key, _inner, half in self.stages)

    def __call__(self, env):
        return self.fn(env)


def _deriv_args(node) -> Tuple[int, float]:
    """(order, half window in seconds) from deriv()'s literal arguments."""
    usage = 'deriv() takes a value, then optionally the order (1, 2 or 3) and a window in minutes: deriv(A), deriv(A, 2), deriv(A, 1, 60)'
    n = len(node.args)
    if node.keywords or n < 1 or n > 3:
        raise FormulaError(usage)

    def number(arg):
        if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)) and not isinstance(arg.value, bool):
            return float(arg.value)
        raise FormulaError(usage)

    order = 1
    if n >= 2:
        o = number(node.args[1])
        if o != int(o) or not 1 <= o <= DERIV_MAX_ORDER:
            raise FormulaError('A derivative’s order is 1, 2 or 3: deriv(A, 2) is the 2nd')
        order = int(o)
    window = DERIV_WINDOW_MIN
    if n == 3:
        window = number(node.args[2])
        if not 1 <= window <= DERIV_MAX_WINDOW_MIN:
            raise FormulaError(f'A derivative’s window is 1 to {DERIV_MAX_WINDOW_MIN} minutes')
    return order, window * 60 / 2


def evaluate_point(fn, env) -> Optional[float]:
    """One value, or None where the arithmetic has no answer."""
    try:
        v = fn(env)
    except (ZeroDivisionError, ValueError, OverflowError, TypeError):
        return None
    if isinstance(v, complex):
        return None  # e.g. (-8) ** 0.5
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return v + 0.0 if math.isfinite(v) else None   # + 0.0: no -0.0


_POWERS = {1: '', 2: '²', 3: '³'}


def _per_hour(units: str, order: int):
    """°F → °F/h → °F/h² (a derivative of a derivative keeps counting)."""
    base, power = units, 0
    for p in (3, 2, 1):
        if units.endswith('/h' + _POWERS[p]):
            base, power = units[:-len('/h' + _POWERS[p])], p
            break
    power += order
    return f'{base}/h{_POWERS[power]}' if power in _POWERS else ''


def units_hint(expr: str, input_units: Dict[str, str]) -> str:
    """The units a formula's result is in, when that follows from its inputs'
    (A - B over two °F series: °F; A + 3: A's; A / B: unknown, ''). A guess
    to prefill the form with; people can change it."""
    try:
        tree = _parse(expr)
    except FormulaError:
        return ''
    unknown = object()

    def walk(node):  # -> units str, None (a plain number), or unknown
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant):
            return None
        if isinstance(node, ast.Name):
            var = _var_name(node.id, input_units)
            if var:
                return input_units.get(var) or unknown
            return None if node.id in CONSTANTS else unknown
        if isinstance(node, ast.UnaryOp):
            return walk(node.operand)
        if isinstance(node, ast.BinOp):
            a, b = walk(node.left), walk(node.right)
            if isinstance(node.op, (ast.Add, ast.Sub, ast.Mod)):
                if a is unknown or b is unknown:
                    return unknown
                if a is None or b is None or a == b:
                    return a if a is not None else b
                return unknown
            if isinstance(node.op, ast.Mult):
                if a is None:
                    return b
                if b is None:
                    return a
                return unknown
            if isinstance(node.op, ast.Div):
                if b is None:
                    return a
                if a is not unknown and a == b:
                    return ''  # a ratio of like units has none
                return unknown
            return unknown if a is not None or b is not None else None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == DERIV:
            try:
                order, _half = _deriv_args(node)
            except FormulaError:
                return unknown
            u = walk(node.args[0])
            if u is unknown:
                return unknown
            return _per_hour(u or '', order)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ('abs', 'min', 'max', 'avg', 'round', 'floor', 'ceil', 'clamp'):
                args = node.args[:1] if node.func.id in ('round',) else node.args
                found = None
                for a in args:
                    u = walk(a)
                    if u is unknown:
                        return unknown
                    if u is not None:
                        if found is not None and u != found:
                            return unknown
                        found = u
                return found
            return unknown
        return unknown

    out = walk(tree)
    return out if isinstance(out, str) else ''


# ------------------------------------------------------------------ alignment
def _gap_for(times: List[float]) -> float:
    if len(times) < 3:
        return GAP_FLOOR_S
    steps = sorted(times[i + 1] - times[i] for i in range(len(times) - 1))
    return max(GAP_FLOOR_S, GAP_STEPS * steps[len(steps) // 2])


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def dequantize(times: List[float], values: List[float]) -> List[float]:
    """The line a staircase of readings came from (see _staircase())."""
    return _staircase(times, values)[0]


def _staircase(times: List[float], values: List[float]) -> Tuple[List[float], Optional[List[float]]]:
    """(values, steps): readings of a slowly changing value from a sensor with a resolution
    (0.1 °F) are a staircase: the same reading for an hour, then one step.
    Their slope over any window shorter than a stair is exactly 0, and a
    spike where a step falls, so a rate of change drawn from them drops to
    0 between spikes. This gives back the ramp the readings came from.

    A run of 2+ equal readings is a *plateau*: the value was within half a
    step (w) of that reading all along. The step size is the smallest gap
    between two plateaus' readings. Between two adjacent plateaus the value
    crossed their midpoint, so that's a knot, halfway in time between the
    last reading of one and the first of the next; a reading that isn't
    part of a plateau (it changes every sample) is a knot itself, except a
    lone reading above (or below) both its neighbours, a flicker: that one
    is held within half a step of them (43.0, 43.1, 43.0 is 43.05). Through a
    plateau the line goes straight from the knot before it to the one after,
    held within ±w of its reading (so a big jump stays a jump, and a plateau
    between a rise and a fall stays flat). At the ends, the line carries on
    the slope before it as far as the plateau allows, so the latest value is
    the trend until the readings say it has slowed. The result is the line
    through the knots at each reading's time.

    `steps` are the times the value moved a whole step from the last one:
    the knots, counting one only once it's a step away from the last counted
    (so a reading flickering between two levels is no steps at all).
    derivative() sizes its window by them.

    Readings that change every sample (or nearly) come back unchanged, with
    steps None: only a series that's mostly plateaus, with at least two
    levels, is a staircase. O(n)."""
    n = len(values)
    if n < 3:
        return list(values), None
    runs = []
    i = 0
    while i < n:
        j = i
        while j + 1 < n and _same(values[j + 1], values[i]):
            j += 1
        runs.append((i, j))
        i = j + 1
    plateaus = [(i, j) for i, j in runs if j > i]
    levels = sorted(values[i] for i, _ in plateaus)
    steps = [b - a for a, b in zip(levels, levels[1:]) if not _same(a, b)]
    if not steps or 2 * sum(j - i + 1 for i, j in plateaus) < n:
        return list(values), None
    w = min(steps) / 2
    base: List[Tuple[float, float]] = []     # knots between plateaus
    plat = []                                # (first, last, index of the knot before it)
    after_plateau = False
    for i, j in runs:
        if i == j:
            v = values[i]
            if 0 < i < n - 1:                # a flicker: one reading above (or below) both sides
                lo, hi = sorted((values[i - 1], values[i + 1]))
                if lo > v:
                    v = max(v, lo - w)
                elif hi < v:
                    v = min(v, hi + w)
            base.append((times[i], v))
            after_plateau = False
            continue
        if after_plateau:
            p = plat[-1][1]
            base.append(((times[p] + times[i]) / 2, (values[p] + values[i]) / 2))
        plat.append((i, j, len(base) - 1))
        after_plateau = True

    def slope(a, b):
        return (b[1] - a[1]) / (b[0] - a[0])

    edges = []
    for i, j, e in plat:
        level, t0, t1 = values[i], times[i], times[j]
        before = base[e] if e >= 0 else None
        after = base[e + 1] if e + 1 < len(base) else None
        if after is None:                     # the end: the trend since the last knot a step away
            k = e - 1
            while k >= 0 and abs(base[k][1] - before[1]) < w:
                k -= 1
            s = slope(base[k], before) if k >= 0 else 0.0
            after = (t1, before[1] + s * (t1 - before[0]))
        if before is None:                    # the start, the same way round
            k = e + 2
            while k < len(base) and abs(base[k][1] - after[1]) < w:
                k += 1
            s = slope(after, base[k]) if k < len(base) else 0.0
            before = (t0, after[1] - s * (after[0] - t0))
        for t in (t0, t1):
            v = before[1] + (after[1] - before[1]) * (t - before[0]) / (after[0] - before[0])
            edges.append((t, min(max(v, level - w), level + w)))
    knots = sorted(base + edges)
    out = []
    k = 0
    for t in times:
        while knots[k + 1][0] < t:
            k += 1
        (ta, va), (tb, vb) = knots[k], knots[k + 1]
        out.append(va + (vb - va) * (t - ta) / (tb - ta) if tb > ta else vb)
    moves: List[float] = []
    ref = None
    for t, v in base:
        if ref is None or abs(v - ref) >= 0.99 * 2 * w:
            moves.append(t)
            ref = v
    return out, moves


def _stair_windows(ts: List[float], moves: List[float], half: float) -> List[float]:
    """Each point's half window on a staircase: the smallest that holds
    DERIV_STAIR_STEPS of its steps (the nearest ones, so near the end of the
    data, the last few), between `half` and DERIV_STAIR_MAX_HALF_S. The
    nearest k steps are a block of the sorted list that only moves right as
    t does: O(n)."""
    k = DERIV_STAIR_STEPS
    cap = max(half, DERIV_STAIR_MAX_HALF_S)
    if len(moves) < k:
        return [cap] * len(ts)
    out = []
    lo = 0
    for t in ts:
        while lo + k < len(moves) and moves[lo + k] - t < t - moves[lo]:
            lo += 1
        out.append(min(cap, max(half, t - moves[lo], moves[lo + k - 1] - t)))
    return out


def derivative(times: List[float], values: List[Optional[float]], half_s: float) -> List[Optional[float]]:
    """d/dt per hour at each time: the least-squares slope of the values
    within ±half_s of it (None values left out), the window widened to
    DERIV_MIN_STEPS steps of the series where it's coarser than that. None
    where the window holds fewer than 3 values or covers less than half its
    width. A staircase of quantized readings is turned back into its ramp
    first (_staircase()), and each point's window widens until it holds
    DERIV_STAIR_STEPS of the staircase's steps (≤ DERIV_STAIR_MAX_HALF_S each
    side): a 0.1° sensor that moves a step an hour shows its slope over a
    few hours, not 30 minutes, while one moving a step a minute keeps the
    window it was given. Prefix sums (O(n log n) with the windows'
    bisects); times are hours from the middle of the series, so the sums
    stay small enough that the slope's cancellation costs no visible
    precision."""
    pts = [(t, v) for t, v in zip(times, values) if v is not None]
    out: List[Optional[float]] = [None] * len(times)
    if len(pts) < 3:
        return out
    ts = [t for t, _ in pts]
    ramp, moves = _staircase(ts, [v for _, v in pts])
    pts = list(zip(ts, ramp))
    steps = sorted(ts[i + 1] - ts[i] for i in range(len(ts) - 1))
    half = max(half_s, DERIV_MIN_STEPS / 2 * steps[len(steps) // 2])
    halves = _stair_windows(ts, moves, half) if moves is not None else None
    mid = (ts[0] + ts[-1]) / 2
    sx, sxx, sy, sxy = [0.0], [0.0], [0.0], [0.0]
    for t, v in pts:
        x = (t - mid) / DERIV_UNIT_S
        sx.append(sx[-1] + x)
        sxx.append(sxx[-1] + x * x)
        sy.append(sy[-1] + v)
        sxy.append(sxy[-1] + x * v)
    slope_at = {}
    n = len(ts)
    a = b = 0
    for i, t in enumerate(ts):
        if halves is None:
            h = half
            while ts[a] < t - h:
                a += 1
            while b < n and ts[b] <= t + h:
                b += 1
        else:
            h = halves[i]
            a, b = bisect_left(ts, t - h), bisect_right(ts, t + h)
        m = b - a
        if m < 3 or ts[b - 1] - ts[a] < h:
            continue
        x1, x2 = sx[b] - sx[a], sxx[b] - sxx[a]
        y1, xy = sy[b] - sy[a], sxy[b] - sxy[a]
        den = m * x2 - x1 * x1
        if den <= 1e-12 * m * x2:
            continue
        slope_at[t] = (m * xy - x1 * y1) / den
    for i, t in enumerate(times):
        if values[i] is not None:
            out[i] = slope_at.get(t)
    return out


def evaluate(fn, columns: Dict[str, List[Tuple[float, float]]],
             start: Optional[float] = None, end: Optional[float] = None) -> List[Tuple[float, float]]:
    """[(t, value)] of a compiled formula over its inputs' readings
    ({letter: [(t, v)] sorted by t, no None values}), on the union of their
    timestamps within the span every input covers (and [start, end]). A
    formula with derivatives works them out over everything it was given
    (the caller pads by its `reach`), then keeps [start, end]."""
    if not columns or any(not col for col in columns.values()):
        return []
    lo = max(col[0][0] for col in columns.values())
    hi = min(col[-1][0] for col in columns.values())
    stages = getattr(fn, 'stages', ())
    keep_lo = lo if start is None else max(lo, start)
    keep_hi = hi if end is None else min(hi, end)
    if keep_lo > keep_hi:
        return []
    if not stages:
        lo, hi = keep_lo, keep_hi
    cols = []
    grid = set()
    for var, col in columns.items():
        times = [t for t, _ in col]
        values = [v for _, v in col]
        cols.append((var, times, values, _gap_for(times)))
        a = bisect_left(times, lo)
        for t in times[a:]:
            if t > hi:
                break
            grid.add(t)
    out = []
    grid_times: List[float] = []   # with derivatives: every aligned point, and its env
    envs: List[dict] = []
    pos = {var: 0 for var, *_ in cols}
    env = {}
    for t in sorted(grid):
        ok = True
        for var, times, values, gap in cols:
            i = pos[var]
            n = len(times)
            while i < n and times[i] < t:
                i += 1
            pos[var] = i
            if i < n and times[i] == t:
                env[var] = values[i]
            elif 0 < i < n and times[i] - times[i - 1] <= gap:
                t0, t1 = times[i - 1], times[i]
                v0, v1 = values[i - 1], values[i]
                env[var] = v0 + (v1 - v0) * (t - t0) / (t1 - t0)
            else:
                ok = False
                break
        if not ok:
            continue
        if stages:
            grid_times.append(t)
            envs.append(dict(env))
            continue
        v = evaluate_point(fn, env)
        if v is not None:
            out.append((t, v))
    for key, inner, half in stages:
        slopes = derivative(grid_times, [evaluate_point(inner, e) for e in envs], half)
        for e, d in zip(envs, slopes):
            e[key] = d
    for t, e in zip(grid_times, envs):
        if keep_lo <= t <= keep_hi:
            v = evaluate_point(fn, e)
            if v is not None:
                out.append((t, v))
    return out


# ------------------------------------------------------------------ definitions
def slug(name: str) -> str:
    s = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')
    return s[:40].strip('_') or 'formula'


def clean_definition(raw, series_meta: Callable[[str], Optional[dict]]) -> dict:
    """Validate a definition from the API: {name, units, expr, inputs}.
    `series_meta(id)` gives a stored series' {name, units} or None. Returns
    the canonical form; raises FormulaError (with .field) otherwise."""
    if not isinstance(raw, dict):
        raise FormulaError('Expected a JSON object', 'name')
    inputs = raw.get('inputs')
    if not isinstance(inputs, dict) or not inputs:
        raise FormulaError('Pick at least one input series', 'inputs')
    if len(inputs) > MAX_INPUTS:
        raise FormulaError(f'At most {MAX_INPUTS} inputs', 'inputs')
    clean_inputs = {}
    for var in sorted(inputs):
        sid = inputs[var]
        if var not in VARIABLES:
            raise FormulaError(f'Inputs are named {VARIABLES[0]}–{VARIABLES[-1]}', 'inputs')
        if not isinstance(sid, str) or not sid.strip():
            raise FormulaError(f'Pick a series for {var}', 'inputs')
        sid = sid.strip()
        if is_derived_id(sid):
            raise FormulaError(f'{var} is a formula series: a formula can only use stored series', 'inputs')
        if series_meta(sid) is None:
            raise FormulaError(f'{var}: there’s no series “{sid}”', 'inputs')
        clean_inputs[var] = sid
    _fn, used = compile_formula(raw.get('expr'), clean_inputs)
    unused = [v for v in clean_inputs if v not in used]
    if unused:
        raise FormulaError(f'{", ".join(unused)} {"isn’t" if len(unused) == 1 else "aren’t"} used in the formula: '
                           f'use {"it" if len(unused) == 1 else "them"} or remove {"it" if len(unused) == 1 else "them"}')
    name = raw.get('name')
    if not isinstance(name, str) or not name.strip():
        raise FormulaError('Give the series a name', 'name')
    name = ' '.join(name.split())
    if len(name) > MAX_NAME_CHARS:
        raise FormulaError(f'A name can be at most {MAX_NAME_CHARS} characters', 'name')
    units = raw.get('units', '')
    if units is None:
        units = ''
    if not isinstance(units, str) or len(units.strip()) > MAX_UNITS_CHARS:
        raise FormulaError(f'Units can be at most {MAX_UNITS_CHARS} characters', 'units')
    return {'name': name, 'units': units.strip(), 'expr': ' '.join(raw['expr'].split()), 'inputs': clean_inputs}


def describe(defn: dict, series_meta: Callable[[str], Optional[dict]]) -> str:
    """"= A − B (A: Shop Temperature, B: Outdoor Temperature)"."""
    parts = []
    for var, sid in defn['inputs'].items():
        meta = series_meta(sid)
        parts.append(f'{var}: {meta["name"] if meta else sid + " (missing)"}')
    return f'= {defn["expr"]} ({", ".join(parts)})'


class DerivedStore:
    """The definitions, in the timeseries DB's own `derived_series` table.
    Reads open their own connection (they run in tpool threads like every
    chart read); writes go through `connect` under the caller's lock."""

    def __init__(self, connect: Callable):
        self.connect = connect
        self._compiled: Dict[Tuple[str, Tuple[str, ...]], Callable] = {}

    @staticmethod
    def _row(row) -> dict:
        return {'id': row['id'], 'name': row['name'], 'units': row['units'], 'expr': row['expr'],
                'inputs': json.loads(row['inputs']), 'created_at': row['created_at'], 'updated_at': row['updated_at']}

    def get(self, sid: str) -> Optional[dict]:
        if not is_derived_id(sid):
            return None
        conn = self.connect()
        try:
            row = conn.execute('SELECT * FROM derived_series WHERE id = ?', (sid,)).fetchone()
            return self._row(row) if row else None
        finally:
            conn.close()

    def list(self) -> List[dict]:
        conn = self.connect()
        try:
            return [self._row(r) for r in conn.execute('SELECT * FROM derived_series ORDER BY name')]
        finally:
            conn.close()

    def create(self, clean: dict) -> dict:
        conn = self.connect()
        try:
            base = PREFIX + slug(clean['name'])
            sid, n = base, 2
            while conn.execute('SELECT 1 FROM derived_series WHERE id = ?', (sid,)).fetchone():
                sid, n = f'{base}_{n}', n + 1
            now = time.time()
            conn.execute('INSERT INTO derived_series (id, name, units, expr, inputs, created_at, updated_at) '
                         'VALUES (?, ?, ?, ?, ?, ?, ?)',
                         (sid, clean['name'], clean['units'], clean['expr'], json.dumps(clean['inputs']), now, now))
            conn.commit()
        finally:
            conn.close()
        return self.get(sid)

    def update(self, sid: str, clean: dict) -> Optional[dict]:
        conn = self.connect()
        try:
            cur = conn.execute('UPDATE derived_series SET name = ?, units = ?, expr = ?, inputs = ?, updated_at = ? '
                               'WHERE id = ?',
                               (clean['name'], clean['units'], clean['expr'], json.dumps(clean['inputs']), time.time(), sid))
            conn.commit()
            if not cur.rowcount:
                return None
        finally:
            conn.close()
        return self.get(sid)

    def delete(self, sid: str) -> bool:
        conn = self.connect()
        try:
            cur = conn.execute('DELETE FROM derived_series WHERE id = ?', (sid,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def compiled(self, defn: dict) -> "Formula":
        key = (defn['expr'], tuple(sorted(defn['inputs'])))
        fn = self._compiled.get(key)
        if fn is None:
            fn, _used = compile_formula(defn['expr'], defn['inputs'])
            if len(self._compiled) > 256:
                self._compiled.clear()
            self._compiled[key] = fn
        return fn


def remap_inputs(conn, old_id: str, new_id: str) -> int:
    """Point every formula that used `old_id` at `new_id` (a node rename or
    merge). Runs inside the caller's transaction; returns how many changed."""
    try:
        rows = conn.execute('SELECT id, inputs FROM derived_series').fetchall()
    except Exception:
        return 0  # a DB from before formulas: nothing to remap
    changed = 0
    for row in rows:
        inputs = json.loads(row[1])
        if old_id in inputs.values():
            inputs = {k: (new_id if v == old_id else v) for k, v in inputs.items()}
            conn.execute('UPDATE derived_series SET inputs = ? WHERE id = ?', (json.dumps(inputs), row[0]))
            changed += 1
    return changed
