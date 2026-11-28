"""Collect locally produced work fragments and deliver numbered bundles."""
import json

from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "delivery"
SCHEMA = """
CREATE TABLE IF NOT EXISTS fragments(
    id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES results(job), stream TEXT NOT NULL,
    start INTEGER NOT NULL, stop INTEGER NOT NULL, content TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bundles(
    id TEXT PRIMARY KEY, stream TEXT NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL,
    manifest TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mirrors(id TEXT PRIMARY KEY, capacity INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS mirrored(
    mirror TEXT NOT NULL REFERENCES mirrors(id), fragment TEXT NOT NULL REFERENCES fragments(id),
    PRIMARY KEY(mirror,fragment));
"""


def publish(db, args):
    keys(args, ("fragment", "job"))
    identity, job = token(args["fragment"]), token(args["job"])
    result = one(db, "SELECT output,lease FROM results WHERE job=?", (job,))
    output = json.loads(result["output"])
    keys(output, ("stream", "start", "stop", "samples"))
    stream = token(output["stream"])
    start, stop = integer(output["start"]), integer(output["stop"], 1)
    require(isinstance(output["samples"], list) and stop > start and len(output["samples"]) == stop-start,
            "samples must cover the declared interval")
    require(not db.execute("SELECT 1 FROM fragments WHERE id=?", (identity,)).fetchone(), "fragment already published")
    checksum = digest(output)
    db.execute("INSERT INTO fragments VALUES (?,?,?,?,?,?,?)", (identity, job, stream, start, stop, result["output"], checksum))
    return {"fragment": identity, "job": job, "lease": result["lease"], "checksum": checksum}


def pack(db, args):
    keys(args, ("bundle", "stream", "start", "stop", "fragments"))
    identity, stream = token(args["bundle"]), token(args["stream"])
    start, stop = integer(args["start"]), integer(args["stop"], 1)
    require(isinstance(args["fragments"], list) and bool(args["fragments"]) and stop > start, "empty bundle")
    require(not db.execute("SELECT 1 FROM bundles WHERE id=?", (identity,)).fetchone(), "bundle already packed")
    cursor, manifest = start, []
    for identity_fragment in args["fragments"]:
        row = one(db, "SELECT * FROM fragments WHERE id=?", (token(identity_fragment),))
        require(row["stream"] == stream and row["start"] == cursor and row["stop"] <= stop,
                "fragments must form a contiguous stream")
        cursor = row["stop"]
        manifest.append({k: row[k] for k in ("id", "job", "start", "stop", "checksum")})
    require(cursor == stop, "bundle has an uncovered interval")
    checksum = digest([stream, start, stop, manifest])
    db.execute("INSERT INTO bundles VALUES (?,?,?,?,?,?)", (identity, stream, start, stop, encode(manifest), checksum))
    return {"bundle": identity, "checksum": checksum, "fragments": manifest}


def read_bundle(db, args):
    keys(args, ("bundle",))
    bundle = dict(one(db, "SELECT * FROM bundles WHERE id=?", (token(args["bundle"]),)))
    bundle["manifest"] = json.loads(bundle["manifest"])
    return bundle


def mirror(db, args):
    keys(args, ("mirror", "capacity"))
    identity, capacity = token(args["mirror"]), integer(args["capacity"], 1)
    require(not db.execute("SELECT 1 FROM mirrors WHERE id=?", (identity,)).fetchone(), "mirror already configured")
    db.execute("INSERT INTO mirrors VALUES (?,?)", (identity, capacity))
    return {"mirror": identity, "capacity": capacity}


def mirror_write(db, args):
    keys(args, ("mirror", "fragment"))
    identity, fragment = token(args["mirror"]), token(args["fragment"])
    machine = one(db, "SELECT * FROM mirrors WHERE id=?", (identity,))
    row = one(db, "SELECT * FROM fragments WHERE id=?", (fragment,))
    used = db.execute("""SELECT coalesce(sum(f.stop-f.start),0) FROM mirrored m
                         JOIN fragments f ON f.id=m.fragment WHERE m.mirror=?""", (identity,)).fetchone()[0]
    prior = db.execute("SELECT 1 FROM mirrored WHERE mirror=? AND fragment=?", (identity, fragment)).fetchone()
    require(prior or used + row["stop"] - row["start"] <= machine["capacity"], "mirror capacity exhausted")
    db.execute("INSERT OR IGNORE INTO mirrored VALUES (?,?)", (identity, fragment))
    return {"mirror": identity, "fragment": fragment, "checksum": row["checksum"]}


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY {order}")
            for table, order in (("fragments", "id"), ("bundles", "id"), ("mirrors", "id"), ("mirrored", "mirror,fragment"))}


COMMANDS = {"publish": publish, "pack": pack, "read-bundle": read_bundle,
            "mirror": mirror, "copy": mirror_write}
