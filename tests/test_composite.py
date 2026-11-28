import unittest

import test_fairness as existing


class CompositeTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    claim = existing.FairnessTest.claim
    tick = existing.FairnessTest.tick

    def test_build_uses_accepted_outputs_and_layer_order(self):
        self.through("worker")
        for index, (job, pixels, alpha) in enumerate([
            ("base", [8, 10], [16, 16]), ("cover", [16, 2], [8, 16]),
        ], 1):
            lease = f"render-{index}"
            self.submit(job)
            self.tick(index * 2)
            self.claim(lease)
            self.action("composite.build", "unknown or unavailable record", strip="pending", layers=[job])
            self.action("execution.ack", lease=lease, worker="node", certificate=1, at=index * 2 + 1,
                        output={"pixels": pixels, "alpha": alpha})
        rendered = self.action("composite.build", strip="front", layers=["base", "cover"])
        self.assertEqual(rendered["pixels"], [12, 2])
        back = self.action("composite.build", strip="back", layers=["cover", "base"])
        self.assertEqual(back["pixels"], [8, 10])
        self.assertEqual(self.action("composite.read", strip="front"), rendered)
        self.assertTrue(self.desk.audit()["verified"])
