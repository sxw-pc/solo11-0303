"""Record benchmark and energy evidence from actual local job settlements."""
import json

from . import admission, execution
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "operations"
SCHEMA = """
CREATE TABLE IF NOT EXISTS benchmarks(
    id TEXT PRIMARY KEY, lease TEXT NOT NULL REFERENCES leases(id), record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meters(
    id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES workers(id), period INTEGER NOT NULL, joules INTEGER NOT NULL,
    UNIQUE(worker,period));
CREATE TABLE IF NOT EXISTS power_quotes(
    id TEXT PRIMARY KEY, record TEXT NOT NULL);
"""


def observe(db, args):
    keys(args, ("observation", "lease"))
    identity, lease_id = token(args["observation"]), token(args["lease"])
    require(not db.execute("SELECT 1 FROM benchmarks WHERE id=?", (identity,)).fetchone(), "observation exists")
    booked = execution.lease(db, lease_id)
    result = one(db, "SELECT * FROM results WHERE lease=?", (lease_id,))
    job = one(db, "SELECT * FROM jobs WHERE id=?", (booked["job"],))
    settlement = one(db, "SELECT * FROM settlements WHERE lease=?", (lease_id,))
    payload = json.loads(result["output"])
    keys(payload, ("format", "units"))
    output_units = integer(payload["units"], 1)
    elapsed = settlement["stop"] - booked["started"]
    require(elapsed > 0, "no elapsed run time")
    record = {"observation": identity, "lease": lease_id, "job": booked["job"], "worker": booked["worker"],
              "format": token(payload["format"]), "units": output_units, "elapsed": elapsed,
              "resources": admission.vector(json.loads(job["resources"])), "proof": digest(payload)}
    db.execute("INSERT INTO benchmarks VALUES (?,?,?)", (identity, lease_id, encode(record)))
    return record


def read_observation(db, args):
    keys(args, ("observation",))
    return json.loads(one(db, "SELECT record FROM benchmarks WHERE id=?", (token(args["observation"]),))["record"])


def reading(db, args):
    keys(args, ("reading", "worker", "period", "joules"))
    identity, worker = token(args["reading"]), token(args["worker"])
    period, joules = integer(args["period"]), integer(args["joules"])
    one(db, "SELECT id FROM workers WHERE id=?", (worker,))
    require(not db.execute("SELECT 1 FROM meters WHERE id=? OR (worker=? AND period=?)",
                           (identity, worker, period)).fetchone(), "reading already recorded")
    db.execute("INSERT INTO meters VALUES (?,?,?,?)", (identity, worker, period, joules))
    return {"reading": identity, "worker": worker, "period": period, "joules": joules}


def power_quote(db, args):
    keys(args, ("quote", "workers", "start", "stop", "budget"))
    identity = token(args["quote"])
    require(not db.execute("SELECT 1 FROM power_quotes WHERE id=?", (identity,)).fetchone(), "quote exists")
    require(isinstance(args["workers"], list) and args["workers"], "workers required")
    start, stop, budget = integer(args["start"]), integer(args["stop"], 1), integer(args["budget"])
    require(start < stop and stop - start <= 64, "invalid quote window")
    workers = sorted(set(token(worker) for worker in args["workers"]))
    used, missing = {}, {}
    for worker in workers:
        one(db, "SELECT id FROM workers WHERE id=?", (worker,))
        readings = {row["period"]: row["joules"] for row in db.execute(
            "SELECT period,joules FROM meters WHERE worker=? AND period>=? AND period<?", (worker, start, stop))}
        used[worker] = sum(readings.values())
        intervals = sorted(set(range(start, stop)) - readings.keys())
        if intervals:
            missing[worker] = intervals
    observed = sum(used.values())
    result = {"quote": identity, "workers": used, "missing": missing, "observed": observed,
              "fits": None if missing else observed <= budget}
    db.execute("INSERT INTO power_quotes VALUES (?,?)", (identity, encode(result)))
    return result


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY id")
            for table in ("benchmarks", "meters", "power_quotes")}


COMMANDS = {"observe": observe, "read-observation": read_observation,
            "reading": reading, "power-quote": power_quote}
