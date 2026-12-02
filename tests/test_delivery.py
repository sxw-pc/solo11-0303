import unittest

import test_fairness as existing


class DeliveryTest(unittest.TestCase):
    setUp = existing.FairnessTest.setUp
    action = existing.FairnessTest.action
    through = existing.FairnessTest.through
    submit = existing.FairnessTest.submit
    claim = existing.FairnessTest.claim
    tick = existing.FairnessTest.tick

    def build_fragment(self, name, start, stream="clip", at=None):
        """Run one execution.ack through delivery.publish for a single block."""
        self.submit(name, at=at or start + 2)
        self.tick(at or start + 2)
        self.claim(name)
        self.action("execution.ack", lease=name, worker="node", certificate=1, at=(at or start + 2) + 1,
                    output={"stream": stream, "start": start, "stop": start + 1, "samples": [name]})
        return self.action("delivery.publish", fragment=name, job=name)

    def build_two_block_bundle(self, bundle, stream="clip"):
        first = self.build_fragment("piece-1", 0, stream, at=2)
        second = self.build_fragment("piece-2", 1, stream, at=4)
        packed = self.action("delivery.pack", bundle=bundle, stream=stream, start=0, stop=2,
                             fragments=["piece-1", "piece-2"])
        self.assertEqual(packed["checksum"], self.action("delivery.read-bundle", bundle=bundle)["checksum"])
        return first, second, packed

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

    def test_promise_driven_relocation_keeps_old_bundle_readable(self):
        # Old product: two real fragments confirmed by execution.ack, packed
        # from the same stream, and spread across two readable stations.
        self.through("worker")
        _, _, packed = self.build_two_block_bundle("old-product")
        self.action("delivery.mirror", mirror="alpha", capacity=1)
        self.action("delivery.mirror", mirror="beta", capacity=1)
        self.action("delivery.copy", mirror="alpha", fragment="piece-1")
        self.action("delivery.copy", mirror="beta", fragment="piece-2")
        receipt = self.action("delivery.read-bundle", bundle="old-product")
        self.assertEqual(receipt["checksum"], packed["checksum"])

        # Register the third station with one block of free space.  gamma sits
        # in its own network segment; only migration into beta is authorized.
        self.action("delivery.mirror", mirror="gamma", capacity=1)
        self.action("delivery.segment", mirror="alpha", segment="west")
        self.action("delivery.segment", mirror="gamma", segment="west")
        self.action("delivery.segment", mirror="beta", segment="east")
        self.action("delivery.route", route="r-gb", source="gamma", destination="beta")

        # The first cross-station readable delivery promise.  It records the
        # alpha outage the delivery must survive; the current layout does not
        # survive it yet, which is exactly why relocation is required.
        self.action("delivery.promise", promise="old-promise", bundle="old-product",
                    members=["alpha", "beta", "gamma"], failures=[["alpha"]])
        self.action("delivery.checkout",
                    "bundle old-product cannot be retrieved under declared link loss; "
                    "missing fragments ['piece-1']",
                    failures=[])
        before = self.action("delivery.readable", bundle="old-product")
        self.assertEqual(before["promises"][0]["scenarios"][0]["retrievable"], False)

        # A new customer product is produced and packed on its own stream.
        self.build_fragment("new-piece", 0, stream="reel", at=6)
        self.action("delivery.pack", bundle="new-product", stream="reel", start=0, stop=1,
                    fragments=["new-piece"])

        # The only readable fragment cannot be deleted to make room.
        self.action("delivery.evict",
                    "promise old-promise would lose readable fragments ['piece-1']",
                    mirror="alpha", fragment="piece-1")
        # Single-machine capacity alone cannot admit the new block at alpha.
        self.action("delivery.copy", "mirror capacity exhausted",
                    mirror="alpha", fragment="new-piece")
        # A cross-segment hop without an authorized route is impossible.
        self.action("delivery.copy", "no authorized transit route for cross-segment migration",
                    mirror="beta", fragment="piece-1", source="alpha")

        # An order that evicts before the alternative copy exists cannot run:
        # the final layout does not prove in-transit readability.
        self.action("delivery.relocate",
                    "step 1 breaks promise old-promise: missing fragments ['piece-1']",
                    steps=[{"op": "evict", "mirror": "alpha", "fragment": "piece-1"},
                           {"op": "copy", "mirror": "gamma", "fragment": "piece-1", "source": "alpha"}],
                    failures=[])

        # Executable placement, signed off against the promised alpha outage.
        result = self.action("delivery.place",
                             assignments={"alpha": ["new-piece"],
                                          "beta": ["piece-2"],
                                          "gamma": ["piece-1"]},
                             failures=[["alpha"]])
        self.assertTrue(result["checked_out"])
        # In-transit safety: alpha's only copy of piece-1 is never evicted
        # before another member holds a replacement copy.
        covered = set()
        for move in result["moves"]:
            if move["op"] == "copy" and move["fragment"] == "piece-1":
                covered.add(move["mirror"])
            if move["op"] == "evict" and move["fragment"] == "piece-1":
                self.assertTrue(covered - {"alpha"})

        mirrored = {(row["mirror"], row["fragment"])
                    for row in self.desk.inspect("delivery")["mirrored"]}
        # Alpha alone hands over every block of the new product...
        self.assertEqual(
            self.action("delivery.readable", bundle="new-product")["fragments"],
            [{"fragment": "new-piece", "holders": ["alpha"]}])
        # ...while beta and gamma jointly cover the old product.
        self.assertEqual(
            {(mirror, fragment) for mirror, fragment in mirrored if fragment.startswith("piece-")},
            {("beta", "piece-2"), ("gamma", "piece-1")})
        self.assertIn(("alpha", "new-piece"), mirrored)

        old_view = self.action("delivery.readable", bundle="old-product")
        self.assertEqual(old_view["checksum"], receipt["checksum"])
        self.assertTrue(old_view["complete"])
        # The promised alpha outage still leaves beta+gamma covering all blocks.
        self.assertEqual(old_view["promises"][0]["scenarios"],
                         [{"mirrors": ["alpha"], "routes": [], "retrievable": True, "missing": []}])
        self.assertTrue(self.desk.audit()["verified"])

    def test_link_loss_is_repaired_in_place_while_space_remains(self):
        self.through("worker")
        self.build_two_block_bundle("old-product")
        self.action("delivery.mirror", mirror="alpha", capacity=1)
        self.action("delivery.mirror", mirror="beta", capacity=1)
        self.action("delivery.mirror", mirror="gamma", capacity=1)
        self.action("delivery.segment", mirror="beta", segment="east")
        self.action("delivery.segment", mirror="gamma", segment="east")  # same segment: local repair
        self.action("delivery.copy", mirror="alpha", fragment="piece-1")
        self.action("delivery.copy", mirror="beta", fragment="piece-2")
        self.action("delivery.promise", promise="old-promise", bundle="old-product",
                    members=["alpha", "beta", "gamma"], failures=[])
        # Under a beta outage the surviving members would miss piece-2.
        # gamma still has one free block, so the promise is repaired locally
        # without any cross-segment transit.
        result = self.action("delivery.place",
                             assignments={"alpha": ["piece-1"], "beta": ["piece-2"], "gamma": ["piece-2"]},
                             failures=[["beta"]])
        self.assertTrue(result["checked_out"])
        self.assertEqual(result["moves"],
                         [{"op": "copy", "mirror": "gamma", "fragment": "piece-2", "source": "beta"}])
        view = self.action("delivery.readable", bundle="old-product")
        self.assertEqual(sorted(view["fragments"][1]["holders"]), ["beta", "gamma"])

    def test_authorized_transit_path_builds_a_second_retrieval_path(self):
        self.through("worker")
        self.build_two_block_bundle("old-product")
        self.action("delivery.mirror", mirror="alpha", capacity=1)
        self.action("delivery.mirror", mirror="beta", capacity=2)
        self.action("delivery.mirror", mirror="gamma", capacity=1)
        # gamma is the single turnaround block in another segment.
        self.action("delivery.segment", mirror="beta", segment="east")
        self.action("delivery.segment", mirror="gamma", segment="west")
        self.action("delivery.segment", mirror="alpha", segment="west")
        self.action("delivery.route", route="r-gb", source="gamma", destination="beta")
        self.action("delivery.copy", mirror="alpha", fragment="piece-1")
        self.action("delivery.copy", mirror="beta", fragment="piece-2")
        self.action("delivery.promise", promise="old-promise", bundle="old-product",
                    members=["alpha", "beta", "gamma"], failures=[])
        # A local extra copy would consume the only turnaround space.  The
        # authorized temporary transit route establishes another full path:
        # alpha -> gamma -> beta, so beta can retrieve the bundle on its own.
        self.action("delivery.copy", mirror="gamma", fragment="piece-1", source="alpha")
        self.action("delivery.copy", mirror="beta", fragment="piece-1", source="gamma")
        view = self.action("delivery.readable", bundle="old-product")
        self.assertTrue(view["complete"])
        self.assertEqual(sorted(view["fragments"][0]["holders"]), ["alpha", "beta", "gamma"])
        self.assertTrue(self.desk.audit()["verified"])

    def test_losing_station_and_route_reports_unrecoverable_bundle(self):
        self.through("worker")
        self.build_two_block_bundle("old-product")
        self.action("delivery.mirror", mirror="alpha", capacity=1)
        self.action("delivery.mirror", mirror="beta", capacity=2)
        self.action("delivery.mirror", mirror="gamma", capacity=1)
        self.action("delivery.segment", mirror="beta", segment="east")
        self.action("delivery.segment", mirror="gamma", segment="west")
        self.action("delivery.segment", mirror="alpha", segment="west")
        self.action("delivery.route", route="r-gb", source="gamma", destination="beta")
        self.action("delivery.copy", mirror="alpha", fragment="piece-1")
        self.action("delivery.copy", mirror="beta", fragment="piece-2")
        self.action("delivery.copy", mirror="gamma", fragment="piece-1", source="alpha")
        self.action("delivery.evict", mirror="alpha", fragment="piece-1")
        self.action("delivery.promise", promise="old-promise", bundle="old-product",
                    members=["alpha", "beta", "gamma"], failures=[])
        # Both gamma and its only authorized transit route are declared offline
        # in the same window.  No executable shuffling remains, and the report
        # names the bundle that can no longer be retrieved.
        self.action("delivery.place",
                    "no executable relocation: bundle old-product cannot be retrieved; "
                    "missing fragments ['piece-1']",
                    assignments={"alpha": [], "beta": ["piece-1", "piece-2"], "gamma": ["piece-1"]},
                    failures=[{"mirrors": ["gamma"], "routes": ["r-gb"]}])
        # The live layout itself is still readable; only the link-loss case fails.
        view = self.action("delivery.readable", bundle="old-product")
        self.assertTrue(view["complete"])
        self.action("delivery.checkout",
                    "bundle old-product cannot be retrieved under declared link loss; "
                    "missing fragments ['piece-1']",
                    failures=[{"mirrors": ["gamma"], "routes": ["r-gb"]}])


if __name__ == "__main__":
    unittest.main()
