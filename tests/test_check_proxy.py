import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from check_proxy import evaluate


class CheckProxyTests(unittest.TestCase):
    def test_alert_levels(self):
        quiet = {"overloaded": 5, "proxy_errors": 2}
        busy = {"overloaded": 9, "proxy_errors": 2}
        self.assertEqual(evaluate(200, 200, quiet, quiet), (0, []))
        self.assertEqual(evaluate(200, 200, quiet, busy), (1, ["4 rejected for overload"]))
        self.assertEqual(evaluate(200, 503, quiet, quiet)[0], 2)
        self.assertEqual(evaluate(0, 0, None, None)[0], 2)
        self.assertEqual(evaluate(200, 200, None, None)[0], 1)
        self.assertEqual(evaluate(200, 200, busy, quiet)[0], 0)  # counters reset by restart
