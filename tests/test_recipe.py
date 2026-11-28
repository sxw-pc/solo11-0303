import unittest

import test_fairness as existing


class RecipeTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    claim = existing.FairnessTest.claim
    tick = existing.FairnessTest.tick

    def test_stage_can_only_use_completed_prerequisite(self):
        self.through("worker")
        stage = {"requires": [], "capability": "encode", "work": 1, "resources": existing.vector()}
        self.action("recipe.define", recipe="draft", stages={"aaa-render": {**stage, "requires": ["z-prepare"]}, "z-prepare": stage})
        self.action("recipe.run", recipe="draft", stage="z-prepare", job="input", inputs={}, pool="studio", tenant="live", at=0)
        self.tick(1)
        self.claim("prepare")
        self.action("execution.ack", lease="prepare", worker="node", certificate=1, at=2, output={"shape": "wide"})
        parent = self.action("recipe.collect", job="input")
        admitted = self.action("recipe.run", recipe="draft", stage="aaa-render", job="output", inputs={"z-prepare": "input"},
                               pool="studio", tenant="live", at=2)
        self.assertEqual(admitted["inputs"]["z-prepare"]["checksum"], parent["checksum"])
        self.tick(3)
        self.claim("render")
        self.action("execution.ack", lease="render", worker="node", certificate=1, at=4, output={"frame": "draft"})
        child = self.action("recipe.collect", job="output")
        self.assertEqual(self.action("recipe.read", job="input"), parent)
        self.assertNotEqual(child["checksum"], parent["checksum"])
        self.assertTrue(self.desk.audit()["verified"])
