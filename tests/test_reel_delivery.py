"""Regression tests for signed reel formation, seam validation and sampling.

The scenario below is the delivery brief: three really acknowledged strips
A=[6,8], B=[8,8], C=[8,10] against target [8,8] with tolerance 1 and one
whole-segment offset in {-1,0,+1} per strip.  A single continuous A-B-C reel
is impossible because the A-B seam forces B=+1 while the B-C seam forces
B=-1; the split delivery (A+B volume [7,9,9,9] and C volume [7,9]) and the
later replacement-middle delivery (A+B2+C = [7,9,9,7,7,9] with
offsets +1, 0, -1) are both real, independent and replayable.
"""
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import test_fairness as existing
from fairpool.cli import MODULES, main as cli_main
from fairpool.store import Desk


class ReelDeliveryTest(unittest.TestCase):
    # Reuse the offline middleware harness of the baseline suite.
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    tick = existing.FairnessTest.tick
    claim = existing.FairnessTest.claim

    TARGET = "bright8"

    def target8(self):
        return self.action("quality.target", target=self.TARGET, samples=[8, 8])

    def finish_strip(self, job, samples, tick_at, ack_at=None):
        """Submit one encode-render job and drive it to a real execution.ack."""
        self.submit(job)
        self.tick(tick_at)
        lease = f"{job}-lease"
        self.claim(lease, span=1)
        self.action("execution.ack", lease=lease, worker="node", certificate=1,
                    at=ack_at if ack_at is not None else tick_at + 1,
                    output={"samples": list(samples)})
        return lease

    def sign(self, reel, segments, limit=1, **extra):
        return self.action("quality.reel", reel=reel, target=self.TARGET,
                           limit=limit, segments=segments, **extra)

    def reject_reel(self, reel, segments, reason_substring, **extra):
        self.sequence += 1
        outcome = self.desk.submit(dict(
            id=f"probe-{self.sequence}", op="quality.reel",
            args=dict(reel=reel, target=self.TARGET, limit=1, segments=segments, **extra)))
        self.assertEqual(outcome["status"], "rejected", outcome)
        self.assertIn(reason_substring, outcome["reason"])
        return outcome["reason"]

    def read_reel(self, reel):
        return self.action("quality.read", reel=reel)

    def sample_reel(self, reel, **selector):
        return self.action("quality.sample", reel=reel, **selector)

    def reopen_database(self):
        """Close the Desk process view and reopen the same SQLite file."""
        self.desk = Desk(Path(self.desk.path), MODULES)

    def test_three_strips_require_one_offset_and_exact_seam_continuity(self):
        self.through("worker")
        self.target8()
        self.finish_strip("A", [6, 8], 2, 3)
        self.finish_strip("B", [8, 8], 4, 5)
        self.finish_strip("C", [8, 10], 6, 7)

        # A-B forces B to +1 (A ends at 9); B-C forces B to -1 (C starts 7).
        # One strip may hold only one whole-segment offset, so the unique
        # three-strip continuous reel must be refused in either assignment.
        self.reject_reel(
            "abc-plus-plus-minus",
            [{"job": "A", "offset": 1}, {"job": "B", "offset": 1}, {"job": "C", "offset": -1}],
            "seam mismatch between B and C: 9 != 7")
        self.reject_reel(
            "abc-plus-minus-minus",
            [{"job": "A", "offset": 1}, {"job": "B", "offset": -1}, {"job": "C", "offset": -1}],
            "seam mismatch between A and B: 9 != 7")
        # Listing B twice with two different offsets is the same forbidden
        # construction and is rejected as soon as the repeated strip is met.
        self.reject_reel(
            "abc-b-twice",
            [{"job": "A", "offset": 1}, {"job": "B", "offset": 1},
             {"job": "B", "offset": -1}, {"job": "C", "offset": -1}],
            "a job can appear once in a reel with one whole-segment offset")

        # The offset domain is exactly {-1, 0, +1}, one integer per segment.
        self.reject_reel("offset-list", [{"job": "A", "offset": [1, -1]}],
                         "exactly one of -1, 0 or +1")
        self.reject_reel("offset-too-large", [{"job": "A", "offset": 2}],
                         "exactly one of -1, 0 or +1")
        self.reject_reel("offset-bool", [{"job": "A", "offset": True}],
                         "exactly one of -1, 0 or +1")
        # Whole-segment compensation must still satisfy the per-point target.
        self.reject_reel("A-offset-zero", [{"job": "A", "offset": 0}],
                         "segment A misses target tolerance with offset +0")
        self.reject_reel("C-offset-zero", [{"job": "C", "offset": 0}],
                         "segment C misses target tolerance with offset +0")

        # The B-C pairing passes on its own with B at -1 ...
        pair_bc = self.sign("B-C-pair",
                            [{"job": "B", "offset": -1}, {"job": "C", "offset": -1}])
        self.assertEqual(pair_bc["samples"], [7, 7, 7, 9])
        self.assertEqual(pair_bc["seams"][0]["value"], 7)

        # ... and the A-B volume V is signed with both strips at +1.
        v = self.sign("V", [{"job": "A", "offset": 1}, {"job": "B", "offset": 1}])
        self.assertEqual(v["samples"], [7, 9, 9, 9])
        self.assertEqual([(s["job"], s["offset"]) for s in v["segments"]],
                         [("A", 1), ("B", 1)])
        self.assertEqual(v["segments"][0]["measured"], [6, 8])
        self.assertEqual(v["segments"][0]["samples"], [7, 9])
        self.assertEqual(v["segments"][1]["measured"], [8, 8])
        self.assertEqual(v["segments"][1]["samples"], [9, 9])
        self.assertEqual(v["seams"], [{
            "index": 0, "left": "A", "right": "B", "left_job": "A", "right_job": "B",
            "left_position": 1, "right_position": 2, "position": 1, "value": 9,
            "samples": [9, 9]}])

        # The A-B interface can actually be sampled inside the signed range
        # via exact positions, seam ordinal/name, inclusive bounds or segment.
        self.assertEqual(self.sample_reel("V", positions=[1, 2])["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V", at=[1, 2])["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V", seam=0)["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V", seam="A-B")["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V", start=1, end=2)["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V", half_open=True, start=1, end=3)["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V", segment="B")["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V", segment=1)["samples"], [9, 9])
        self.assertEqual(self.sample_reel("V")["samples"], [7, 9, 9, 9])
        with self.assertRaises(AssertionError):
            self.sample_reel("V", positions=[4])  # helper asserts accepted

        # Close and reopen the database: V is the frozen original B with the
        # original +1 offset and the original measured pixel values.
        self.reopen_database()
        read_back = self.read_reel("V")
        self.assertEqual(read_back, v)
        b = next(segment for segment in read_back["segments"] if segment["job"] == "B")
        self.assertEqual((b["offset"], b["measured"], b["samples"]), (1, [8, 8], [9, 9]))
        self.assertEqual(self.read_reel("B-C-pair")["samples"], [7, 7, 7, 9])
        self.assertTrue(self.desk.audit()["verified"])

    def test_split_volumes_have_exact_products_and_independent_boundaries(self):
        self.through("worker")
        self.target8()
        self.finish_strip("A", [6, 8], 2, 3)
        self.finish_strip("B", [8, 8], 4, 5)
        self.finish_strip("C", [8, 10], 6, 7)

        # The two-volume delivery allowed by the brief: no continuity promise
        # across the B/C break.
        first = self.sign("split-1",
                          [{"job": "A", "offset": 1}, {"job": "B", "offset": 1}])
        self.assertEqual(first["samples"], [7, 9, 9, 9])
        self.assertEqual([seam["left"] + "-" + seam["right"] for seam in first["seams"]], ["A-B"])
        second = self.sign("split-2", [{"job": "C", "offset": -1}])
        self.assertEqual(second["samples"], [7, 9])
        self.assertEqual(second["seams"], [])

        # Signing the alternative B-C connection afterwards (B at -1) must not
        # move the separation boundary recorded for the first split volume.
        between = self.sign("B-C-connection",
                            [{"job": "B", "offset": -1}, {"job": "C", "offset": -1}])
        self.assertEqual(between["samples"], [7, 7, 7, 9])

        volume_one = self.read_reel("split-1")
        self.assertEqual(volume_one["samples"], [7, 9, 9, 9])
        self.assertEqual(volume_one["segments"][1]["job"], "B")
        self.assertEqual(volume_one["segments"][1]["offset"], 1)
        self.assertEqual(volume_one["segments"][1]["measured"], [8, 8])
        self.assertEqual(self.read_reel("split-2")["samples"], [7, 9])
        self.assertEqual(self.read_reel("B-C-connection")["segments"][0]["offset"], -1)

        # Each volume is samplable strictly within its own signed range.
        self.assertEqual(self.sample_reel("split-1", seam="A-B")["samples"], [9, 9])
        self.assertEqual(self.sample_reel("split-2")["samples"], [7, 9])
        self.assertEqual(self.sample_reel("B-C-connection", seam="B-C")["samples"], [7, 7])

        self.reopen_database()
        self.assertEqual(self.read_reel("split-1")["samples"], [7, 9, 9, 9])
        self.assertEqual(self.read_reel("split-2")["samples"], [7, 9])
        self.assertTrue(self.desk.audit()["verified"])

    def test_replacement_middle_b2_must_be_actually_acknowledged(self):
        self.through("worker")
        self.target8()
        self.finish_strip("A", [6, 8], 2, 3)
        self.finish_strip("B", [8, 8], 4, 5)
        self.finish_strip("C", [8, 10], 6, 7)
        self.sign("V", [{"job": "A", "offset": 1}, {"job": "B", "offset": 1}])
        self.sign("C-volume", [{"job": "C", "offset": -1}])

        # Another job with exactly the same measured numbers is really
        # completed first; identical pixels do not make it evidence for B2.
        self.finish_strip("B3", [9, 7], 8, 9)
        # B2 is merely submitted/registered as the replacement middle.
        self.submit("B2")

        film_spec = [{"job": "A", "offset": 1}, {"job": "B2", "offset": 0},
                     {"job": "C", "offset": -1}]
        self.reject_reel("continuous-early", film_spec, "unknown or unavailable record")
        # Caller-supplied pixels can never stand in for the lease measurement.
        self.reject_reel(
            "continuous-inline",
            [{"job": "A", "offset": 1}, {"job": "B2", "offset": 0, "samples": [9, 7]},
             {"job": "C", "offset": -1}],
            "segment pixels must be read from the acknowledged job result")
        # A sampling request for an unsigned reel is refused.
        self.sequence += 1
        missing = self.desk.submit(dict(id=f"probe-{self.sequence}", op="quality.sample",
                                        args={"reel": "continuous", "seam": 0}))
        self.assertEqual(missing["status"], "rejected")
        self.assertIn("unknown or unavailable record", missing["reason"])

        # Both split deliveries remain fully readable while B2 is unfinished,
        # proving the two delivery routes coexist from the same input.
        self.assertEqual(self.read_reel("V")["samples"], [7, 9, 9, 9])
        self.assertEqual(self.read_reel("C-volume")["samples"], [7, 9])

        # B2 must earn completion through the same fenced lease/ack pipeline.
        self.tick(10)
        self.claim("B2-lease", span=1)
        self.action("execution.ack", lease="B2-lease", worker="node", certificate=1,
                    at=11, output={"samples": [9, 7]})

        film = self.sign("continuous", film_spec)
        self.assertEqual(film["samples"], [7, 9, 9, 7, 7, 9])
        self.assertEqual([(segment["job"], segment["offset"]) for segment in film["segments"]],
                         [("A", 1), ("B2", 0), ("C", -1)])
        self.assertEqual([(seam["left"], seam["right"], seam["value"]) for seam in film["seams"]],
                         [("A", "B2", 9), ("B2", "C", 7)])
        # Both interfaces are sampled from the signed reel's own range.
        self.assertEqual(self.sample_reel("continuous", seam=0)["samples"], [9, 9])
        self.assertEqual(self.sample_reel("continuous", seam="B2-C")["samples"], [7, 7])
        self.assertEqual(self.sample_reel("continuous", positions=[1, 2, 3, 4])["samples"],
                         [9, 9, 7, 7])
        sampled = self.sample_reel("continuous", sample="film-seam-read", seam=0)
        self.assertEqual(sampled["samples"], [9, 9])
        self.assertEqual(self.action("quality.read", sample="film-seam-read")["samples"], [9, 9])

        # The original split volumes keep their reading validity and boundaries
        # after the unique continuous reel is signed and the DB is reopened.
        self.reopen_database()
        self.assertEqual(self.read_reel("V")["samples"], [7, 9, 9, 9])
        self.assertEqual(self.read_reel("V")["segments"][1]["offset"], 1)
        self.assertEqual(self.read_reel("V")["segments"][1]["measured"], [8, 8])
        self.assertEqual(self.read_reel("C-volume")["samples"], [7, 9])
        self.assertEqual(self.read_reel("continuous")["samples"], [7, 9, 9, 7, 7, 9])
        self.assertTrue(self.desk.audit()["verified"])

    def test_pre_ack_check_still_reads_nothing_and_post_ack_reads_lease_pixels(self):
        # The original starting-point contract is preserved for reel evidence:
        # quality.check (and reel signing) cannot see a job before execution.ack.
        self.through("worker")
        self.target8()
        self.submit("patch")
        self.tick(2)
        self.claim("patch-lease")
        self.action("quality.check", "unknown or unavailable record", report="early",
                    target=self.TARGET, job="patch", limit=1)
        self.action("execution.ack", lease="patch-lease", worker="node", certificate=1, at=3,
                    output={"samples": [9, 7]})
        report = self.action("quality.check", report="accepted", target=self.TARGET,
                             job="patch", limit=1)
        self.assertTrue(report["passed"])
        self.assertEqual(report["errors"], [1, -1])
        # The same acknowledged strip can back a one-segment reel at offset 0.
        reel = self.sign("patch-reel", [{"job": "patch", "offset": 0}])
        self.assertEqual(reel["samples"], [9, 7])
        self.assertEqual(reel["segments"][0]["lease"], "patch-lease")
        self.assertTrue(self.desk.audit()["verified"])

    def test_cli_exposes_reel_signing_and_sampling(self):
        self.through("worker")
        self.action("quality.target", target="t", samples=[8, 8])
        self.finish_strip("A", [6, 8], 2, 3)
        self.finish_strip("B", [8, 8], 4, 5)
        directory = Path(self.desk.path).parent
        reel_input = directory / "cli-reel.json"
        reel_input.write_text(json.dumps({
            "reel": "cli-V", "target": "t", "limit": 1,
            "segments": [{"job": "A", "offset": 1}, {"job": "B", "offset": 1}]}),
            encoding="utf-8")
        sample_input = directory / "cli-sample.json"
        sample_input.write_text(json.dumps({"reel": "cli-V", "seam": 0}), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            sign_rc = cli_main(["--db", str(self.desk.path), "quality", "reel",
                                "--id", "cli-sign-1", "--input", str(reel_input)])
            sample_rc = cli_main(["--db", str(self.desk.path), "quality", "sample",
                                  "--id", "cli-sample-1", "--input", str(sample_input)])
        self.assertEqual((sign_rc, sample_rc), (0, 0))
        self.assertEqual(self.read_reel("cli-V")["samples"], [7, 9, 9, 9])
        self.assertEqual(self.sample_reel("cli-V", seam=0)["samples"], [9, 9])


if __name__ == "__main__":
    unittest.main()
