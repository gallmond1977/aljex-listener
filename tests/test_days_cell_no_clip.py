"""Days Since Load: loads 60+ days old use the same stacked layout as recent rows
(days count on top, MM/DD/YY below) instead of 'Last load MM/DD/YY', which was cut off
in the narrow column. Next follow-up action pills wrap instead of clipping."""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DaysCellTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            cls.html = f.read()

    def test_no_last_load_text_in_days_cells(self):
        self.assertNotIn('class="days-calm" title="${days} days since last load">Last load', self.html)
        self.assertEqual(self.html.count('class="days-cell days-old"'), 3)

    def test_old_loads_show_days_and_short_date(self):
        i = self.html.index('class="days-cell days-old"')
        chunk = self.html[i:i + 400]
        self.assertIn('days-badge days-calm-badge">${days}', chunk)
        self.assertIn("days-date", chunk)

    def test_action_pill_wraps(self):
        self.assertIn(".my-customers-table .act-chip { white-space: normal;", self.html)


if __name__ == "__main__":
    unittest.main()
