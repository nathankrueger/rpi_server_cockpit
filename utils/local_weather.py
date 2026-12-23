"""
The Monitor page's weather tile (`POST /api/weather`): what it's like now and the
next three days, for the town in Monitor's settings.

From Open-Meteo (utils/open_meteo.py: NOAA's National Blend of Models, elsewhere
its own pick of model), since 2026-12-23. It was wttr.in, whose numbers and words
come from one coarse global forecast, "now" included: that morning it said 7 °F
at 6 AM where a station read 18, and "Light freezing rain" with 0.0 mm falling
while the airport reported 10 miles of visibility and no weather at all.

* **A place of your own wins** (timeseries/forecast.py; Charts → Data → Sources):
  when one with a thermometer is within 30 km of the town, the forecast is for
  that spot and the temperature is the thermometer's latest reading, not the
  model's idea of it (a valley's town and the house 15 km away were 4 °F apart).
  A reading older than FRESH_S isn't "now": the model's is used until it's back.
* **Today's high and low** are what the thermometer has read so far today and
  the forecast for the hours it hasn't.
* **A day's weather** is its commonest kind of precipitation, if that's likely
  enough (WET_CHANCE), else its typical daytime sky. Not the API's daily code,
  the highest of the day's hours: a 68 °F day of rain with a cold front at 10 PM
  was "Light snow".
* **Snow and ice need the cold** (`plausible()`): the hourly codes called that
  front's rain snow at 47 °F, so above FROZEN_MAX_F they're read as rain.
"""
import time
from collections import Counter
from functools import lru_cache
from typing import Callable, List, Optional

from utils import open_meteo as om

FRESH_S = 20 * 60           # sources report every 1 to 10 minutes
WET_CHANCE = 30             # %, the least the US weather service calls "a chance"
FROZEN_MAX_F = 40
HOUR = 3600.0

# WMO weather codes as Open-Meteo uses them (open-meteo.com/en/docs)
WORDS = {
    2: 'Partly cloudy', 3: 'Cloudy', 45: 'Fog', 48: 'Freezing fog',
    51: 'Light drizzle', 53: 'Drizzle', 55: 'Heavy drizzle', 56: 'Light freezing drizzle', 57: 'Freezing drizzle',
    61: 'Light rain', 63: 'Rain', 65: 'Heavy rain', 66: 'Light freezing rain', 67: 'Freezing rain',
    71: 'Light snow', 73: 'Snow', 75: 'Heavy snow', 77: 'Snow grains',
    80: 'Light showers', 81: 'Showers', 82: 'Heavy showers', 85: 'Light snow showers', 86: 'Snow showers',
    95: 'Thunderstorm', 96: 'Thunderstorm with hail', 99: 'Thunderstorm with heavy hail',
}
AS_RAIN = {56: 51, 57: 53, 66: 61, 67: 65, 71: 61, 73: 63, 75: 65, 77: 51, 85: 80, 86: 81}
COMPASS = ('N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW')

_thermometers: Optional[Callable[[float, float], Optional[dict]]] = None


class UnknownPlace(ValueError):
    pass


def use_thermometers(near: Optional[Callable[[float, float], Optional[dict]]]):
    """`near(lat, lon)` finds your own place there (Places.outside_near). Handed
    in at startup, so this works without the timeseries package."""
    global _thermometers
    _thermometers = near


def words(code, is_day=True) -> Optional[str]:
    if code == 0:
        return 'Sunny' if is_day else 'Clear'
    if code == 1:
        return 'Mostly sunny' if is_day else 'Mostly clear'
    return WORDS.get(code)


@lru_cache(maxsize=64)
def find_place(text: str) -> dict:
    """A town, "town, state" or postal code → {label, latitude, longitude}. A
    street address is found by its town."""
    parts = [p.strip() for p in text.split(',') if p.strip()]
    tries = [', '.join(parts[i:]) for i in range(len(parts) - 1)] + parts[:1]
    for name in tries:
        found = om.search(name, 1)
        if found:
            p = found[0]
            label = [p['name'], p['region'], '' if p['country'] == 'United States' else p['country']]
            return {'label': ', '.join(x for x in label if x), 'latitude': p['latitude'], 'longitude': p['longitude']}
    raise UnknownPlace(f'Couldn’t find “{text}”. Try a town and state, or a ZIP code.')


