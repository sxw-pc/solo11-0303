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
CREATE TABLE IF NOT EXISTS handovers(
    id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES workers(id),
    successor INTEGER NOT NULL, at INTEGER NOT NULL, revoked INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS handover_entries(
    handover TEXT NOT NULL REFERENCES handovers(id), lease TEXT PRIMARY KEY REFERENCES leases(id),
    scope TEXT NOT NULL, endpoint INTEGER NOT NULL);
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


def handover_binding(db, lease):
    """Return the active handover row binding a running lease, or None.

    A retired certificate keeps authority only over leases explicitly listed on
    the handover that retired it, and only for as long as that handover stands.
    """
    return db.execute("""SELECT h.*, he.endpoint FROM handovers h
                         JOIN handover_entries he ON he.handover=h.id
                         WHERE he.lease=?""", (lease,)).fetchone()


def rotate(db, args):
    from . import execution

    keys(args, ("worker", "pool", "expected", "capacity", "capabilities", "active", "handover", "leases"))
    identity, pool = token(args["worker"]), token(args["pool"])
    worker = one(db, "SELECT * FROM workers WHERE id=?", (identity,))
    require(worker["pool"] == pool, "worker belongs to a different pool")
    expected = integer(args["expected"])
    require(worker["certificate"] == expected, "worker credential fence stale")
    capacity = vector(args["capacity"])
    require(isinstance(args["capabilities"], list) and type(args["active"]) is bool, "invalid certificate fields")
    tags = sorted(token(tag) for tag in args["capabilities"])
    require(len(tags) == len(set(tags)) and (tags or not args["active"]), "invalid capability set")
    handover_id = token(args["handover"])
    require(not db.execute("SELECT 1 FROM handovers WHERE id=?", (handover_id,)).fetchone(), "handover already registered")
    require(isinstance(args["leases"], list), "handover must list leases")
    clock_row = db.execute("SELECT at FROM clocks WHERE pool=?", (pool,)).fetchone()
    now = 0 if clock_row is None else clock_row["at"]
    live = {attempt["id"]: attempt for attempt in execution.live_for_worker(db, identity)}
    entries, seen = [], set()
    for entry in args["leases"]:
        keys(entry, ("lease", "scope", "endpoint"))
        lease_id = token(entry["lease"])
        attempt = live.get(lease_id)
        require(attempt is not None, "handover lease not running on worker")
        require(attempt["certificate"] == expected, "handover lease bound to another credential")
        require(lease_id not in seen, "handover lists a lease twice")
        seen.add(lease_id)
        scope = vector(entry["scope"])
        require(scope == attempt["demand"], "handover scope must match the lease resource vector")
        endpoint = integer(entry["endpoint"])
        require(now <= endpoint <= attempt["expires"], "handover endpoint outside the lease fence")
        entries.append((lease_id, scope, endpoint))
    require(entries, "handover needs at least one continuing lease")
    # The successor credential runs on the same machine: every continuing lease
    # already occupies part of its real capacity. Reject an envelope that cannot
    # hold them so parallel credentials never count as two machines.
    for resource in RESOURCES:
        used = sum(entry[1][resource] for entry in entries)
        require(capacity[resource] >= used, "rotated capacity cannot cover continuing leases")
    successor = expected + 1
    db.execute("INSERT INTO handovers VALUES (?,?,?,?,0)", (handover_id, identity, successor, now))
    db.executemany("INSERT INTO handover_entries VALUES (?,?,?,?)",
                   ((handover_id, lease_id, encode(scope), endpoint) for lease_id, scope, endpoint in entries))
    db.execute("""INSERT INTO workers VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
               capacity=excluded.capacity,capabilities=excluded.capabilities,
               certificate=excluded.certificate,active=excluded.active""",
               (identity, pool, encode(capacity), encode(tags), successor, args["active"]))
    return {"worker": identity, "certificate": successor, "previous": expected, "active": args["active"],
            "handover": handover_id, "leases": sorted(lease_id for lease_id, _, _ in entries)}


def revoke(db, args):
    keys(args, ("handover",))
    handover_id = token(args["handover"])
    handover = one(db, "SELECT * FROM handovers WHERE id=?", (handover_id,))
    require(not handover["revoked"], "handover already revoked")
    db.execute("UPDATE handovers SET revoked=1 WHERE id=?", (handover_id,))
    entries = rows(db, "SELECT lease,endpoint FROM handover_entries WHERE handover=? ORDER BY lease", (handover_id,))
    return {"handover": handover_id, "worker": handover["worker"], "revoked": True,
            "leases": [entry["lease"] for entry in entries]}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("pools", "name"), ("lanes", "pool,tenant"), ("workers", "id"), ("jobs", "id"),
                                 ("handovers", "id"), ("handover_entries", "handover,lease"))}


COMMANDS = {"pool": configure, "lane": lane, "certify": certify, "submit": accept,
            "rotate": rotate, "revoke": revoke}
