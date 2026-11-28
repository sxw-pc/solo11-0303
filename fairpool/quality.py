"""Measure acknowledged render samples against a numbered inspection target."""
import json

from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "quality"
SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_targets(id TEXT PRIMARY KEY, samples TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_reports(id TEXT PRIMARY KEY, target TEXT NOT NULL REFERENCES quality_targets(id),
    job TEXT NOT NULL REFERENCES results(job), report TEXT NOT NULL);
"""


def samples(values):
    require(isinstance(values, list) and 1 <= len(values) <= 32, "invalid sample count")
    return [integer(value) for value in values]


def target(db, args):
    keys(args, ("target", "samples"))
    identity, expected = token(args["target"]), samples(args["samples"])
    require(not db.execute("SELECT 1 FROM quality_targets WHERE id=?", (identity,)).fetchone(),
            "target already exists")
    checksum = digest(expected)
    db.execute("INSERT INTO quality_targets VALUES (?,?,?)", (identity, encode(expected), checksum))
    return {"target": identity, "samples": expected, "checksum": checksum}


def check(db, args):
    keys(args, ("report", "target", "job", "limit"))
    identity, target_id, job = (token(args[key]) for key in ("report", "target", "job"))
    limit = integer(args["limit"])
    require(not db.execute("SELECT 1 FROM quality_reports WHERE id=?", (identity,)).fetchone(),
            "inspection already exists")
    expected = one(db, "SELECT * FROM quality_targets WHERE id=?", (target_id,))
    actual = one(db, "SELECT lease,output FROM results WHERE job=?", (job,))
    payload = json.loads(actual["output"])
    keys(payload, ("samples",))
    measured, baseline = samples(payload["samples"]), json.loads(expected["samples"])
    require(len(measured) == len(baseline), "target width mismatch")
    errors = [tested - gold for tested, gold in zip(measured, baseline)]
    result = {"report": identity, "target": target_id, "target_checksum": expected["checksum"],
              "job": job, "lease": actual["lease"], "errors": errors, "limit": limit,
              "passed": all(abs(error) <= limit for error in errors)}
    db.execute("INSERT INTO quality_reports VALUES (?,?,?,?)", (identity, target_id, job, encode(result)))
    return result


def read(db, args):
    keys(args, ("report",))
    stored = one(db, "SELECT report FROM quality_reports WHERE id=?", (token(args["report"]),))
    return json.loads(stored["report"])


def inspect(db):
    return {name: rows(db, f"SELECT * FROM {name} ORDER BY id")
            for name in ("quality_targets", "quality_reports")}


COMMANDS = {"target": target, "check": check, "read": read}
