"""Fenced leases, checkpoint progression and exactly-once resource settlement."""
import json
from .store import encode, integer, keys, one, require, rows, token

NAME = "execution"
CONCURRENCY_LIMIT = 12
SCHEMA = """
CREATE TABLE IF NOT EXISTS leases(
    id TEXT PRIMARY KEY REFERENCES allocations(id), job TEXT NOT NULL REFERENCES jobs(id),
    worker TEXT NOT NULL REFERENCES workers(id), certificate INTEGER NOT NULL,
    attempt INTEGER NOT NULL, started INTEGER NOT NULL, expires INTEGER NOT NULL,
    base INTEGER NOT NULL, saved INTEGER NOT NULL, seen INTEGER NOT NULL, reserved INTEGER NOT NULL,
    status TEXT NOT NULL, UNIQUE(job,attempt));
CREATE UNIQUE INDEX IF NOT EXISTS one_live_job ON leases(job) WHERE status='running';
CREATE TABLE IF NOT EXISTS checkpoints(
    lease TEXT NOT NULL REFERENCES leases(id), progress INTEGER NOT NULL,
    at INTEGER NOT NULL, artifact TEXT NOT NULL, PRIMARY KEY(lease,progress));
CREATE TABLE IF NOT EXISTS settlements(
    lease TEXT PRIMARY KEY REFERENCES leases(id), stop INTEGER NOT NULL, charged INTEGER NOT NULL,
    refund INTEGER NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS results(
    job TEXT PRIMARY KEY REFERENCES jobs(id), lease TEXT NOT NULL REFERENCES leases(id),
    output TEXT NOT NULL, at INTEGER NOT NULL);
"""


def lease(db, identity):
    return one(db, "SELECT * FROM leases WHERE id=?", (identity,))


def live_for_worker(db, worker):
    live = rows(db, """SELECT l.*, j.priority,j.resumable,j.resources FROM leases l JOIN jobs j ON j.id=l.job
                WHERE l.worker=? AND l.status='running' ORDER BY l.id""", (worker,))
    for row in live:
        row["demand"] = json.loads(row["resources"])
    return live


def resume_artifact(db, job):
    if not job["checkpoint"]:
        return None
    latest = one(db, """SELECT c.artifact FROM checkpoints c JOIN leases l ON l.id=c.lease
                       WHERE l.job=? AND c.progress=? ORDER BY l.attempt DESC LIMIT 1""",
                 (job["id"], job["checkpoint"]))
    return latest["artifact"]


def start(db, identity, worker, job, at, duration, reserved):
    attempt = db.execute("SELECT count(*)+1 FROM leases WHERE job=?", (job["id"],)).fetchone()[0]
    saved = job["checkpoint"]
    db.execute("INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,'running')",
               (identity, job["id"], worker["id"], worker["certificate"], attempt, at, at + duration, saved, saved, at, reserved))
    db.execute("UPDATE jobs SET status='running' WHERE id=?", (job["id"],))
    return attempt


def end(db, attempt, at, reason):
    from .dispatch import CREDIT_CAP, unit_cost

    require(attempt["status"] == "running", "lease already finalized")
    require(attempt["seen"] <= at, "time precedes recorded checkpoint")
    job = one(db, "SELECT * FROM jobs WHERE id=?", (attempt["job"],))
    stop = min(at, attempt["expires"])
    charge = (stop - attempt["started"]) * unit_cost(json.loads(job["resources"]))
    refund = attempt["reserved"] - charge
    db.execute("INSERT INTO settlements VALUES (?,?,?,?,?)", (attempt["id"], stop, charge, refund, reason))
    db.execute("UPDATE balances SET units=min(?,units+?) WHERE pool=? AND tenant=?",
               (CREDIT_CAP, refund, job["pool"], job["tenant"]))
    db.execute("UPDATE leases SET status=? WHERE id=?", (reason, attempt["id"]))
    state = "done" if reason == "acknowledged" else "queued"
    saved = attempt["saved"] if job["resumable"] else 0
    db.execute("UPDATE jobs SET status=?,checkpoint=?,ready_since=? WHERE id=?", (state, saved, at, job["id"]))
    return {"lease": attempt["id"], "status": reason, "charged": charge, "refund": refund,
            "resume_from": saved, "stop": stop}


def owned(db, args):
    from .dispatch import observe_time

    active = lease(db, token(args["lease"]))
    require(active["status"] == "running", "lease already finalized")
    require(active["worker"] == token(args["worker"]) and active["certificate"] == integer(args["certificate"], 1),
            "wrong lease owner or credential")
    at = integer(args["at"])
    require(active["seen"] <= at <= active["expires"], "outside lease time fence")
    pool = one(db, "SELECT pool FROM workers WHERE id=?", (active["worker"],))["pool"]
    observe_time(db, pool, at)
    return active, at


def checkpoint(db, args):
    keys(args, ("lease", "worker", "certificate", "at", "progress", "artifact"))
    active, at = owned(db, args)
    job = one(db, "SELECT * FROM jobs WHERE id=?", (active["job"],))
    progress, artifact = integer(args["progress"]), token(args["artifact"])
    require(at < active["expires"] and job["resumable"], "checkpoint unavailable")
    require(active["saved"] < progress < job["work"] and progress - active["base"] <= at - active["started"],
            "checkpoint progress unsupported by elapsed work")
    db.execute("INSERT INTO checkpoints VALUES (?,?,?,?)", (active["id"], progress, at, artifact))
    db.execute("UPDATE leases SET saved=?,seen=? WHERE id=?", (progress, at, active["id"]))
    return {"lease": active["id"], "checkpoint": progress}


def acknowledge(db, args):
    keys(args, ("lease", "worker", "certificate", "at", "output"))
    active, at = owned(db, args)
    job = one(db, "SELECT * FROM jobs WHERE id=?", (active["job"],))
    require(at - active["started"] >= job["work"] - active["base"], "completion not yet earned")
    result = end(db, active, at, "acknowledged")
    db.execute("INSERT INTO results VALUES (?,?,?,?)", (active["job"], active["id"], encode(args["output"]), at))
    db.execute("UPDATE jobs SET checkpoint=work WHERE id=?", (job["id"],))
    return {**result, "job": active["job"], "output": args["output"]}


def reap(db, args):
    from .dispatch import observe_time

    keys(args, ("pool", "at"))
    pool, at = token(args["pool"]), integer(args["at"])
    one(db, "SELECT * FROM pools WHERE name=?", (pool,))
    observe_time(db, pool, at)
    ended = []
    active = list(db.execute("""SELECT l.* FROM leases l JOIN jobs j ON l.job=j.id
                             WHERE j.pool=? AND l.status='running' AND l.expires<? ORDER BY l.id""", (pool, at)))
    for attempt in active:
        ended.append(end(db, attempt, at, "expired"))
    return {"pool": pool, "expired": ended}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("leases", "id"), ("checkpoints", "lease,progress"), ("settlements", "lease"), ("results", "job"))}


COMMANDS = {"checkpoint": checkpoint, "ack": acknowledge, "reap": reap}
