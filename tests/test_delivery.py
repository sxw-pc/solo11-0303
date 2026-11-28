import unittest

import test_fairness as existing


class DeliveryTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    claim = existing.FairnessTest.claim
    tick = existing.FairnessTest.tick

    def test_real_outputs_pack_and_copy(self):
        self.through("worker")
        for index, first in enumerate((0, 2), 1):
            job = f"piece-{index}"
            lease = f"attempt-{index}"
            self.submit(job)
            self.tick(index * 2)
            self.claim(lease)
            self.action("execution.ack", lease=lease, worker="node", certificate=1, at=index * 2 + 1,
                        output={"stream": "clip", "start": first, "stop": first+2, "samples": ["a", "b"]})
            self.action("delivery.publish", fragment=job, job=job)
        self.action("delivery.mirror", mirror="uptown", capacity=2)
        self.action("delivery.copy", mirror="uptown", fragment="piece-1")
        self.action("delivery.copy", "mirror capacity exhausted", mirror="uptown", fragment="piece-2")
        self.action("delivery.pack", "fragments must form a contiguous stream", bundle="backwards", stream="clip",
                    start=0, stop=4, fragments=["piece-2", "piece-1"])
        packed = self.action("delivery.pack", bundle="first", stream="clip", start=0, stop=4,
                             fragments=["piece-1", "piece-2"])
        self.action("delivery.mirror", mirror="backup", capacity=2)
        self.action("delivery.copy", mirror="backup", fragment="piece-2")
        frozen = self.action("delivery.read-bundle", bundle="first")
        self.assertEqual(frozen["checksum"], packed["checksum"])
        self.assertEqual([row["job"] for row in frozen["manifest"]], ["piece-1", "piece-2"])
        self.assertTrue(self.desk.audit()["verified"])
