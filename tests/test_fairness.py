from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fairpool.cli import MODULES
from fairpool.store import Desk

DEMO = json.loads((Path(__file__).parents[1] / "fairpool" / "demo.json").read_text(encoding="utf-8"))


def vector(cpu=4, ram=16, accelerator=1):
    return dict(cpu=cpu, ram=ram, accelerator=accelerator)


class FairnessTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "new.sqlite"
        self.assertFalse(self.path.exists())
        self.desk = Desk(self.path, MODULES)
        self.sequence = 0

    def action(self, operation, failure=None, **args):
        self.sequence += 1
        outcome = self.desk.submit(dict(id=f"probe-{self.sequence}", op=operation, args=args))
        if failure:
            self.assertEqual(outcome, {"status": "rejected", "reason": failure})
        else:
            self.assertEqual(outcome["status"], "accepted", outcome)
            return outcome["result"]

    def through(self, identity):
        result = {}
        for command in DEMO:
            result[command["id"]] = self.desk.submit(command)
            if command["id"] == identity:
                return result
        self.fail(identity)

    def submit(self, name, tenant="live", capability="encode", work=1, priority=0, at=0, shape=None, failure=None, resumable=True):
        return self.action("admission.submit", failure, job=name, pool="studio", tenant=tenant, capability=capability,
                           resources=shape or vector(), work=work, priority=priority, resumable=resumable, at=at)

    def tick(self, at, failure=None):
        return self.action("dispatch.tick", failure, pool="studio", at=at)

    def claim(self, identity, span=1, worker="node", cert=1, warrant=None, failure=None):
        return self.action("dispatch.claim", failure, claim=identity, worker=worker, certificate=cert, warrant=warrant, slice=span)

    def certificate(self, worker, capability, capacity=None, expected=0, failure=None):
        return self.action("admission.certify", failure, worker=worker, pool="studio", capacity=capacity or vector(),
                           capabilities=[capability], expected=expected, active=True)

    def test_admission_checks_capability_and_all_dimensions(self):
        self.through("worker")
        self.submit("unsupported-tag", capability="compress", failure="no certified worker shape for job")
        self.submit("wide", shape=vector(2, 32, 0), failure="no certified worker shape for job")
        self.assertEqual(self.submit("fit", shape=vector(2, 16, 0))["queued"], "fit")
        self.submit("never-fit-slice", work=33, resumable=False, failure="nonresumable work exceeds maximum slice")

    def test_lane_credit_does_not_mint_twice_or_idle_bank(self):
        self.through("worker")
        self.submit("a", tenant="background")
        self.submit("b")
        self.assertEqual(self.tick(1)["balances"], [{"tenant": "background", "units": 32}, {"tenant": "live", "units": 16}])
        self.tick(1, "pool rounds must advance in time")
        self.assertEqual(self.claim("weighted")["job"], "a")
        self.assertEqual(self.tick(2)["balances"], [{"tenant": "background", "units": 0}, {"tenant": "live", "units": 32}])

    def test_aging_crosses_bounded_credit_floor(self):
        self.through("worker")
        self.action("admission.lane", pool="studio", tenant="slow", weight=1)
        self.submit("aged", tenant="slow", shape=vector(4, 4, 0))
        self.tick(1)
        self.assertEqual(self.claim("young")["blocked"], {"aged": "deficit"})
        self.tick(10)
        result = self.claim("old")
        self.assertEqual((result["job"], result["price"]), ("aged", 4))
        self.assertIn({"pool": "studio", "tenant": "slow", "units": -2}, self.desk.inspect("dispatch")["balances"])

    def test_warrants_protect_or_transfer_same_vector(self):
        self.through("transfer")
        denied = self.claim("reserved", span=2, warrant="continuity")
        self.assertEqual(denied["blocked"], {"titles": "vector_capacity"})
        self.action("dispatch.warrant", "authority cannot issue this warrant", warrant="forged", pool="studio",
                    contract="urgent-transfer", authority="capacity_steward", expires=9)
        result = self.claim("urgent", span=2, warrant="transfer")
        self.assertEqual((result["job"], result["preempted"]), ("titles", ["initial"]))
        self.assertEqual(result["preemption_settlements"],
                         [{"lease": "initial", "stop": 3, "charged": 8, "refund": 24, "status": "preempted", "resume_from": 1}])
        self.assertEqual(self.desk.inspect("execution")["settlements"],
                         [{"lease": "initial", "stop": 3, "charged": 8, "refund": 24, "reason": "preempted"}])
        self.claim("double-use", warrant="transfer", failure="warrant unavailable")
        self.desk = Desk(self.path.with_name("no-checkpoint.sqlite"), MODULES)
        for command in DEMO:
            if command["id"] != "first-save":
                self.desk.submit(command)
            if command["id"] == "transfer":
                break
        denied = self.claim("no-checkpoint", span=2, warrant="transfer")
        self.assertEqual(denied["blocked"], {"titles": "vector_capacity"})
        self.assertEqual(self.desk.inspect("execution")["settlements"], [])

    def test_recovery_uses_checkpoint_and_charges_exact_timeout(self):
        evidence = self.through("late-worker")
        self.assertEqual(evidence["resume"]["result"]["artifact"], "tile-1")
        self.assertEqual(evidence["reap"]["result"]["expired"][0],
                         {"lease": "resume", "status": "expired", "charged": 12, "refund": 0, "resume_from": 3, "stop": 9})
        self.assertEqual(evidence["late-worker"]["reason"], "lease already finalized")
        self.desk = Desk(self.path, MODULES)
        self.claim("old-round", failure="advance dispatch round to pool logical time")
        self.tick(10)
        recovered = self.claim("recover-on-open", span=5)
        self.assertEqual((recovered["attempt"], recovered["resume_from"], recovered["artifact"]), (3, 3, "tile-3"))
        self.action("execution.ack", "completion not yet earned", lease="recover-on-open", worker="node", certificate=1, at=14, output={})
        self.action("execution.ack", lease="recover-on-open", worker="node", certificate=1, at=15, output={"final": True})
        self.tick(14, "pool logical time moved backwards")
        self.assertTrue(self.desk.audit()["verified"])

    def test_worker_scope_and_concurrent_claim_exclusivity(self):
        self.through("worker")
        self.certificate("cpu-only", "render", vector(4, 16, 0))
        self.submit("encoding")
        self.tick(1)
        self.assertEqual(self.claim("wrong-scope", worker="cpu-only")["blocked"], {"encoding": "worker_scope"})
        self.claim("wrong-cert", cert=2, failure="wrong scoped worker certificate")
        inputs = [dict(id=id, op="dispatch.claim", args=dict(claim=id,worker="node",certificate=1,warrant=None,slice=1))
                  for id in ("race-1", "race-2")]
        with ThreadPoolExecutor(max_workers=2) as threads:
            results = list(threads.map(self.desk.submit, inputs))
        self.assertEqual(sorted(item["result"]["decision"] for item in results), ["deferred", "leased"])
        self.certificate("node", "render", expected=1, failure="drain running leases before certificate replacement")
        lease = self.desk.inspect("execution")["leases"][0]["id"]
        self.action("execution.ack", "wrong lease owner or credential", lease=lease, worker="cpu-only", certificate=1, at=2, output={})
        self.action("execution.ack", lease=lease, worker="node", certificate=1, at=2, output={})
        self.certificate("node", "render", expected=1)
        self.claim("old-worker", cert=1, failure="wrong scoped worker certificate")
        self.assertTrue(self.desk.audit()["verified"])

    def test_nonresumable_short_slice_waits_and_late_ack_loses(self):
        self.through("worker")
        self.submit("solid", work=3, resumable=False)
        self.tick(1)
        self.assertEqual(self.claim("short", span=1)["blocked"], {"solid": "slice_too_short"})
        self.claim("fit", span=3)
        self.action("execution.checkpoint", "checkpoint unavailable", lease="fit", worker="node", certificate=1, at=2,
                    progress=1, artifact="bad")
        self.action("execution.ack", "outside lease time fence", lease="fit", worker="node", certificate=1, at=5, output={})
        ended = self.action("execution.reap", pool="studio", at=5)["expired"]
        self.assertEqual((ended[0]["resume_from"], ended[0]["stop"]), (0, 4))

    def test_preemption_combines_complementary_victims(self):
        self.through("worker")
        self.submit("cpu-heavy", tenant="background", shape=vector(3, 4, 0), work=5)
        self.submit("ram-heavy", tenant="background", shape=vector(1, 12, 1), work=3)
        self.tick(1)
        self.claim("cpu", span=5)
        self.claim("ram", span=3)
        for name in ("cpu", "ram"):
            self.action("execution.checkpoint", lease=name, worker="node", certificate=1, at=2, progress=1, artifact=name)
        self.submit("duplex", priority=9)
        self.action("dispatch.warrant", warrant="joint", pool="studio", contract="urgent-transfer", authority="dispatch_commander", expires=4)
        self.tick(3)
        result = self.claim("both", warrant="joint")
        self.assertEqual(result["preempted"], ["cpu", "ram"])
        self.assertEqual(result["job"], "duplex")

    def test_failed_new_lease_reverts_preemption_credit_and_warrant(self):
        self.through("transfer")
        command = dict(id="retry", op="dispatch.claim", args=dict(claim="retry", worker="node", certificate=1,
                                                                     warrant="transfer", slice=2))
        before = self.desk.snapshot()
        with closing(self.desk.connect()) as db:
            db.execute("""CREATE TRIGGER test_lease_failure BEFORE INSERT ON leases
                       BEGIN SELECT RAISE(ABORT,'forced write failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced write failure"):
            self.desk.submit(command)
        self.assertEqual(self.desk.snapshot(), before)
        with closing(self.desk.connect()) as db:
            db.execute("DROP TRIGGER test_lease_failure")
        self.desk = Desk(self.path, MODULES)
        self.assertEqual(self.desk.submit(command)["result"]["preempted"], ["initial"])
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
