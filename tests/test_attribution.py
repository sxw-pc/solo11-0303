"""Acceptance for the clock-mapping attribution review (task brief 4229).

The measured scenario:

* the old job occupies pool ticks [4, 8) and the new job [8, 12) (lease
  ``started`` to settlement ``stop`` on the same worker machine);
* the sub-meter posts a 3-unit increment on its local interval [7, 8) and a
  5-unit increment on [8, 9);
* the one machine can only be offset by 0 or +1 against the pool clock.
  Offset 0 puts 3 on the old job and 5 on the new job; offset +1 puts both
  increments on the new job;
* with only that evidence the review may sign the new job for the certain 5
  units and must retain the 3 units as an unassigned share (it must never
  claim the old job definitely owns 3);
* a later trusted sync point on the same meter pins offset 0, after which an
  independent complete slip appends old=3 / new=5; the original power quote and
  the conservative slip remain readable by their original numbers and every
  receipt replays through Desk.audit.
"""
import unittest

import test_fairness as existing
from fairpool.cli import MODULES
from fairpool.store import Desk
from fairpool.operations import evaluate_sample


def vector(cpu=4, ram=16, accelerator=1):
    return dict(cpu=cpu, ram=ram, accelerator=accelerator)


class AttributionScenarioTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    tick = existing.FairnessTest.tick
    claim = existing.FairnessTest.claim

    SCENARIO_READINGS = ["meter-3", "meter-5"]

    def build_shift(self, with_tag=True):
        """Pool/lane/worker, the original price tag, and the two-job shift."""
        self.through("worker")
        old_tag = None
        if with_tag:
            # 1. An already confirmed reading and its original power price tag.
            self.action("operations.reading", reading="tag-reading", worker="node",
                        period=0, joules=2)
            old_tag = self.action("operations.power-quote", quote="price-tag-0",
                                  workers=["node"], start=0, stop=1, budget=10)
            self.assertEqual(old_tag["observed"], 2)
            self.assertTrue(old_tag["fits"])

        # 2. The old job actually occupies [4, 8).
        self.submit("old-job", tenant="live", capability="encode",
                    shape=vector(), work=4, priority=0, at=0)
        self.tick(4)
        old_lease = self.claim("old-lease", span=4)
        self.assertEqual((old_lease["job"], old_lease["expires"]), ("old-job", 8))
        self.action("execution.ack", lease="old-lease", worker="node", certificate=1,
                     at=8, output={"format": "encoding", "units": 4})

        # 3. The new job actually occupies [8, 12).
        self.submit("new-job", tenant="live", capability="encode",
                     shape=vector(), work=4, priority=0, at=0)
        self.tick(8)
        new_lease = self.claim("new-lease", span=4)
        self.assertEqual((new_lease["job"], new_lease["expires"]), ("new-job", 12))
        self.action("execution.ack", lease="new-lease", worker="node", certificate=1,
                     at=12, output={"format": "encoding", "units": 4})

        # 4. The delayed sub-meter samples, labelled on its own local ticks.
        self.action("operations.reading", reading="meter-3", worker="node",
                    period=7, joules=3)
        self.action("operations.reading", reading="meter-5", worker="node",
                    period=8, joules=5)
        return old_tag

    def test_conservative_slip_signs_only_invariant_share(self):
        old_tag = self.build_shift()

        # The delayed sync observation only bounds the machine offset to {0,+1}.
        self.action("operations.sync", sync="sync-delayed", worker="node",
                    local=7, pool=8, offsets=[0, 1], trusted=False)

        slip = self.action("operations.attribution", attribution="slip-conservative",
                           worker="node", offsets=[0, 1], syncs=["sync-delayed"],
                           readings=self.SCENARIO_READINGS, quote="price-tag-0")

        # Policy and global mapping set.
        self.assertEqual(slip["issuance"], "conservative")
        self.assertFalse(slip["complete"])
        self.assertEqual(slip["mappings"], [0, 1])
        self.assertEqual(slip["syncs"], ["sync-delayed"])

        # The certain formal totals: new gets exactly the invariant 5; the old
        # job is never formally signed the ambiguous 3.
        self.assertEqual(slip["attributed"], {"new-job": 5})
        self.assertEqual(slip["certified"], {"new-job": 5})
        self.assertEqual(slip["unassigned"], 3)
        self.assertEqual(slip["unallocated"], 3)
        self.assertEqual(slip["reconciliation"],
                         {"total": 8, "attributed": 5, "unassigned": 3, "balanced": True})

        by_reading = {line["reading"]: line for line in slip["lines"]}
        three = by_reading["meter-3"]
        five = by_reading["meter-5"]

        # The 3-unit increment is genuinely ambiguous across the one global set.
        self.assertFalse(three["certain"])
        self.assertIsNone(three["job"])
        self.assertEqual(set(three["candidates"]), {"old-job", "new-job"})
        self.assertEqual({a["offset"]: a["job"] for a in three["alignments"]},
                         {0: "old-job", 1: "new-job"})
        self.assertEqual({a["offset"]: a["segment"] for a in three["alignments"]},
                         {0: [4, 8], 1: [8, 12]})

        # The 5-unit increment stays on the new job under every alignment.
        self.assertTrue(five["certain"])
        self.assertEqual(five["job"], "new-job")
        self.assertEqual(five["verdict"], "attributed")
        self.assertEqual({a["offset"]: a["job"] for a in five["alignments"]},
                         {0: "new-job", 1: "new-job"})

        by_job = {item["job"]: item for item in slip["by_job"]}
        self.assertEqual(by_job["new-job"]["attributed"], 5)
        self.assertGreaterEqual(by_job["new-job"]["attributed"], 5)
        self.assertEqual(by_job["old-job"]["attributed"], 0)
        self.assertEqual(by_job["old-job"]["candidate_joules"], 3)

        # The original price tag and the confirmed readings are reachable by
        # their original numbers while the new slip is on file.
        self.assertEqual(self.action("operations.read-quote", quote="price-tag-0"), old_tag)
        self.assertEqual(self.action("operations.read-reading", reading="tag-reading"),
                         {"reading": "tag-reading", "worker": "node", "period": 0, "joules": 2})
        self.assertEqual(self.action("operations.read-reading", reading="meter-3"),
                         {"reading": "meter-3", "worker": "node", "period": 7, "joules": 3})
        stored = self.action("operations.read-attribution", attribution="slip-conservative")
        self.assertEqual(stored, slip)
        self.assertTrue(self.desk.audit()["verified"])

    def test_trusted_same_meter_sync_allows_independent_complete_slip(self):
        old_tag = self.build_shift()
        self.action("operations.sync", sync="sync-delayed", worker="node",
                    local=7, pool=8, offsets=[0, 1], trusted=False)
        first = self.action("operations.attribution", attribution="slip-conservative",
                            worker="node", offsets=[0, 1], syncs=["sync-delayed"],
                            readings=self.SCENARIO_READINGS, quote="price-tag-0")
        self.assertEqual(first["attributed"], {"new-job": 5})
        self.assertEqual(first["unassigned"], 3)

        # A second, independently verified point on the SAME meter pins offset 0
        # and excludes +1.
        self.action("operations.sync", sync="sync-verified", worker="node",
                    local=8, pool=8, trusted=True)

        complete = self.action("operations.attribution", attribution="slip-complete",
                              worker="node", readings=self.SCENARIO_READINGS,
                              quote="price-tag-0", mode="complete")
        self.assertEqual(complete["issuance"], "complete")
        self.assertTrue(complete["complete"])
        self.assertEqual(complete["mappings"], [0])
        self.assertEqual(complete["verified_offset"], 0)
        self.assertEqual(complete["attributed"], {"old-job": 3, "new-job": 5})
        self.assertEqual(complete["unassigned"], 0)
        self.assertTrue(complete["fully_attributed"])
        self.assertEqual(
            {line["reading"]: line["job"] for line in complete["lines"] if line["certain"]},
            {"meter-3": "old-job", "meter-5": "new-job"})

        # The conservative conclusion and the original price tag are unchanged
        # and re-checkable by their original numbers.
        self.assertEqual(self.action("operations.read-attribution",
                                     attribution="slip-conservative"), first)
        self.assertEqual(self.action("operations.read-attribution",
                                     attribution="slip-complete"), complete)
        self.assertEqual(self.action("operations.read-quote", quote="price-tag-0"), old_tag)

        # Reopening the database keeps every numbered object verifiable.
        self.desk = Desk(self.path, MODULES)
        self.assertEqual(self.action("operations.read-quote", quote="price-tag-0"), old_tag)
        reopened_first = self.action("operations.read-attribution",
                                     attribution="slip-conservative")
        self.assertEqual(reopened_first["attributed"], {"new-job": 5})
        self.assertEqual(reopened_first["unassigned"], 3)
        reopened_complete = self.action("operations.read-attribution",
                                        attribution="slip-complete")
        self.assertEqual(reopened_complete["attributed"], {"old-job": 3, "new-job": 5})
        self.assertTrue(self.desk.audit()["verified"])

    def test_complete_mode_requires_verified_mapping(self):
        self.through("worker")
        self.action("operations.reading", reading="r", worker="node", period=7, joules=3)
        self.action("operations.attribution", failure="complete attribution requires a "
                    "verified sync fixing one clock mapping",
                    attribution="slip-forced", worker="node", offsets=[0, 1], mode="complete")

    def test_conflicting_verified_syncs_are_rejected(self):
        self.through("worker")
        self.action("operations.sync", sync="s-zero", worker="node",
                    local=0, pool=0, trusted=True)
        self.action("operations.sync", sync="s-one", worker="node",
                    local=0, pool=1, trusted=True)
        self.action("operations.attribution",
                    failure="conflicting verified clock mappings for worker",
                    attribution="slip-conflict", worker="node")
        # The rejected slip must not have been persisted.
        self.assertEqual(self.desk.inspect("operations")["attribution_slips"], [])
        self.assertTrue(self.desk.audit()["verified"])

    def test_command_aliases_and_alias_fields(self):
        self.build_shift()
        self.action("operations.sync-point", sync_id="sync-a", machine="node",
                    candidate_offsets=[0, 1], verified=False)
        slip = self.action("operations.review", slip_id="slip-alias", cabinet="node",
                           possible_offsets=[0, 1], readings=self.SCENARIO_READINGS)
        self.assertEqual(slip["attribution"], "slip-alias")
        self.assertEqual(slip["attributed"], {"new-job": 5})
        self.assertEqual(slip["unassigned"], 3)
        read_back = self.action("operations.read-slip", slip="slip-alias")
        self.assertEqual(read_back["attribution"], "slip-alias")
        self.assertTrue(self.desk.audit()["verified"])

    def test_default_scope_over_all_meter_samples_matches_brief(self):
        # No separate historical reading: the existing power-quote aggregates
        # the same two disputed increments over the local window [7, 9).
        self.build_shift(with_tag=False)
        tag = self.action("operations.power-quote", quote="quote-shift",
                          workers=["node"], start=7, stop=9, budget=100)
        self.assertEqual(tag["observed"], 8)
        self.assertEqual(tag["missing"], {})

        self.action("operations.sync", sync="sync-delay", worker="node",
                    offsets=[0, 1], trusted=False)
        slip = self.action("operations.attribution", attribution="slip-default",
                           worker="node", offsets=[0, 1], quote="quote-shift")
        # Default scope is every meter sample of the machine: exactly the two
        # brief increments, so the conservative numbers are the required ones.
        self.assertEqual([line["reading"] for line in slip["lines"]], ["meter-3", "meter-5"])
        self.assertEqual(slip["attributed"], {"new-job": 5})
        self.assertEqual(slip["unassigned"], 3)
        self.assertEqual(self.action("operations.read-quote", quote="quote-shift")["observed"], 8)
        self.assertTrue(self.desk.audit()["verified"])


