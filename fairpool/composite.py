"""Build numbered grayscale strips from layers that completed on the farm."""
import json

from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "composite"
SCHEMA = """
CREATE TABLE IF NOT EXISTS frame_strips(id TEXT PRIMARY KEY, image TEXT NOT NULL);
"""


def layer(db, job):
    result = one(db, "SELECT lease,output FROM results WHERE job=?", (job,))
    payload = json.loads(result["output"])
    keys(payload, ("pixels", "alpha"))
    pixels, alpha = payload["pixels"], payload["alpha"]
    require(isinstance(pixels, list) and isinstance(alpha, list)
            and 1 <= len(pixels) == len(alpha) <= 32, "invalid strip dimensions")
    for value in pixels + alpha:
        require(integer(value) <= 16, "shade or opacity outside 0 to 16")
    return result["lease"], pixels, alpha


def build(db, args):
    keys(args, ("strip", "layers"))
    identity = token(args["strip"])
    require(not db.execute("SELECT 1 FROM frame_strips WHERE id=?", (identity,)).fetchone(), "strip already exists")
    names = args["layers"]
    require(isinstance(names, list) and 1 <= len(names) <= 4, "one to four layers required")
    names = [token(name) for name in names]
    require(len(set(names)) == len(names), "duplicate layer")
    image, sources = None, []
    for job in names:
        lease, pixels, alpha = layer(db, job)
        if image is None:
            image = [0] * len(pixels)
        require(len(image) == len(pixels), "layer width mismatch")
        image = [(top * coverage + bottom * (16 - coverage)) // 16
                 for bottom, top, coverage in zip(image, pixels, alpha)]
        sources.append({"job": job, "lease": lease})
    result = {"strip": identity, "pixels": image, "sources": sources,
              "checksum": digest([image, sources])}
    db.execute("INSERT INTO frame_strips VALUES (?,?)", (identity, encode(result)))
    return result


def read(db, args):
    keys(args, ("strip",))
    stored = one(db, "SELECT image FROM frame_strips WHERE id=?", (token(args["strip"]),))
    return json.loads(stored["image"])


def inspect(db):
    return {"frame_strips": rows(db, "SELECT * FROM frame_strips ORDER BY id")}


COMMANDS = {"build": build, "read": read}
