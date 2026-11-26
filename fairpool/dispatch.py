"""Worker-local vector packing and pool-wide weighted deficit with bounded aging."""
import itertools
import json
from . import admission
from .store import encode, integer, keys, one, require, rows, token

NAME = "dispatch"
SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds(pool TEXT PRIMARY KEY REFERENCES pools(name), at INTEGER NOT NULL,
    number INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS clocks(pool TEXT PRIMARY KEY REFERENCES pools(name), at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS balances(pool TEXT NOT NULL, tenant TEXT NOT NULL, units INTEGER NOT NULL,
    PRIMARY KEY(pool,tenant), FOREIGN KEY(pool,tenant) REFERENCES lanes(pool,tenant));
CREATE TABLE IF NOT EXISTS warrants(
    id TEXT PRIMARY KEY, pool TEXT NOT NULL REFERENCES pools(name), contract TEXT NOT NULL,
    authority TEXT NOT NULL, expires INTEGER NOT NULL, used INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS allocations(
    id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES workers(id), job TEXT REFERENCES jobs(id),
    at INTEGER NOT NULL, result TEXT NOT NULL, basis TEXT NOT NULL);
"""
AUTHORITY = {"reserved-continuity": "capacity_steward", "urgent-transfer": "dispatch_commander"}
CREDIT_CAP = 4096


def authorized(db, args):
    keys(args, ("warrant", "pool", "contract", "authority", "expires"))
    identity, pool, contract, authority = (token(args[field]) for field in ("warrant", "pool", "contract", "authority"))
    require(AUTHORITY.get(contract) == authority, "authority cannot issue this warrant")
    one(db, "SELECT name FROM pools WHERE name=?", (pool,))
    require(not db.execute("SELECT 1 FROM warrants WHERE id=?", (identity,)).fetchone(), "warrant already exists")
    db.execute("INSERT INTO warrants VALUES (?,?,?,?,?,0)", (identity, pool, contract, authority, integer(args["expires"], 1)))
    return {"warrant": identity, "contract": contract}


def clock(db, pool):
    row = db.execute("SELECT at FROM clocks WHERE pool=?", (pool,)).fetchone()
    return 0 if row is None else row["at"]


def observe_time(db, pool, at):
    require(at >= clock(db, pool), "pool logical time moved backwards")
    db.execute("INSERT INTO clocks VALUES (?,?) ON CONFLICT(pool) DO UPDATE SET at=excluded.at", (pool, at))


def tick(db, args):
    keys(args, ("pool", "at"))
    pool, at = token(args["pool"]), integer(args["at"])
    one(db, "SELECT * FROM pools WHERE name=?", (pool,))
    prior = db.execute("SELECT * FROM rounds WHERE pool=?", (pool,)).fetchone()
    require(prior is None or at > prior["at"], "pool rounds must advance in time")
    observe_time(db, pool, at)
    number = 1 if prior is None else prior["number"] + 1
    db.execute("INSERT INTO rounds VALUES (?,?,?) ON CONFLICT(pool) DO UPDATE SET at=excluded.at,number=excluded.number",
               (pool, at, number))
    for lane in db.execute("SELECT * FROM lanes WHERE pool=? ORDER BY tenant", (pool,)):
        eligible = db.execute("SELECT 1 FROM jobs WHERE pool=? AND tenant=? AND status='queued' AND ready_since<=?",
                              (pool, lane["tenant"], at)).fetchone()
        credit = lane["weight"] if eligible else 0
        db.execute("""INSERT INTO balances VALUES (?,?,?) ON CONFLICT(pool,tenant) DO UPDATE SET
                   units=CASE WHEN ? THEN min(?,units+excluded.units) ELSE min(0,units) END""",
                   (pool, lane["tenant"], credit, bool(eligible), CREDIT_CAP))
    return {"pool": pool, "round": number, "at": at,
            "balances": rows(db, "SELECT tenant,units FROM balances WHERE pool=? ORDER BY tenant", (pool,))}


def unit_cost(resources):
    return max(resources["cpu"], (resources["ram"] + 3) // 4, resources["accelerator"] * 4)


def free_vector(capacity, leases):
    return {resource: capacity[resource] - sum(lease["demand"][resource] for lease in leases)
            for resource in admission.RESOURCES}


def victims_for(job, demand, capacity, leases, now, contract):
    if admission.covers(free_vector(capacity, leases), demand):
        return ()
    if contract != "urgent-transfer" or job["priority"] < 7:
        return None
    eligible = [lease for lease in leases if lease["priority"] < job["priority"] and
                lease["resumable"] and lease["saved"] > lease["base"]]
    best = None
    # The worker has a hard concurrent lease bound. Test joint fit across all resource dimensions.
    for count in range(1, len(eligible) + 1):
        for group in itertools.combinations(eligible, count):
            ids = tuple(lease["id"] for lease in group)
            if not admission.covers(free_vector(capacity, [lease for lease in leases if lease["id"] not in ids]), demand):
                continue
            discarded = sum(max(0, now - lease["started"] - (lease["saved"] - lease["base"])) for lease in group)
            key = (discarded, count, sum(lease["priority"] for lease in group), ids)
            if best is None or key < best:
                best = key
    return None if best is None else best[-1]


def claim(db, args):
    from . import execution

    keys(args, ("claim", "worker", "certificate", "warrant", "slice"))
    identity, worker_id = token(args["claim"]), token(args["worker"])
    worker = one(db, "SELECT * FROM workers WHERE id=?", (worker_id,))
    require(worker["active"] and worker["certificate"] == integer(args["certificate"], 1), "wrong scoped worker certificate")
    require(not db.execute("SELECT 1 FROM allocations WHERE id=?", (identity,)).fetchone(), "claim already used")
    pool = one(db, "SELECT * FROM pools WHERE name=?", (worker["pool"],))
    at = one(db, "SELECT at FROM rounds WHERE pool=?", (pool["name"],))["at"]
    require(at == clock(db, pool["name"]), "advance dispatch round to pool logical time")
    span = integer(args["slice"], 1)
    require(span <= 32, "slice exceeds 32 ticks")
    contract = "reserved-continuity"
    if args["warrant"] is not None:
        warrant = one(db, "SELECT * FROM warrants WHERE id=?", (token(args["warrant"]),))
        require(warrant["pool"] == pool["name"] and not warrant["used"] and at < warrant["expires"], "warrant unavailable")
        contract = warrant["contract"]
    capacity = json.loads(worker["capacity"])
    capabilities = set(json.loads(worker["capabilities"]))
    leases = execution.live_for_worker(db, worker_id)
    require(all(at < lease["expires"] for lease in leases), "reap expired worker leases before claiming")
    candidates, blocked = [], {}
    for job in db.execute("""SELECT j.*, coalesce(b.units,0) AS units FROM jobs j
            LEFT JOIN balances b USING(pool,tenant) WHERE j.pool=? AND j.status='queued' AND j.ready_since<=?
            ORDER BY j.id""", (pool["name"], at)):
        demand = json.loads(job["resources"])
        if job["capability"] not in capabilities or not admission.covers(capacity, demand):
            blocked[job["id"]] = "worker_scope"
            continue
        aging = (at - job["ready_since"]) // pool["age_step"]
        duration = min(span, job["work"] - job["checkpoint"])
        if not job["resumable"] and duration < job["work"]:
            blocked[job["id"]] = "slice_too_short"
            continue
        price = unit_cost(demand) * duration
        credit_floor = min(aging, pool["borrow"])
        if price > job["units"] + credit_floor:
            blocked[job["id"]] = "deficit"
            continue
        victims = victims_for(job, demand, capacity, leases, at, contract)
        if victims is None:
            blocked[job["id"]] = "vector_capacity"
            continue
        if len(leases) - len(victims) >= execution.CONCURRENCY_LIMIT:
            blocked[job["id"]] = "worker_lease_count"
            continue
        order = (-(job["priority"] + aging), -job["units"], job["ready_since"], job["id"])
        candidates.append((order, job, victims, price, duration))
    if not candidates:
        db.execute("INSERT INTO allocations VALUES (?,?,NULL,?,'deferred',?)", (identity, worker_id, at, encode(blocked)))
        return {"claim": identity, "decision": "deferred", "blocked": blocked}
    _, job, victims, price, duration = min(candidates, key=lambda item: item[0])
    settlements = [execution.end(db, execution.lease(db, victim), at, "preempted") for victim in victims]
    if victims:
        db.execute("UPDATE warrants SET used=1 WHERE id=?", (args["warrant"],))
    db.execute("""INSERT INTO balances VALUES (?,?,?) ON CONFLICT(pool,tenant) DO UPDATE SET units=units+excluded.units""",
               (job["pool"], job["tenant"], -price))
    basis = {"victims": victims, "price": price, "contract": contract}
    db.execute("INSERT INTO allocations VALUES (?,?,?,?,'leased',?)", (identity, worker_id, job["id"], at, encode(basis)))
    attempt = execution.start(db, identity, worker, job, at, duration, price)
    return {"claim": identity, "decision": "leased", "job": job["id"], "attempt": attempt,
            "price": price, "preempted": list(victims), "preemption_settlements": settlements,
            "expires": at + duration,
            "resume_from": job["checkpoint"], "artifact": execution.resume_artifact(db, job)}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("rounds", "pool"), ("clocks", "pool"), ("balances", "pool,tenant"), ("warrants", "id"), ("allocations", "id"))}


COMMANDS = {"tick": tick, "warrant": authorized, "claim": claim}