def plausible(code, temp) -> Optional[int]:
    """A weather code that can be at that temperature (°F)."""
    if code is None:
        return None
    return AS_RAIN.get(int(code), int(code)) if temp is not None and temp > FROZEN_MAX_F else int(code)


def _kind(code: int) -> str:
    if code >= 95:
        return 'storm'
    return 'ice' if code in (56, 57, 66, 67) else 'snow' if code in (71, 73, 75, 77, 85, 86) else 'rain'


def _look(day: dict, hours: List[dict]) -> Optional[int]:
    """The weather code that stands for a day (see above)."""
    codes = [(plausible(h['code'], h['temperature']), h['is_day']) for h in hours if h['code'] is not None]
    wet = [c for c, _ in codes if c >= 51]
    if wet and (day['chance'] is None or day['chance'] >= WET_CHANCE):
        kind = Counter(map(_kind, wet)).most_common(1)[0][0]
        pick = [c for c in wet if _kind(c) == kind]
    else:
        pick = [c for c, light in codes if light and c < 51] or [c for c, _ in codes if c < 51]
    return sorted(pick)[len(pick) // 2] if pick else None


def _range(day: dict, hours: List[dict], read: List[tuple], now_temp: Optional[float]) -> tuple:
    """(high, low) of a day partly measured: `read` where there are readings,
    the forecast for the other hours."""
    seen = {int((t - day['start']) // HOUR) for t, _ in read}
    temps = [v for _, v in read] + [h['temperature'] for h in hours if h['temperature'] is not None and
                                    int((h['t'] - day['start']) // HOUR) not in seen]
    if now_temp is not None:
        temps.append(now_temp)
    return (max(temps), min(temps)) if temps else (day['high'], day['low'])


def weather(location: str, now: Optional[float] = None) -> dict:
    """The tile's answer. Raises UnknownPlace or om.OpenMeteoError."""
    now = time.time() if now is None else now
    town = find_place(location)
    mine = _thermometers(town['latitude'], town['longitude']) if _thermometers else None
    spot = mine or town
    w = om.conditions(spot['latitude'], spot['longitude'])
    current, hours, days = w['now'], w['hours'], w['days']

    temp, feels = current['temperature'], current['feels_like']
    reading = mine['latest'] if mine else None
    if reading and now - reading[0] > FRESH_S:
        reading = None
    if reading:
        if feels is not None and temp is not None:
            feels += reading[1] - temp
        temp = reading[1]
    if temp is None:
        raise om.OpenMeteoError('empty', 'Open-Meteo has no weather for that place.', retriable=True)

    forecast = []
    for i, d in enumerate(days):
        end = days[i + 1]['start'] if i + 1 < len(days) else d['start'] + 24 * HOUR
        its = [h for h in hours if d['start'] <= h['t'] < end]
        high, low = d['high'], d['low']
        if i == 0:
            read = [(t, v) for t, v in mine['today'] if d['start'] <= t < end] if mine else []
            high, low = _range(d, its, read, temp)
        code = _look(d, its)
        forecast.append({'date': d['date'], 'high': high, 'low': low, 'condition': words(code), 'weather_code': code})

    is_day = None if current['is_day'] is None else bool(current['is_day'])
    code = plausible(current['code'], temp)
    wind_from = current['wind_from']
    return {
        'location': town['label'], 'place': mine['name'] if mine else None,
        'thermometer': {'name': mine['series_name'], 'at': reading[0]} if reading else None,
        'forecast_by': 'NOAA’s National Blend of Models' if w['model'] == om.NBM else 'Open-Meteo',
        'temperature': temp, 'feels_like': feels,
        'condition': words(code, is_day is not False), 'weather_code': code, 'is_day': is_day,
        'humidity': None if current['humidity'] is None else round(current['humidity']),
        'wind_mph': current['wind_mph'],
        'wind_dir': None if wind_from is None else COMPASS[round(wind_from / 22.5) % 16],
        'high': forecast[0]['high'] if forecast else None, 'low': forecast[0]['low'] if forecast else None,
        'forecast': forecast,
    }
