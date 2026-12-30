"""Is anyone looking? Work that's only worth doing for a page that shows it
(asking the remote machines how they are) runs while one says so.

A look holds for LEASE_S, and an open page repeats it well within that
(Dashboard: every 20 s while it's on screen). So a closed tab, a locked phone
and a cut connection all end it alike, with nothing to clean up.
"""
import threading
import time

LEASE_S = 50


class Onlookers:
    def __init__(self, now=time.monotonic):
        self._now, self._until = now, float('-inf')
        self._changed = threading.Condition()

    def look(self):
        with self._changed:
            self._until = self._now() + LEASE_S
            self._changed.notify_all()

    def anyone(self):
        return self._now() < self._until

    def wait(self):
        """Until somebody looks."""
        with self._changed:
            while not self.anyone():
                self._changed.wait()


remote_machines = Onlookers()
