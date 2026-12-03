import sqlite3
import tempfile
import unittest
from pathlib import Path

from monitor import initialize, record


class DebounceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.sqlite"
        self.restart()

    def restart(self):
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        initialize(self.db)

    def trades(self, *samples):
        checkpoint = self.db.execute("SELECT cursor, trade_id, price FROM checkpoint").fetchone()
        batch = [(str(price), 0, second, "b", "m", "", second + 1) for second, price in samples]
        record(self.db, checkpoint, batch, str(batch[-1][-1]))

    def alerts(self):
        return self.db.execute("SELECT level, direction FROM outbox ORDER BY id").fetchall()

    def test_brief_excursion_then_sustained_cross_and_reversal(self):
        self.trades((0, 53499))
        self.trades((1, 53500), (15, 53499), (31, 53501), (60, 53502))
        self.assertEqual(self.alerts(), [])
        self.trades((61, 53499), (90, 53498))
        self.assertEqual(self.alerts(), [(53500, "up")])
        self.trades((91, 53499))
        self.assertEqual(self.alerts(), [(53500, "up"), (53500, "down")])

    def test_levels_are_independent_across_restart_and_replay(self):
        self.trades((0, 53499))
        self.trades((1, 54001), (20, 53999))
        self.db.close()
        self.restart()
        self.trades((20, 53999), (31, 53999), (60, 53999))
        self.assertEqual(self.alerts(), [(53500, "up")])

    def test_historical_page_uses_trade_times(self):
        self.trades((0, 54501))
        self.trades((10, 53499), (39, 53501), (42, 54501), (75, 54501))
        self.assertEqual(self.alerts(), [
            (54500, "down"), (54000, "down"), (54000, "up"), (54500, "up")
        ])
