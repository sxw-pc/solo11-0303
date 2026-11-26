"""Resource envelopes, pool-scoped worker credentials and queued work."""
import json
from .store import encode, integer, keys, one, require, rows, token

NAME = "admission"
RESOURCES = ("cpu", "ram", "accelerator")
SCHEMA = """
CREATE TABLE IF NOT EXISTS pools(name TEXT PRIMARY KEY, age_step INTEGER NOT NULL, borrow INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS lanes(
    pool TEXT NOT NULL REFERENCES pools(name), tenant TEXT NOT NULL, weight INTEGER NOT NULL,
    PRIMARY KEY(pool,tenant));
CREATE TABLE IF NOT EXISTS workers(
    id TEXT PRIMARY KEY, pool TEXT NOT NULL REFERENCES pools(name), capacity TEXT NOT NULL,
    capabilities TEXT NOT NULL, certificate INTEGER NOT NULL, active INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
    id TEXT PRIMARY KEY, pool TEXT NOT NULL, tenant TEXT NOT NULL,
    resources TEXT NOT NULL, capability TEXT NOT NULL, work INTEGER NOT NULL,
    checkpoint INTEGER NOT NULL, priority INTEGER NOT NULL, resumable INTEGER NOT NULL,
    enqueued INTEGER NOT NULL, ready_since INTEGER NOT NULL, status TEXT NOT NULL,
    FOREIGN KEY(pool,tenant) REFERENCES lanes(pool,tenant));
"""


def vector(raw):
    keys(raw, RESOURCES)
    values = {key: integer(raw[key]) for key in RESOURCES}
    require(0 < values["cpu"] <= 64 and 0 < values["ram"] <= 256 and values["accelerator"] <= 16,
            "resource vector exceeds supported envelope")
    return values


def configure(db, args):
    keys(args, ("pool", "age_step", "borrow"))
    name = token(args["pool"])
    step, borrow = integer(args["age_step"], 1), integer(args["borrow"])
    require(borrow <= 128, "borrow limit exceeds 128 units")
    require(not db.execute("SELECT 1 FROM pools WHERE name=?", (name,)).fetchone(), "pool configuration sealed")
    db.execute("INSERT INTO pools VALUES (?,?,?)", (name, step, borrow))
    return {"pool": name, "age_step": step, "borrow": borrow}


def lane(db, args):
    keys(args, ("pool", "tenant", "weight"))
    pool, tenant, weight = token(args["pool"]), token(args["tenant"]), integer(args["weight"], 1)
    one(db, "SELECT name FROM pools WHERE name=?", (pool,))
    require(weight <= 32, "weight exceeds 32 credits per round")
    require(not db.execute("SELECT 1 FROM lanes WHERE pool=? AND tenant=?", (pool, tenant)).fetchone(), "lane already configured")
    db.execute("INSERT INTO lanes VALUES (?,?,?)", (pool, tenant, weight))
    return {"lane": tenant, "pool": pool, "weight": weight}


def certify(db, args):
    keys(args, ("worker", "pool", "capacity", "capabilities", "expected", "active"))
    identity, pool = token(args["worker"]), token(args["pool"])
    one(db, "SELECT name FROM pools WHERE name=?", (pool,))
    capacity = vector(args["capacity"])
    require(isinstance(args["capabilities"], list) and type(args["active"]) is bool, "invalid certificate fields")
    tags = sorted(token(tag) for tag in args["capabilities"])
    require(len(tags) == len(set(tags)) and (tags or not args["active"]), "invalid capability set")
    expected = integer(args["expected"])
    current = db.execute("SELECT * FROM workers WHERE id=?", (identity,)).fetchone()
    if current:
        require(current["pool"] == pool and current["certificate"] == expected, "worker credential fence stale")
        require(not db.execute("SELECT 1 FROM leases WHERE worker=? AND status='running'", (identity,)).fetchone(),
                "drain running leases before certificate replacement")
    else:
        require(expected == 0, "new certificate must start at zero")
    db.execute("""INSERT INTO workers VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
               capacity=excluded.capacity,capabilities=excluded.capabilities,
               certificate=excluded.certificate,active=excluded.active""",
               (identity, pool, encode(capacity), encode(tags), expected + 1, args["active"]))
    return {"worker": identity, "certificate": expected + 1, "active": args["active"]}


def accept(db, args):
    keys(args, ("job", "pool", "tenant", "resources", "capability", "work", "priority", "resumable", "at"))
    identity, pool, tenant = (token(args[key]) for key in ("job", "pool", "tenant"))
    one(db, "SELECT * FROM lanes WHERE pool=? AND tenant=?", (pool, tenant))
    require(not db.execute("SELECT 1 FROM jobs WHERE id=?", (identity,)).fetchone(), "job identity already queued")
    demand = vector(args["resources"])
    tag, work = token(args["capability"]), integer(args["work"], 1)
    require(args["resumable"] is not False or work <= 32, "nonresumable work exceeds maximum slice")
    priority, at = integer(args["priority"]), integer(args["at"])
    require(priority <= 9 and type(args["resumable"]) is bool, "invalid work policy")
    fits = any(tag in json.loads(worker["capabilities"]) and covers(json.loads(worker["capacity"]), demand)
               for worker in db.execute("SELECT * FROM workers WHERE pool=? AND active=1", (pool,)))
    require(fits, "no certified worker shape for job")
    db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,0,?,?,?,?,'queued')",
               (identity, pool, tenant, encode(demand), tag, work, priority, args["resumable"], at, at))
    return {"queued": identity, "pool": pool, "tenant": tenant}


def covers(capacity, demand):
    return all(capacity[resource] >= demand[resource] for resource in RESOURCES)


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("pools", "name"), ("lanes", "pool,tenant"), ("workers", "id"), ("jobs", "id"))}


COMMANDS = {"pool": configure, "lane": lane, "certify": certify, "submit": accept}
