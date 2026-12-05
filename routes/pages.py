"""Page routes for serving HTML templates (with their boot data: routes/boot.py)."""
from flask import Blueprint

from .boot import render_page

pages_bp = Blueprint('pages', __name__)


@pages_bp.route('/')
def index():
    """Serve the main dashboard page."""
    return render_page('index.html')


@pages_bp.route('/monitor')
def monitor():
    """Serve the system monitor page."""
    return render_page('monitor.html')
