"""External API routes (stocks, weather)."""
import calendar
import json
import math
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request

from utils import local_weather, lttb_downsample
from utils.open_meteo import OpenMeteoError

external_bp = Blueprint('external', __name__)


# The Markets ranges, in calendar months ('1w' is 7 days), and about how many days
# each is (how far back to ask, and how fine the line is).
RANGE_MONTHS = {'1w': 0, '1m': 1, '6m': 6, '1y': 12, '5y': 60, '10y': 120}
RANGE_DAYS = {'1w': 7, '1m': 31, '6m': 184, '1y': 366, '5y': 1827, '10y': 3653}

# Asked for beyond the range: the latest close can be days old (a long weekend)
# and the start date's own market closed (another one).
_PAD_DAYS = 21

# Symbols asked about at once: each is one or two requests of ~0.3 s
_quotes_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='quotes')


def months_before(day, months):
    """The same day of the month, `months` earlier (its last day if it's shorter)."""
    years, month0 = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(years, month0 + 1, min(day.day, calendar.monthrange(years, month0 + 1)[1]))


def _yahoo_bars(symbol, start, end, interval):
    """[(time on the exchange's clock, close)], oldest first, and that clock."""
    # Quote the symbol: it is client input spliced into the URL path,
    # and unquoted '/', '?' or '#' could steer the request elsewhere.
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(str(symbol), safe='')}"
           f"?period1={int(start.timestamp())}&period2={int(end.timestamp())}&interval={interval}")
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=15) as response:
        result = json.loads(response.read().decode())
    chart = ((result.get('chart') or {}).get('result') or [None])[0]
    if not chart:
        return [], None
    tz = ZoneInfo((chart.get('meta') or {}).get('exchangeTimezoneName') or 'America/New_York')
    closes = chart['indicators']['quote'][0].get('close') or []
    return [(datetime.fromtimestamp(t, tz), c)
            for t, c in zip(chart.get('timestamp') or [], closes) if c is not None], tz


def stock_return(symbol, range_key, days, max_points):
    """A symbol's % return over a range, the way stock apps count it: from the
    close on the start date (the last one before it if the market was shut) to
    the latest price. The start is counted back from the day of that latest
    price, in calendar months for a named range, so the figure moves only when
    the price does, not overnight or over a weekend. `days` 0 = everything.
    """
    now = datetime.now(timezone.utc)
    span = RANGE_DAYS[range_key] if range_key else math.ceil(days) or 365 * 50
    daily, tz = _yahoo_bars(symbol, now - timedelta(days=span + _PAD_DAYS), now, '1d')
    if not daily:
        return {'dates': [], 'cumulative_return': [], 'error': 'No data available'}

    as_of = daily[-1][0].date()
    if range_key and RANGE_MONTHS[range_key]:
        start = months_before(as_of, RANGE_MONTHS[range_key])
    elif days == 0:
        start = date.min
    else:
        start = as_of - timedelta(days=span)
    # A symbol that began trading later starts at its first close
    base_at = max((i for i, (t, _) in enumerate(daily) if t.date() <= start), default=0)
    base_time, base_price = daily[base_at]

    # The base is always a daily close; short ranges get finer prices after it.
    # Long ones need no more than a close a week, counted from the base, and the latest.
    if span <= 60:
        interval = '5m' if span <= 7 else '1h'
        after = datetime.combine(base_time.date() + timedelta(days=1), time.min, tz)
        fine, _ = _yahoo_bars(symbol, after, now, interval) if after < now else ([], None)
        points = [daily[base_at]] + [p for p in fine if p[0] >= after]
    elif span <= 366 * 2:
        interval = '1d'
        points = daily[base_at:]
    else:
        interval = '1wk'
        points = daily[base_at:-1:5] + daily[-1:]

    raw_points = len(points)
    returns = [round((price - base_price) / base_price * 100, 4) for _, price in points]
    # Index as X for LTTB to preserve visual shape without time gaps
    if raw_points > max_points:
        kept = [int(i) for i, _ in lttb_downsample(list(enumerate(returns)), max_points)]
        points, returns = [points[i] for i in kept], [returns[i] for i in kept]

    # Compact labels for the axis ticks: "01/15", "Jan 15", "Jan 25" (month, year)
    label = {'5m': '%m/%d', '1h': '%m/%d', '1d': '%b %d', '1wk': '%b %y'}[interval]
    return {
        'indices': list(range(len(points))),
        'date_labels': [t.strftime(label) for t, _ in points],
        'cumulative_return': returns,
        'interval': interval,
        'raw_points': raw_points,
        'displayed_points': len(points),
        'base_price': round(base_price, 2),
        'base_date': base_time.date().isoformat(),
    }


@external_bp.route('/api/stocks/daily-change', methods=['POST'])
def get_stock_daily_change():
    """Get cumulative percentage return for stock symbols from period start.

    This shows how each stock has performed relative to the start of the period,
    making it easy to compare stocks with different share prices.

    Request body:
        symbols: list of stock symbols
        range: '1w', '1m', '6m', '1y', '5y' or '10y' (calendar months; see stock_return)
        days: instead of range, a number of days (0 = all available, default 30)
        max_points: maximum data points per symbol (uses LTTB downsampling, default 10000)
    """
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'success': False, 'error': 'Invalid JSON body'}), 400
        symbols = data.get('symbols', [])
        range_key = data.get('range')
        # `or`-style defaults for null too: a NaN from parseInt() in the browser
        # serializes as null.
        requested_days = data.get('days')
        if requested_days is None:
            requested_days = 30
        max_points = data.get('max_points')
        if max_points is None:
            max_points = 10000

        if not symbols:
            return jsonify({'success': False, 'error': 'No symbols provided'}), 400
        if not isinstance(symbols, list):
            return jsonify({'success': False, 'error': 'symbols must be a list'}), 400
        if range_key is not None and (not isinstance(range_key, str) or range_key not in RANGE_MONTHS):
            return jsonify({'success': False, 'error': f"range must be one of {', '.join(RANGE_MONTHS)}"}), 400
        if (isinstance(requested_days, bool) or not isinstance(requested_days, (int, float))
                or requested_days < 0):
            return jsonify({'success': False, 'error': 'days must be a non-negative number'}), 400
        if isinstance(max_points, bool) or not isinstance(max_points, int) or max_points < 1:
            return jsonify({'success': False, 'error': 'max_points must be a positive integer'}), 400

        stock_data = {}
        asked = [(symbol, _quotes_pool.submit(stock_return, symbol, range_key, requested_days, max_points))
                 for symbol in symbols]
        for symbol, answer in asked:
            try:
                stock_data[symbol] = answer.result()
            except Exception as e:
                print(f"Error fetching data for {symbol}: {e}")
                stock_data[symbol] = {
                    'dates': [],
                    'cumulative_return': [],
                    'error': str(e)
                }

        return jsonify({'success': True, 'data': stock_data})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@external_bp.route('/api/weather', methods=['POST'])
def get_weather():
    """The weather tile, for {location: a town, "town, state" or postal code}
    (utils/local_weather.py). 404 if there's no such place, 502 if the forecast
    can't be fetched."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'Invalid JSON body'}), 400
    location = data.get('location')
    if not isinstance(location, str) or not location.strip():
        return jsonify({'success': False, 'error': 'No location provided'}), 400
    try:
        return jsonify(dict(local_weather.weather(location.strip()[:200]), success=True))
    except local_weather.UnknownPlace as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    except OpenMeteoError as e:
        print(f'Error fetching weather: {e.message}')
        return jsonify({'success': False, 'error': e.message}), 502
