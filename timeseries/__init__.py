"""Timeseries data collection and storage package."""

from .config import (
    TimeseriesBase,
    get_timeseries,
    get_all_timeseries,
    get_timeseries_info,
)
from .db import TimeseriesDB
from .routes import timeseries_bp, get_timeseries_db
from . import data_routes  # noqa: F401  (registers /api/data/* on timeseries_bp)
from . import derived_routes  # noqa: F401  (registers /api/timeseries/derived* on timeseries_bp)
from . import analysis_routes  # noqa: F401  (registers /api/timeseries/analyses + /analyze on timeseries_bp)
from . import source_routes  # noqa: F401  (registers /api/sources/* on timeseries_bp)
from .collector import start_collector, stop_collector, TimeseriesCollector