class AlignmentMathTest(unittest.TestCase):
    segments = [{"lease": "old-lease", "job": "old", "start": 4, "stop": 8},
                {"lease": "new-lease", "job": "new", "start": 8, "stop": 12}]

    def test_brief_association_table(self):
        three = evaluate_sample({"reading": "m-3", "period": 7, "joules": 3}, [0, 1],
                               self.segments)
        five = evaluate_sample({"reading": "m-5", "period": 8, "joules": 5}, [0, 1],
                               self.segments)
        self.assertFalse(three["certain"])
        self.assertEqual(three["candidates"], ["old", "new"])
        self.assertEqual([a["job"] for a in three["alignments"]], ["old", "new"])
        self.assertTrue(five["certain"])
        self.assertEqual(five["job"], "new")
        self.assertEqual([a["job"] for a in five["alignments"]], ["new", "new"])

    def test_single_pinned_mapping_attributes_everything(self):
        three = evaluate_sample({"reading": "m-3", "period": 7, "joules": 3}, [0],
                               self.segments)
        five = evaluate_sample({"reading": "m-5", "period": 8, "joules": 5}, [0],
                               self.segments)
        self.assertTrue(three["certain"] and three["job"] == "old")
        self.assertTrue(five["certain"] and five["job"] == "new")


if __name__ == "__main__":
    unittest.main()
