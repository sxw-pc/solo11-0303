"""Credential rotation: drain replacement and scoped lease handover per worker."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fairpool.cli import MODULES
from fairpool.store import Desk


def vector(cpu, ram=8, accelerator=0):
    return dict(cpu=cpu, ram=ram, accelerator=accelerator)


NODE = dict(cpu=8, ram=16, accelerator=0)


class RotationTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "rotation.sqlite"
        self.desk = Desk(self.path, MODULES)
        self.sequence = 0
        self.action("admission.pool", pool="studio", age_step=2, borrow=8)
        self.action("admission.lane", pool="studio", tenant="background", weight=32)
        self.action("admission.lane", pool="studio", tenant="live", weight=16)
        # GPU node: eight CPUs; the first credential only carries render.
        self.certify(capabilities=["render"], expected=0)

    def action(self, operation, failure=None, **args):
        self.sequence += 1
        outcome = self.desk.submit(dict(id=f"probe-{self.sequence}", op=operation, args=args))
        if failure:
            self.assertEqual(outcome, {"status": "rejected", "reason": failure})
        else:
            self.assertEqual(outcome["status"], "accepted", outcome)
            return outcome["result"]

    def raw(self, identity, operation, **args):
        return dict(id=identity, op=operation, args=args)

    def certify(self, capabilities, expected, capacity=None, active=True, failure=None):
        return self.action("admission.certify", failure, worker="node", pool="studio",
                           capacity=capacity or NODE, capabilities=capabilities,
                           expected=expected, active=active)

    def rotate(self, leases, handover="h1", expected=1, capabilities=("render", "encode"),
               capacity=None, active=True, failure=None):
        return self.action("admission.rotate", failure, worker="node", pool="studio", expected=expected,
                           capacity=capacity or NODE, capabilities=list(capabilities), active=active,
                           handover=handover, leases=leases)

    def revoke(self, handover="h1", failure=None):
        return self.action("admission.revoke", failure, handover=handover)

    def submit(self, name, capability, cpu, tenant="background", work=1, at=0, priority=0, failure=None):
        return self.action("admission.submit", failure, job=name, pool="studio", tenant=tenant,
                           resources=vector(cpu), capability=capability, work=work, priority=priority,
                           resumable=True, at=at)

    def tick(self, at):
        return self.action("dispatch.tick", pool="studio", at=at)

    def claim(self, identity, cert, span=1, failure=None):
        return self.action("dispatch.claim", failure, claim=identity, worker="node",
                           certificate=cert, warrant=None, slice=span)

    def checkpoint(self, lease, cert, at, progress, artifact, failure=None):
        return self.action("execution.checkpoint", failure, lease=lease, worker="node", certificate=cert,
                           at=at, progress=progress, artifact=artifact)

    def ack(self, lease, cert, at, output=None, failure=None):
        return self.action("execution.ack", failure, lease=lease, worker="node", certificate=cert,
                           at=at, output=output or {"frame": at})

    def render_running(self, name="frame", cpu=4, work=8, span=None):
        self.submit(name, "render", cpu, work=work)
        self.tick(1)
        result = self.claim("render-lease", 1, span=span or work)
        self.assertEqual(result["decision"], "leased")
        return result["expires"]

    def test_drain_path_keeps_running_work_and_blocks_encoding_until_replacement(self):
        self.render_running(work=6)
        # The render-only credential cannot take encode work while the render runs.
        self.submit("clip", "encode", 4, tenant="live", failure="no certified worker shape for job")
        # The original clear-then-replace entry is retained and still refuses a live worker.
        self.certify(["render", "encode"], expected=1, failure="drain running leases before certificate replacement")
        # Drain the render lease with the credential that holds it, then replace.
        self.ack("render-lease", 1, 7)
        self.certify(["render", "encode"], expected=1)
        self.submit("clip", "encode", 4, tenant="live", at=7)
        self.tick(8)
        encode = self.claim("encode-lease", 2)
        self.assertEqual((encode["decision"], encode["job"]), ("leased", "clip"))
        # New claims must never land on the retired credential.
        self.claim("stale-claim", 1, failure="wrong scoped worker certificate")
        self.assertTrue(self.desk.audit()["verified"])

    def test_handover_shares_real_capacity_and_lease_ceiling_across_credentials(self):
        expires = self.render_running(work=8)
        self.rotate([{"lease": "render-lease", "scope": vector(4), "endpoint": expires}])
        # The old credential is fenced off from new pickups.
        self.claim("old-claim", 1, failure="wrong scoped worker certificate")
        self.submit("short", "encode", 4, tenant="live")
        self.submit("bulk", "encode", 5, tenant="live")
        self.tick(2)
        fit = self.claim("encode-fit", 2)
        self.assertEqual((fit["decision"], fit["job"]), ("leased", "short"))
        # Four CPUs remain: the five-CPU encode must wait on the same machine.
        waiting = self.claim("encode-wait", 2)
        self.assertEqual(waiting["decision"], "deferred")
        self.assertEqual(waiting["blocked"], {"bulk": "vector_capacity"})
        # Both leases are counted against the one worker, not two machines.
        workers = self.desk.inspect("execution")["leases"]
        self.assertEqual(sorted(lease["worker"] for lease in workers), ["node", "node"])
        self.assertEqual({lease["certificate"] for lease in workers}, {1, 2})
        self.assertTrue(self.desk.audit()["verified"])

    def test_old_checkpoint_and_later_settlements_verify_against_original_lease_after_reopen(self):
        expires = self.render_running(work=8)
        # The old render saves progress before the handover is signed.
        self.checkpoint("render-lease", 1, 2, 1, "frame-1")
        self.rotate([{"lease": "render-lease", "scope": vector(4), "endpoint": expires}])
        # Reopen the database on a fresh Desk against the same files.
        self.desk = Desk(self.path, MODULES)
        execution = self.desk.inspect("execution")
        self.assertEqual(execution["checkpoints"],
                         [{"lease": "render-lease", "progress": 1, "at": 2, "artifact": "frame-1"}])
        # The old credential confirms the remaining work under its own lease.
        settled = self.ack("render-lease", 1, 9)
        self.assertEqual((settled["lease"], settled["status"], settled["stop"]),
                         ("render-lease", "acknowledged", 9))
        # A later lease issued to the successor credential settles normally too.
        self.submit("clip", "encode", 4, tenant="live", at=9)
        self.tick(10)
        self.claim("encode-lease", 2)
        self.ack("encode-lease", 2, 11)
        self.assertEqual(len(self.desk.inspect("execution")["settlements"]), 2)
        self.assertTrue(self.desk.audit()["verified"])

    def test_past_endpoint_confirmation_rejected_but_settlement_allowed_once(self):
        expires = self.render_running(work=5, span=5)
        self.checkpoint("render-lease", 1, 2, 1, "frame-1")
        self.rotate([{"lease": "render-lease", "scope": vector(4), "endpoint": 5}])
        self.assertEqual(expires, 6)
        # A first confirmation past the signed endpoint is refused.
        self.checkpoint("render-lease", 1, 6, 2, "frame-2",
                        failure="handover endpoint crossed; settle under the current fence")
        # Settlement under the current fence stops at the endpoint, not the lease expiry.
        settled = self.ack("render-lease", 1, 6)
        self.assertEqual((settled["stop"], settled["charged"], settled["refund"]), (5, 16, 4))
        # The lease cannot be checked out twice.
        self.ack("render-lease", 1, 6, failure="lease already finalized")
        rows = self.desk.inspect("execution")["settlements"]
        self.assertEqual([row["lease"] for row in rows], ["render-lease"])
        self.assertTrue(self.desk.audit()["verified"])

    def test_revocation_limits_future_confirmations_but_returns_completed_receipts(self):
        self.render_running(work=5, span=5)
        self.rotate([{"lease": "render-lease", "scope": vector(4), "endpoint": 6}])
        saved = self.raw("saved-before-revoke", "execution.checkpoint", lease="render-lease",
                         worker="node", certificate=1, at=3, progress=1, artifact="frame-1")
        self.assertEqual(self.desk.submit(saved)["status"], "accepted")
        self.revoke()
        blocked = self.raw("saved-after-revoke", "execution.checkpoint", lease="render-lease",
                           worker="node", certificate=1, at=4, progress=2, artifact="frame-2")
        first = self.desk.submit(blocked)
        self.assertEqual(first, {"status": "rejected",
                                 "reason": "handover revoked; settle under the current fence"})
        # Settlement of the listed lease stays available after revocation.
        settled = self.ack("render-lease", 1, 6)
        self.assertEqual(settled["status"], "acknowledged")
        # Completed receipts replay byte-for-byte, including the recorded rejection.
        self.assertEqual(self.desk.submit(saved), {"status": "accepted",
                                                   "result": {"lease": "render-lease", "checkpoint": 1}})
        self.assertEqual(self.desk.submit(blocked), first)
        self.assertTrue(self.desk.audit()["verified"])

    def test_rotation_validations_and_revocation_lifecycle(self):
        expires = self.render_running(work=8)
        entry = {"lease": "render-lease", "scope": vector(4), "endpoint": expires}
        self.rotate([entry], expected=99, failure="worker credential fence stale")
        self.rotate([{"lease": "ghost", "scope": vector(4), "endpoint": expires}],
                    failure="handover lease not running on worker")
        self.rotate([{"lease": "render-lease", "scope": vector(3), "endpoint": expires}],
                    failure="handover scope must match the lease resource vector")
        self.rotate([{"lease": "render-lease", "scope": vector(4), "endpoint": expires + 1}],
                    failure="handover endpoint outside the lease fence")
        self.rotate([entry], capacity=vector(2),
                    failure="rotated capacity cannot cover continuing leases")
        self.rotate([], failure="handover needs at least one continuing lease")
        self.rotate([entry])
        self.rotate([entry], expected=2, failure="handover already registered")
        self.rotate([entry], handover="h2", failure="worker credential fence stale")
        self.certify(["render", "encode"], expected=2,
                     failure="drain running leases before certificate replacement")
        self.revoke("missing", failure="unknown or unavailable record")
        result = self.revoke()
        self.assertTrue(result["revoked"])
        self.revoke(failure="handover already revoked")
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
