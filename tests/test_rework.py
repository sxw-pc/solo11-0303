"""Acceptance for the rework delivery loop in fairpool.composite.

Encodes the measured scenario from the task brief:

* historical strip [12, 2] with old top recipe cell0 (top 16, coverage 8)
  and cell1 (top 2, coverage 16);
* cell0 reconciles to bottom shades {8, 9}; a top-12 cut is provably 10 for
  either bottom, while a top-11 revision without the plate stays pending
  {9, 10};
* route A signs delivery L (cell0 = 10), registers the top-11 errata, accepts
  the supplementary bottom job B ([8, 10]) through execution ack, reopens the
  database and reads L back with pixel 10 and its basis intact, then releases
  cell1 = 10 only from job B and the recomputed old strip [12, 2];
* a same-coloured plate from another job is rejected;
* route B only previews, sends the same revision, waits for real B and issues
  one whole-strip receipt [9, 10];
* delivered / preview-only / awaiting-render states are distinguishable and
  every receipt replays through Desk.audit.
"""
import unittest

import test_fairness as existing
from fairpool.cli import MODULES
from fairpool.store import Desk
from fairpool.composite import analyze_cut, compose_cell, recheck_cell


HISTORY = [12, 2]
RECIPE = [{"top": 16, "coverage": 8}, {"top": 2, "coverage": 16}]
INITIAL_DIRECTIVE = [{"cell": 0, "top": 12}, {"cell": 1, "remove": True}]
REVISION = {"revision": "R1", "order": "WO",
            "changes": [{"cell": 0, "top": 11}],
            "reason": "top shade reduced from twelve to eleven", "at": 9}
B_PIXELS = [8, 10]


class ReworkMathTest(unittest.TestCase):
    def test_floor_blend_and_candidate_vectors(self):
        # The starting-point layer formula, floor division by 16.
        self.assertEqual(compose_cell(16, 8, 8), 12)
        self.assertEqual(compose_cell(16, 8, 9), 12)
        self.assertEqual(compose_cell(2, 16, 10), 2)  # opaque old top
        self.assertEqual(compose_cell(12, 8, 8), 10)
        self.assertEqual(compose_cell(12, 8, 9), 10)
        self.assertEqual(compose_cell(11, 8, 8), 9)
        self.assertEqual(compose_cell(11, 8, 9), 10)
        # Historical reconciliation of the first cell: only bottoms 8 and 9.
        self.assertEqual(recheck_cell(12, 16, 8), [8, 9])
        # Top-12 cut: both admissible bottoms sign to ten.
        cut12 = analyze_cut(12, 16, 8, 12)
        self.assertEqual(cut12["status"], "determinate")
        self.assertTrue(cut12["provable"])
        self.assertEqual(cut12["outputs"], [10])
        self.assertEqual([item["pixel"] for item in cut12["candidates"]], [10, 10])
        # Top-11 revision with no bottom plate: pending nine or ten.
        cut11 = analyze_cut(12, 16, 8, 11)
        self.assertEqual(cut11["status"], "pending")
        self.assertFalse(cut11["provable"])
        self.assertEqual(cut11["outputs"], [9, 10])
        self.assertIsNone(cut11["pixel"])


class ReworkDeliveryTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    tick = existing.FairnessTest.tick
    claim = existing.FairnessTest.claim

    def render_bottom(self, job, pixels=B_PIXELS, alpha=(16, 16), round_at=4):
        """Submit a render job, claim one slice and acknowledge real pixels."""
        self.submit(job, capability="render", work=1, at=0)
        self.tick(round_at)
        lease = f"lease-{job}"
        self.claim(lease, span=1)
        return self.action("execution.ack", lease=lease, worker="node", certificate=1,
                           at=round_at + 1,
                           output={"pixels": list(pixels), "alpha": list(alpha)})

    def register_commission(self):
        return self.action("composite.register_order", order="WO", history=HISTORY,
                           recipe=RECIPE, directive=INITIAL_DIRECTIVE,
                           render_job="B", boundaries=["cut", "whole"],
                           operator="duty-officer", at=1)

    def submit_raw(self, command_id, op, **args):
        return self.desk.submit(dict(id=command_id, op=op, args=args))

    def test_route_a_early_cut_l_revision_b_restart_and_supplement(self):
        self.through("worker")

        # --- Measured review before any order exists: pure reconciliation ---
        review = self.action("composite.recheck", history=12, top=16, coverage=8)
        self.assertEqual(review["bottoms"], [8, 9])
        cut12 = self.action("composite.cut", history=12, old_top=16, coverage=8, top=12)
        self.assertEqual((cut12["status"], cut12["pixels"]), ("determinate", [10]))
        cut11 = self.action("composite.cut", history=12, old_top=16, coverage=8, top=11)
        self.assertEqual((cut11["status"], cut11["outputs"]), ("pending", [9, 10]))

        # --- Open the commission with the acceptance initial instruction ---
        registered = self.register_commission()
        self.assertEqual(registered["directive"][0]["top"], 12)
        self.assertTrue(registered["directive"][1]["removed"])
        self.action("composite.elect_boundary", order="WO", boundary="cut",
                    operator="duty-officer", at=2)

        # --- Sign the provable cut delivery L for the first cell = 10 ------
        L = self.action("composite.deliver", delivery="L", order="WO", cells=[0],
                        kind="cut", boundary="cut", operator="duty-officer", at=8)
        self.assertEqual(L["pixels"], [10])
        self.assertEqual(L["version"], 0)
        self.assertEqual(L["basis"]["directive"][0]["top"], 12)
        self.assertEqual(L["basis"]["cells"][0]["bottom_candidates"], [8, 9])
        self.assertEqual(L["basis"]["cells"][0]["output_candidates"], [10])
        self.assertTrue(L["checksum"])

        # Read L back by number immediately.
        L_read = self.action("composite.read_delivery", delivery="L")
        self.assertEqual(L_read["pixels"], [10])
        self.assertTrue(L_read["checksum_valid"])
        self.assertTrue(L_read["basis_valid"])
        self.assertEqual(L_read["basis"]["cells"][0]["bottom_candidates"], [8, 9])

        # --- Legally register the errata lowering the top to eleven -------
        revision = self.action("composite.revise", **REVISION)
        self.assertEqual(revision["seq"], 1)
        self.assertEqual(revision["directive"][0]["top"], 11)
        # L already exists: the revision reaches only the undelivered scope.
        self.assertEqual(revision["effects"][0]["effect"], "already_delivered")
        self.assertEqual(revision["effects"][0]["delivery"]["delivery"], "L")

        # Mid-flow tracking: cell0 delivered (locked to 10), cell1 still
        # awaits the supplementary render; the revised math shows {9, 10}.
        mid = self.action("composite.order_status", order="WO")
        self.assertEqual(mid["customer_strip"], [10, None])
        self.assertEqual([cell["phase"] for cell in mid["cells"]],
                         ["delivered", "pending_render"])
        self.assertEqual(mid["cells"][0]["output_candidates"], [9, 10])
        self.assertEqual(mid["cells"][0]["delivery"]["pixel"], 10)
        self.assertEqual(mid["pending_render_cells"], [1])

        # --- Farm: real supplementary bottom B, and a same-colour decoy ----
        self.render_bottom("B", round_at=4)
        self.render_bottom("twin", pixels=[8, 10], round_at=6)

        # --- Close the process and reopen the same database ---------------
        self.desk = Desk(self.path, MODULES)

        # Read L back by number after restart: pixel ten and basis stand.
        L_after = self.action("composite.read_delivery", delivery="L")
        self.assertEqual(L_after["pixels"], [10])
        self.assertTrue(L_after["checksum_valid"])
        self.assertTrue(L_after["basis_valid"])
        self.assertEqual(L_after["version"], 0)
        self.assertEqual(L_after["basis"]["directive"][0]["top"], 12)
        basis_cell = L_after["basis"]["cells"][0]
        self.assertEqual(basis_cell["pixel"], 10)
        for bottom in basis_cell["bottom_candidates"]:
            self.assertEqual((12 * 8 + bottom * 8) // 16, 10)

        # A same-coloured plate from another job must be rejected.
        foreign = self.submit_raw(
            "decoy-release", "composite.release",
            delivery="S-BAD", order="WO", cell=1, bottom_job="twin", at=10)
        self.assertEqual(foreign["status"], "rejected", foreign)
        self.assertIn("registered supplementary render", foreign["reason"])

        # --- Open cell 2 with the opaque top removed; release from B -----
        supplement = self.action("composite.release", delivery="S2", order="WO",
                                cell=1, bottom_job="B", operator="duty-officer", at=11)
        self.assertEqual(supplement["pixels"], [10])
        bottom_basis = supplement["basis"]["bottom"]
        self.assertEqual(bottom_basis["job"], "B")
        self.assertEqual(bottom_basis["pixels"], [8, 10])
        self.assertEqual(bottom_basis["alpha"], [16, 16])
        self.assertEqual(bottom_basis["recomputed_history"], [12, 2])
        self.assertEqual(supplement["basis"]["cells"][0]["directive_coverage"], 0)

        S2_read = self.action("composite.read_delivery", delivery="S2")
        self.assertEqual(S2_read["pixels"], [10])
        self.assertTrue(S2_read["basis_valid"])

        # L is untouched by the later revision and supplement.
        self.assertEqual(self.action("composite.read_delivery", delivery="L")["pixels"], [10])

        # --- Order-level customer result is still [10, 10] -----------------
        final = self.action("composite.order_status", order="WO")
        self.assertEqual(final["customer_strip"], [10, 10])
        self.assertEqual(final["customer_result"], [10, 10])
        self.assertEqual([cell["phase"] for cell in final["cells"]],
                         ["delivered", "delivered"])
        self.assertEqual([d["delivery"] for d in final["deliveries"]], ["L", "S2"])
        self.assertEqual(final["bound_bottom"]["job"], "B")
        self.assertEqual(final["bound_bottom"]["recomputed_history"], [12, 2])
        self.assertTrue(self.desk.audit()["verified"])

    def test_route_b_preview_only_then_one_whole_receipt_9_10(self):
        self.through("worker")
        self.register_commission()

        # Officer previews the initial top-12 cut but never issues.
        preview_cut = self.action("composite.preview", preview="PV-cut", order="WO")
        cell0 = preview_cut["evaluation"]["cells"][0]
        self.assertEqual(cell0["status"], "determinate")
        self.assertEqual(cell0["pixel"], 10)
        self.assertEqual(preview_cut["evaluation"]["cells"][1]["status"], "pending")

        # The duty officer chooses the wait-for-all whole-strip boundary.
        self.action("composite.elect_boundary", order="WO", boundary="whole",
                    operator="duty-officer", at=2)

        # Both routes send the very same top-11 revision order.
        revision = self.action("composite.revise", **REVISION)
        self.assertEqual(revision["seq"], 1)
        self.assertEqual(revision["effects"][0]["effect"], "applied_to_undelivered")

        # After the revision, still without B: pending nine or ten.
        preview_rev = self.action("composite.preview", preview="PV-rev", order="WO")
        rev_cell0 = preview_rev["evaluation"]["cells"][0]
        self.assertEqual(rev_cell0["status"], "pending")
        self.assertEqual(rev_cell0["output_candidates"], [9, 10])

        # State distinguishes preview-only from delivered and pending render.
        waiting = self.action("composite.order_status", order="WO")
        self.assertEqual(waiting["customer_strip"], [None, None])
        self.assertEqual(waiting["preview_only_cells"], [0, 1])
        self.assertEqual(waiting["pending_render_cells"], [0, 1])
        self.assertEqual([cell["phase"] for cell in waiting["cells"]],
                         ["preview_only", "preview_only"])
        self.assertEqual([p["preview"] for p in waiting["previews"]], ["PV-cut", "PV-rev"])

        # Real B completes on the farm; the foreign same-colour job exists too.
        self.render_bottom("B", round_at=4)
        self.render_bottom("twin", pixels=[8, 10], round_at=6)

        foreign = self.submit_raw(
            "decoy-whole", "composite.deliver",
            delivery="W-BAD", order="WO", kind="whole", bottom_job="twin", at=10)
        self.assertEqual(foreign["status"], "rejected", foreign)
        self.assertIn("registered supplementary render", foreign["reason"])

        # Restart with the same database before the final customer receipt.
        self.desk = Desk(self.path, MODULES)

        # One whole-strip receipt under the revised directive gives [9, 10].
        whole = self.action("composite.deliver", delivery="W", order="WO", kind="whole",
                            boundary="whole", bottom_job="B", operator="duty-officer", at=12)
        self.assertEqual(whole["pixels"], [9, 10])
        self.assertEqual(whole["version"], 1)
        self.assertEqual(whole["directive"][0]["top"], 11)
        self.assertEqual(whole["basis"]["bottom"]["pixels"], [8, 10])
        self.assertEqual(whole["basis"]["bottom"]["recomputed_history"], [12, 2])

        whole_read = self.action("composite.read_delivery", delivery="W")
        self.assertEqual(whole_read["pixels"], [9, 10])
        self.assertTrue(whole_read["basis_valid"])

        final = self.action("composite.order_status", order="WO")
        self.assertEqual(final["customer_result"], [9, 10])
        self.assertEqual([cell["phase"] for cell in final["cells"]],
                         ["delivered", "delivered"])
        self.assertEqual(final["chosen_boundary"]["boundary"], "whole")
        self.assertEqual([d["delivery"] for d in final["deliveries"]], ["W"])
        self.assertEqual([r["revision"] for r in final["revisions"]], ["R1"])
        self.assertTrue(self.desk.audit()["verified"])

    def test_restart_keeps_revision_and_preview_history(self):
        self.through("worker")
        self.register_commission()
        self.action("composite.preview", preview="PV1", order="WO")
        revision_envelope = dict(id="revise-R1-cmd", op="composite.revise", args=dict(REVISION))
        first = self.desk.submit(revision_envelope)
        self.assertEqual(first["status"], "accepted", first)
        self.desk = Desk(self.path, MODULES)
        status = self.action("composite.order_status", order="WO")
        self.assertEqual(status["current_version"], 1)
        self.assertEqual(status["revisions"][0]["revision"], "R1")
        self.assertEqual([p["preview"] for p in status["previews"]], ["PV1"])
        # The same receipt envelope is safely idempotent after reopen.
        retry = self.desk.submit(dict(revision_envelope))
        self.assertEqual(retry, first)
        # A new command receipt reusing the business revision id is rejected.
        dup = self.submit_raw("revise-dup", "composite.revise", **REVISION)
        self.assertEqual(dup["status"], "rejected")
        self.assertIn("revision already registered", dup["reason"])
        self.assertTrue(self.desk.audit()["verified"])


    def test_alternative_argument_shapes_and_command_aliases(self):
        self.through("worker")
        # Parallel top/alpha arrays (the farm layer payload shape) and the
        # `rework` registration alias must parse exactly like the canonical
        # recipe list.
        registered = self.action(
            "composite.rework", order="WO2", history=[12, 2],
            top=[16, 2], alpha=[8, 16],
            directive=[{"cell": 0, "top": 12}, {"cell": 1, "remove": True}],
            render_job="B2", boundaries=["cut", "whole"])
        self.assertEqual(registered["recipe"], RECIPE)
        # `verify` alias on the pure reconciliation command.
        self.assertEqual(
            self.action("composite.verify", history=12, top=16, coverage=8)["bottoms"], [8, 9])
        # `sign` alias issues the provable cut; `delivery` alias reads it back.
        L = self.action("composite.sign", delivery="L2", order="WO2", cells=[0],
                        kind="cut")
        self.assertEqual(L["pixels"], [10])
        self.assertEqual(self.action("composite.delivery", delivery="L2")["pixels"], [10])
        # `erratum` alias with the flat cell/top convenience shape.
        rev = self.action("composite.erratum", revision="R2", order="WO2",
                           cell=0, top=11, reason="alias revision", at=9)
        self.assertEqual(rev["seq"], 1)
        self.assertEqual(rev["directive"][0]["top"], 11)
        # Real supplementary render B2 and the `supplement` release alias.
        self.render_bottom("B2", round_at=4)
        S = self.action("composite.supplement", delivery="S3", order="WO2",
                        cell=1, bottom_job="B2")
        self.assertEqual(S["pixels"], [10])
        self.assertEqual(S["basis"]["bottom"]["recomputed_history"], [12, 2])
        # `track` alias for the aggregated order view.
        status = self.action("composite.track", order="WO2")
        self.assertEqual(status["customer_result"], [10, 10])
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
