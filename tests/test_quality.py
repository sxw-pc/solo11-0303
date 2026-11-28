from pathlib import Path
import unittest

import test_fairness as existing
from fairpool.cli import MODULES
from fairpool.store import Desk


class QualityTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    claim = existing.FairnessTest.claim
    tick = existing.FairnessTest.tick

    def test_actual_acknowledged_pixels_are_measured(self):
        self.through("worker")
        self.action("quality.target", target="reference", samples=[8, 8])
        self.submit("patch")
        self.tick(2)
        self.claim("patch-lease")
        self.action("quality.check", "unknown or unavailable record", report="early", target="reference",
                    job="patch", limit=1)
        self.action("execution.ack", lease="patch-lease", worker="node", certificate=1, at=3,
                    output={"samples": [9, 7]})
        report = self.action("quality.check", report="accepted", target="reference", job="patch", limit=1)
        self.assertTrue(report["passed"])
        self.assertEqual(report["errors"], [1, -1])
        self.action("quality.target", target="refined", samples=[9, 9])
        refined = self.action("quality.check", report="comparison", target="refined", job="patch", limit=1)
        self.assertFalse(refined["passed"])
        self.desk = Desk(Path(self.desk.path), MODULES)
        self.assertEqual(self.action("quality.read", report="accepted"), report)
        self.assertTrue(self.desk.audit()["verified"])
