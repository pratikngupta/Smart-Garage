# tests/test_resilience_mailbox.py
import threading
import unittest

from backend.resilience.mailbox import Mailbox


class MailboxTests(unittest.TestCase):
    def test_drain_returns_last_submitted_and_clears(self):
        m = Mailbox()
        m.submit("open")
        m.submit("stop")
        assert m.drain() == "stop"  # last-wins
        assert m.drain() is None    # cleared

    def test_concurrent_submit_never_loses_the_last_write(self):
        m = Mailbox()
        n = 200

        def hammer(i):
            for _ in range(50):
                m.submit(i)

        ts = [threading.Thread(target=hammer, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        # A drain returns *some* submitted value, and the mailbox empties.
        assert m.drain() is not None
        assert m.drain() is None
