import unittest

import test_fairness as existing


class OperationsTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    claim = existing.FairnessTest.claim
    tick = existing.FairnessTest.tick

    def test_actual_work_observation_and_new_meter_input(self):
        self.through("worker")
        self.submit("probe")
        self.tick(1)
        self.claim("probe-run")
        self.action("execution.ack", lease="probe-run", worker="node", certificate=1, at=2,
                    output={"format": "encoding", "units": 96})
        observed = self.action("operations.observe", observation="first", lease="probe-run")
        self.assertEqual((observed["elapsed"], observed["units"]), (1, 96))
        self.action("operations.reading", reading="r-one", worker="node", period=1, joules=3)
        base = self.action("operations.power-quote", quote="before", workers=["node"], start=1, stop=3, budget=5)
        self.assertIsNone(base["fits"])
        self.action("operations.reading", reading="r-two", worker="node", period=2, joules=3)
        fresh = self.action("operations.power-quote", quote="after", workers=["node"], start=1, stop=3, budget=5)
        self.assertEqual(fresh["observed"], 6)
        self.assertFalse(fresh["fits"])
        self.assertEqual(self.action("operations.read-observation", observation="first"), observed)
        self.assertTrue(self.desk.audit()["verified"])
