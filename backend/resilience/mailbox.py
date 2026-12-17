"""Race-free, last-wins command mailbox.

The bridge used to hold its pending command in a bare ``_pending_command``
attribute: the tracking loop read it and set it to ``None`` in two
unsynchronized steps, so a command submitted between the read and the clear
was silently dropped. Mailbox puts both operations under one lock. Submit is
last-wins — the newest command replaces any earlier one — and drain()
atomically reads-and-clears, so the lock closes the read-clear window the
bridge's old slot left open and no submitted command can be lost.
"""

import threading


class Mailbox:
    """Single-slot mailbox: last submit wins, drain() takes the slot atomically."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._item = None

    def submit(self, item) -> None:
        """Record item as the pending command, replacing any earlier one."""
        with self._lock:
            self._item = item

    def drain(self):
        """Return the most recent submitted item and clear the slot, or None."""
        with self._lock:
            item = self._item
            self._item = None
            return item
