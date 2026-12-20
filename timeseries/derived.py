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
from bisect import bisect_left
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


def compile_formula(expr: str, variables: Iterable[str]) -> Tuple[Callable[[dict], float], List[str]]:
    """(fn(env) -> float, the input letters the formula uses, in order of
    first use). Raises FormulaError with a message for people."""
    variables = tuple(variables)
    tree = _parse(expr)
    used: List[str] = []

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
            if node.id in FUNCS:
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
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCS:
                name = node.func.id if isinstance(node.func, ast.Name) else 'that'
                raise FormulaError(f'Unknown function {name}(): use {", ".join(sorted(FUNCS))}')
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
    return fn, used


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
    return v if math.isfinite(v) else None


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


def evaluate(fn, columns: Dict[str, List[Tuple[float, float]]],
             start: Optional[float] = None, end: Optional[float] = None) -> List[Tuple[float, float]]:
    """[(t, value)] of a compiled formula over its inputs' readings
    ({letter: [(t, v)] sorted by t, no None values}), on the union of their
    timestamps within the span every input covers (and [start, end])."""
    if not columns or any(not col for col in columns.values()):
        return []
    lo = max(col[0][0] for col in columns.values())
    hi = min(col[-1][0] for col in columns.values())
    if start is not None:
        lo = max(lo, start)
    if end is not None:
        hi = min(hi, end)
    if lo > hi:
        return []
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
        if ok:
            v = evaluate_point(fn, env)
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

    def compiled(self, defn: dict) -> Callable:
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
