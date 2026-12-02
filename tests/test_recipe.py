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


def stage(requires, capability="encode", work=1, **extra):
    return {"requires": requires, "capability": capability, "work": work,
            "resources": existing.vector(), **extra}


GRADE_ONE = {
    "prepare": stage([]),
    "branch-left": stage(["prepare"]),
    "branch-right": stage(["prepare"]),
    "final": stage(["branch-left", "branch-right"], capability="render"),
}

GRADE_TWO = {
    "prepare": stage([]),
    "grade-left": stage(["prepare"], **{"from": {"recipe": "grade", "stage": "branch-left"}}),
    "branch-right": stage(["prepare"]),
    "final": stage(["grade-left", "branch-right"], capability="render"),
}


class CrossRecipeTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    claim = existing.FairnessTest.claim
    tick = existing.FairnessTest.tick

    def finish(self, job, output, at, lease):
        self.tick(at)
        self.claim(lease)
        self.action("execution.ack", lease=lease, worker="node", certificate=1, at=at + 1, output=output)

    def build_film(self, prefix, film, at):
        """Run the full grade-one graph for one film and collect every stage."""
        jobs = {name: f"{prefix}-{name}" for name in ("pre", "left", "right", "final")}
        self.action("recipe.run", recipe="grade", stage="prepare", job=jobs["pre"], inputs={},
                    pool="studio", tenant="live", at=at)
        self.finish(jobs["pre"], {"film": film}, at, f"{prefix}-lease-pre")
        receipts = {"pre": self.action("recipe.collect", job=jobs["pre"])}
        self.action("recipe.run", recipe="grade", stage="branch-left", job=jobs["left"],
                    inputs={"prepare": jobs["pre"]}, pool="studio", tenant="live", at=at)
        self.action("recipe.run", recipe="grade", stage="branch-right", job=jobs["right"],
                    inputs={"prepare": jobs["pre"]}, pool="studio", tenant="live", at=at)
        self.finish(jobs["left"], {"film": film, "side": "left"}, at + 2, f"{prefix}-lease-left")
        self.finish(jobs["right"], {"film": film, "side": "right"}, at + 4, f"{prefix}-lease-right")
        receipts["left"] = self.action("recipe.collect", job=jobs["left"])
        receipts["right"] = self.action("recipe.collect", job=jobs["right"])
        self.action("recipe.run", recipe="grade", stage="final", job=jobs["final"],
                    inputs={"branch-left": jobs["left"], "branch-right": jobs["right"]},
                    pool="studio", tenant="live", at=at + 6)
        self.finish(jobs["final"], {"film": film, "frame": "done"}, at + 6, f"{prefix}-lease-final")
        receipts["final"] = self.action("recipe.collect", job=jobs["final"])
        return at + 8, receipts, jobs

    def two_films(self):
        self.through("worker")
        self.action("recipe.define", recipe="grade", stages=GRADE_ONE)
        at, first, first_jobs = self.build_film("a", "one", 0)
        at, second, second_jobs = self.build_film("b", "two", at)
        return first, first_jobs, second, second_jobs

    def test_define_validates_inherit_contract_and_origin(self):
        self.through("worker")
        self.action("recipe.define", recipe="grade", stages=GRADE_ONE)
        self.action("recipe.define", recipe="bad-origin-stage", failure="unknown adoption origin stage",
                    contract="inherit",
                    stages={"prepare": stage([]),
                            "grade-left": stage(["prepare"], **{"from": {"recipe": "grade", "stage": "missing"}})})
        self.action("recipe.define", recipe="bad-origin-recipe", failure="unknown adoption origin recipe",
                    contract="inherit",
                    stages={"prepare": stage([]),
                            "grade-left": stage(["prepare"], **{"from": {"recipe": "ghost", "stage": "prepare"}})})
        self.action("recipe.define", recipe="self-origin", failure="recipe cannot adopt from itself",
                    contract="inherit",
                    stages={"prepare": stage([], **{"from": {"recipe": "self-origin", "stage": "prepare"}})})
        self.action("recipe.define", recipe="fresh-origin", failure="adoption origin requires inherit contract",
                    stages={"prepare": stage([], **{"from": {"recipe": "grade", "stage": "prepare"}})})
        self.action("recipe.define", recipe="odd-contract", failure="unknown stage contract",
                    stages={"prepare": stage([], contract="maybe")})
        self.action("recipe.define", recipe="grade-fresh", stages=GRADE_ONE)
        defined = self.action("recipe.define", recipe="grade-v2", contract="inherit", stages=GRADE_TWO)
        self.assertEqual(defined["contract"], "inherit")

    def test_same_source_adoption_opens_merge_with_real_provenance(self):
        first, jobs, _, _ = self.two_films()
        self.action("recipe.define", recipe="grade-v2", contract="inherit", stages=GRADE_TWO)
        # First adoption reuses the preprocessing result; the renamed branch keeps its declared origin.
        self.action("recipe.adopt", recipe="grade-v2", stage="prepare", job=jobs["pre"])
        self.action("recipe.adopt", recipe="grade-v2", stage="grade-left", job=jobs["left"])
        self.action("recipe.adopt", recipe="grade-v2", stage="branch-right", job=jobs["right"])
        adopted = self.desk.inspect("recipe")["stage_adoptions"]
        self.assertEqual([(row["recipe"], row["stage"], row["source_recipe"], row["source_stage"]) for row in adopted],
                         [("grade-v2", "branch-right", "grade", "branch-right"),
                          ("grade-v2", "grade-left", "grade", "branch-left"),
                          ("grade-v2", "prepare", "grade", "prepare")])
        # The transformed stages are never booked as native runs of the new recipe.
        self.assertEqual({row["stage"] for row in self.desk.inspect("recipe")["stage_runs"] if row["recipe"] == "grade-v2"},
                         set())
        # Verified-equivalent finished steps let the merge open without re-running either branch.
        self.action("recipe.run", recipe="grade-v2", stage="final", job="v2-final",
                    inputs={"grade-left": jobs["left"], "branch-right": jobs["right"]},
                    pool="studio", tenant="live", at=16)
        self.finish("v2-final", {"frame": "v2"}, 16, "v2-lease-final")
        merged = self.action("recipe.collect", job="v2-final")
        self.assertEqual(merged["inputs"]["grade-left"],
                         {"job": jobs["left"], "checksum": first["left"]["checksum"],
                          "recipe": "grade", "stage": "branch-left"})
        self.assertEqual(merged["inputs"]["branch-right"]["recipe"], "grade")
        # Reopen the pool: the first downstream still reads the source it actually adopted.
        self.desk = existing.Desk(self.path, existing.MODULES)
        reopened = self.action("recipe.read", job="v2-final")
        self.assertEqual(reopened["inputs"]["grade-left"]["job"], jobs["left"])
        self.assertEqual(reopened["inputs"]["grade-left"]["stage"], "branch-left")
        self.assertEqual(self.action("recipe.read", job=jobs["pre"])["stage"], "prepare")
        # A third, legally registered recipe re-rules the same original source.
        self.action("recipe.define", recipe="grade-v3", contract="inherit", stages=GRADE_TWO)
        ruling = self.action("recipe.adopt", recipe="grade-v3", stage="prepare", job=jobs["pre"])
        self.assertEqual(ruling["source"], {"recipe": "grade", "stage": "prepare"})
        self.action("recipe.adopt", recipe="grade-v2", stage="prepare", failure="stage already adopted",
                    job=jobs["pre"])
        self.assertTrue(self.desk.audit()["verified"])

    def test_different_films_conflict_at_confluence(self):
        first, first_jobs, second, second_jobs = self.two_films()
        # Each old set is independently usable up to its own merge.
        self.assertEqual(first["final"]["output"], {"film": "one", "frame": "done"})
        self.assertEqual(second["final"]["output"], {"film": "two", "frame": "done"})
        # The original recipe also refuses to splice two separately valid receipts into a new graph.
        self.action("recipe.run", recipe="grade", stage="final", job="spliced",
                    inputs={"branch-left": first_jobs["left"], "branch-right": second_jobs["right"]},
                    pool="studio", tenant="live", at=16,
                    failure=f"conflicting inputs for grade/prepare: {first_jobs['pre']} vs {second_jobs['pre']}")
        self.action("recipe.define", recipe="grade-v2", contract="inherit", stages=GRADE_TWO)
        self.action("recipe.adopt", recipe="grade-v2", stage="prepare", job=first_jobs["pre"])
        self.action("recipe.adopt", recipe="grade-v2", stage="grade-left", job=first_jobs["left"])
        self.action("recipe.adopt", recipe="grade-v2", stage="branch-right", job=second_jobs["right"])
        self.action("recipe.run", recipe="grade-v2", stage="final", job="v2-merge",
                    inputs={"grade-left": first_jobs["left"], "branch-right": second_jobs["right"]},
                    pool="studio", tenant="live", at=16,
                    failure=f"conflicting inputs for grade/prepare: {first_jobs['pre']} vs {second_jobs['pre']}")
        # No splice job was admitted, and the merge stage has no native run booked.
        self.assertEqual(self.desk.inspect("admission")["jobs"] and
                         [row["id"] for row in self.desk.inspect("admission")["jobs"] if row["id"] == "v2-merge"], [])
        self.assertTrue(self.desk.audit()["verified"])

    def test_adopt_checks_origin_equivalence_and_identity(self):
        first, jobs, _, _ = self.two_films()
        self.action("recipe.define", recipe="grade-v2", contract="inherit", stages=GRADE_TWO)
        self.action("recipe.adopt", recipe="grade-v2", stage="grade-left", failure="adoption source does not match declared origin",
                    job=jobs["right"])
        self.action("recipe.adopt", recipe="grade-v2", stage="prepare", failure="unknown or unavailable record",
                    job="never-run")
        self.action("recipe.adopt", recipe="grade-v2", stage="prepare", failure="adoption source does not match declared origin",
                    job=jobs["left"])
        self.action("recipe.define", recipe="grade-fresh", stages=GRADE_ONE)
        self.action("recipe.adopt", recipe="grade-fresh", stage="prepare", failure="stage contract requires a fresh run",
                    job=jobs["pre"])
        shifted = {"prepare": stage([]),
                   "shifted": stage(["prepare"], work=5, **{"from": {"recipe": "grade", "stage": "branch-left"}})}
        self.action("recipe.define", recipe="grade-shift", contract="inherit", stages=shifted)
        self.action("recipe.adopt", recipe="grade-shift", stage="shifted", failure="stage definitions are not equivalent",
                    job=jobs["left"])
        reworked = {"prepare": stage([]),
                    "reworked": stage(["prepare"], capability="render",
                                      **{"from": {"recipe": "grade", "stage": "branch-left"}})}
        self.action("recipe.define", recipe="grade-rework", contract="inherit", stages=reworked)
        self.action("recipe.adopt", recipe="grade-rework", stage="reworked", failure="stage definitions are not equivalent",
                    job=jobs["left"])
        # A native run blocks later adoption of the same stage.
        self.action("recipe.run", recipe="grade-fresh", stage="prepare", job="fresh-pre", inputs={},
                    pool="studio", tenant="live", at=16)
        self.finish("fresh-pre", {"film": "fresh"}, 16, "fresh-lease-pre")
        self.action("recipe.collect", job="fresh-pre")
        self.action("recipe.adopt", recipe="grade-fresh", stage="prepare", failure="stage already ran in this recipe",
                    job=jobs["pre"])

    def test_fresh_contract_waits_for_its_own_upstream(self):
        first, jobs, _, _ = self.two_films()
        self.action("recipe.define", recipe="grade-fresh", stages=GRADE_ONE)
        self.action("recipe.adopt", recipe="grade-fresh", stage="prepare", failure="stage contract requires a fresh run",
                    job=jobs["pre"])
        # Old evidence cannot satisfy a fresh-recipe stage whose own upstream has not finished.
        self.action("recipe.run", recipe="grade-fresh", stage="final", job="early-final",
                    inputs={"branch-left": jobs["left"], "branch-right": jobs["right"]},
                    pool="studio", tenant="live", at=16, failure="stage input is not an adopted completion")
        self.action("recipe.run", recipe="grade-fresh", stage="prepare", job="fresh-pre", inputs={},
                    pool="studio", tenant="live", at=16)
        self.finish("fresh-pre", {"film": "fresh"}, 16, "fresh-lease-pre")
        self.action("recipe.collect", job="fresh-pre")
        for side, stage_name in (("left", "branch-left"), ("right", "branch-right")):
            self.action("recipe.run", recipe="grade-fresh", stage=stage_name, job=f"fresh-{side}",
                        inputs={"prepare": "fresh-pre"}, pool="studio", tenant="live", at=18)
        self.finish("fresh-left", {"side": "left"}, 18, "fresh-lease-left")
        self.finish("fresh-right", {"side": "right"}, 20, "fresh-lease-right")
        self.action("recipe.collect", job="fresh-left")
        self.action("recipe.collect", job="fresh-right")
        self.action("recipe.run", recipe="grade-fresh", stage="final", job="fresh-final",
                    inputs={"branch-left": "fresh-left", "branch-right": "fresh-right"},
                    pool="studio", tenant="live", at=22)
        self.finish("fresh-final", {"frame": "fresh"}, 22, "fresh-lease-final")
        final = self.action("recipe.collect", job="fresh-final")
        self.assertEqual({entry["recipe"] for entry in final["inputs"].values()}, {"grade-fresh"})
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
