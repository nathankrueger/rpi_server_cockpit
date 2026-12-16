"""Notifications: a generic interface for telling you something happened.

Anything in the app reports through one call:

    from notify import Notification, notify
    notify(Notification(title='Garage freezing', message='33.1 °F ...', priority='high',
                        severity='warning', source='alert', key='alert:garage-freeze:garage_temp'))

and never waits: delivery runs in the background (notify/dispatcher.py) to
every enabled channel (notify/channels.py: ntfy today; a new service such as
email is one Channel subclass). Producers today:

  * threshold alerts on chart data (notify/alerts.py)
  * a watched service going down or restarting unasked, the dashboard
    included (notify/services.py)
  * the host rebooting without the dashboard's button (notify/system.py)

Deliberately light: importing the package imports nothing but the data model,
so the gunicorn master can use notify.host_state at exit.
"""
from .model import Notification  # noqa: F401


def service():
    """The process-wide NotifyService (created on first use, not started)."""
    from .core import get_service
    return get_service()


def notify(n):
    """Queue a notification for delivery. Returns its history entry."""
    return service().notify(n)


def note_service_request(service_id, action):
    """The dashboard is about to start / stop / restart a service: what it does
    next was asked for. Never raises (service control must not depend on it)."""
    try:
        service().services.note_request(service_id, action)
    except Exception as e:
        print(f'Notifications: could not note the {action} of {service_id}: {e}')


def start_notifications():
    """Start the dispatcher, the alert engine, the service watcher and the reboot monitor (once)."""
    service().start()
