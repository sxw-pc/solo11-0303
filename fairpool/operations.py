"""Record benchmark and energy evidence from actual local job settlements.

Beyond the original work observations and aggregate power quotes this module
provides the local clock-attribution review: a worker machine's physical
sub-meter samples are placed on the pool timeline through one globally
consistent clock mapping per machine, and every meter increment is signed onto
the job it belongs to under *all* feasible mappings.  Increments whose owner is
not invariant across the feasible mappings stay in an explicit unassigned share
so that energy is never double counted.
"""
import json

from . import admission, execution
from .store import Rejected, digest, encode, integer, keys, one, require, rows, token

NAME = "operations"
SCHEMA = """
CREATE TABLE IF NOT EXISTS benchmarks(
    id TEXT PRIMARY KEY, lease TEXT NOT NULL REFERENCES leases(id), record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meters(
    id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES workers(id), period INTEGER NOT NULL, joules INTEGER NOT NULL,
    UNIQUE(worker,period));
CREATE TABLE IF NOT EXISTS power_quotes(
    id TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sync_points(
    id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES workers(id),
    local_tick INTEGER, pool_tick INTEGER, offsets TEXT NOT NULL,
    trusted INTEGER NOT NULL, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attribution_slips(
    id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES workers(id),
    issuance TEXT NOT NULL, mappings TEXT NOT NULL, record TEXT NOT NULL);
"""

# Field-name aliases keep the review operable from the numbered receipts and
# from callers that use the domain vocabulary of the task brief.
SYNC_ID_FIELDS = ("sync", "sync_id", "sync-point", "sync_point", "id")
WORKER_FIELDS = ("worker", "worker_id", "worker_ref", "machine", "machine_id",
                 "cabinet", "cabinet_id", "slot")
LOCAL_FIELDS = ("local", "local_tick", "local_period", "local_time", "local_index",
                "meter_tick", "meter_period", "meter_time", "meter_index",
                "meter_clock", "local_clock", "reading_period")
POOL_FIELDS = ("pool", "pool_tick", "pool_time", "pool_clock", "pool_index",
               "pool_t", "global_tick", "clock", "at")
OFFSET_SET_FIELDS = ("offsets", "candidates", "candidate_offsets", "possible_offsets",
                     "allowed_offsets", "offset_range", "offset_set", "range", "mappings",
                     "mapping")
OFFSET_FIELDS = ("offset", "delta", "shift")
OFFSET_MIN_FIELDS = ("offset_min", "min_offset", "offset_low")
OFFSET_MAX_FIELDS = ("offset_max", "max_offset", "offset_high")
TRUSTED_FIELDS = ("trusted", "is_trusted", "trusted_sync", "verified", "verified_sync",
                  "certified", "independently_verified", "secure")
SLIP_ID_FIELDS = ("attribution", "attribution_id", "slip", "slip_id", "order",
                  "order_id", "id")
SYNC_REF_FIELDS = ("syncs", "sync_ids", "sync", "sync_id", "evidence", "evidence_ids")
READING_REF_FIELDS = ("readings", "reading_ids", "samples", "meter_readings", "entries")
QUOTE_REF_FIELDS = ("quote", "quote_id", "price_quote", "tag", "quote_ref")
MODE_FIELDS = ("mode", "policy", "kind", "issuance", "signing")


def pick_field(args, names, default=None):
    """Return the first present, non-None field from ``names``."""
    for name in names:
        if isinstance(args, dict) and name in args and args[name] is not None:
            return args[name]
    return default


def signed_integer(value, label="offset"):
    require(type(value) is int and -(2 ** 62) <= value <= 2 ** 62,
            f"{label} out of range")
    return value


def optional_tick(args, names):
    raw = pick_field(args, names)
    return None if raw is None else signed_integer(raw, "clock tick")


def as_int_set(raw, label="offsets"):
    if isinstance(raw, dict):
        for key in ("offsets", "candidates", "values", "list"):
            if key in raw:
                return as_int_set(raw[key], label)
        if "offset" in raw or "delta" in raw:
            return [signed_integer(raw.get("offset", raw.get("delta")), label)]
        raise Rejected(f"{label} mapping must contain offset values")
    if isinstance(raw, (list, tuple)):
        require(bool(raw), f"{label} must not be empty")
        values = []
        for item in raw:
            if isinstance(item, dict):
                values.extend(as_int_set(item, label))
            else:
                values.append(signed_integer(item, label))
        return sorted(set(values))
    if type(raw) is int:
        return [signed_integer(raw, label)]
    raise Rejected(f"{label} must be a list of integer offsets")


def as_trusted(raw):
    if raw is None:
        return False
    if type(raw) is bool:
        return raw
    if raw in (0, 1):
        return bool(raw)
    raise Rejected("trusted flag must be boolean")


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


def read_reading(db, args):
    identity = token(pick_field(args, ("reading", "reading_id", "id")))
    row = one(db, "SELECT * FROM meters WHERE id=?", (identity,))
    return {"reading": row["id"], "worker": row["worker"], "period": row["period"], "joules": row["joules"]}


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


def read_quote(db, args):
    identity = token(pick_field(args, ("quote", "quote_id", "id")))
    return json.loads(one(db, "SELECT record FROM power_quotes WHERE id=?", (identity,))["record"])


# ---------------------------------------------------------------------------
# Clock sync evidence
# ---------------------------------------------------------------------------

def sync_point(db, args):
    """Register one clock-sync observation for a machine's sub-meter.

    A point correspondence ``(local, pool)`` states that meter tick ``local``
    lines up with pool tick ``pool`` under the mapping
    ``pool_interval = local_period + offset``, so its admissible offset is
    ``pool - local``.  A delayed/ambiguous observation may instead carry an
    explicit ``offsets`` candidate set (for example ``[0, 1]``).  ``trusted``
    marks an independently verified sync point whose constraint is hard
    evidence for complete attribution.
    """
    identity = token(pick_field(args, SYNC_ID_FIELDS))
    worker_id = token(pick_field(args, WORKER_FIELDS))
    one(db, "SELECT id FROM workers WHERE id=?", (worker_id,))
    require(not db.execute("SELECT 1 FROM sync_points WHERE id=?", (identity,)).fetchone(),
            "sync observation exists")
    local = optional_tick(args, LOCAL_FIELDS)
    pool = optional_tick(args, POOL_FIELDS)
    explicit_offset = pick_field(args, OFFSET_FIELDS)
    offset_set_raw = pick_field(args, OFFSET_SET_FIELDS)
    trusted = as_trusted(pick_field(args, TRUSTED_FIELDS, False))

    if offset_set_raw is not None:
        offsets = as_int_set(offset_set_raw, "sync offsets")
    elif explicit_offset is not None:
        offsets = [signed_integer(explicit_offset, "sync offset")]
    elif local is not None and pool is not None:
        offsets = [pool - local]
    else:
        require(False, "sync point needs local/pool ticks or feasible offsets")

    meter_ref = pick_field(args, ("meter", "meter_id", "reading", "reading_id"))
    if meter_ref is not None:
        meter_row = db.execute("SELECT worker FROM meters WHERE id=?", (token(meter_ref),)).fetchone()
        if meter_row is not None:
            require(meter_row["worker"] == worker_id, "sync meter belongs to another worker")

    record = {"sync": identity, "worker": worker_id, "local": local, "pool": pool,
              "pair_offset": (pool - local) if (local is not None and pool is not None) else None,
              "offsets": offsets, "trusted": trusted,
              "meter": token(meter_ref) if meter_ref is not None and isinstance(meter_ref, str) else None}
    db.execute("INSERT INTO sync_points VALUES (?,?,?,?,?,?,?)",
               (identity, worker_id, local, pool, encode(offsets), 1 if trusted else 0, encode(record)))
    return record


def load_syncs(db, worker_id, refs=None):
    rows = db.execute("SELECT * FROM sync_points WHERE worker=? ORDER BY id", (worker_id,)).fetchall()
    syncs = []
    for row in rows:
        if refs is not None and row["id"] not in refs:
            continue
        record = json.loads(row["record"])
        record["_constraints"] = json.loads(row["offsets"])
        syncs.append(record)
    return syncs


def resolve_mappings(db, worker_id, args):
    """Resolve the single global feasible offset set for one machine.

    The review explains the whole dataset with one mapping per machine, so the
    candidate offsets are a single global set rather than per-sample alignments.
    Evidence is combined in layers:

    * an explicit ``offsets`` bound on the review states the known possible
      relative alignments (the conservative universe, e.g. ``[0, 1]``);
    * independently verified sync points are hard pins: agreeing pins narrow
      the universe to one offset and unlock complete attribution, while
      conflicting verified pins are a business rejection;
    * unverified sync observations are recorded as evidence and, when no
      stronger bound exists, supply the candidate set themselves.

    The feasible set is the intersection of the universe with every verified
    pin; an empty intersection means the evidence cannot be explained by one
    machine mapping and is rejected instead of picking a local alignment.
    """
    explicit_raw = pick_field(args, OFFSET_SET_FIELDS)
    explicit_offset = pick_field(args, OFFSET_FIELDS)
    offset_min = optional_tick(args, OFFSET_MIN_FIELDS)
    offset_max = optional_tick(args, OFFSET_MAX_FIELDS)
    explicit = None
    if explicit_raw is not None:
        explicit = set(as_int_set(explicit_raw, "offsets"))
    elif explicit_offset is not None:
        explicit = {signed_integer(explicit_offset, "offset")}
    elif offset_min is not None or offset_max is not None:
        require(offset_min is not None and offset_max is not None,
                "offset range needs both bounds")
        require(offset_min <= offset_max and offset_max - offset_min <= 64,
                "invalid offset range")
        explicit = set(range(offset_min, offset_max + 1))

    refs_raw = pick_field(args, SYNC_REF_FIELDS)
    refs = None
    if isinstance(refs_raw, list) and refs_raw:
        refs = {token(item) for item in refs_raw}
    elif isinstance(refs_raw, str) and refs_raw.strip():
        refs = {token(refs_raw)}

    syncs = load_syncs(db, worker_id, refs)
    trusted_sets, weak_sets = [], []
    for sync in syncs:
        constraints = set(sync["_constraints"])
        (trusted_sets if sync["trusted"] else weak_sets).append(constraints)

    verified_offset = None
    if trusted_sets:
        require(all(len(pin) == 1 for pin in trusted_sets),
                "verified sync point must fix one offset")
        verified_offset = next(iter(trusted_sets[0]))
        for pin in trusted_sets[1:]:
            require(verified_offset in pin,
                    "conflicting verified clock mappings for worker")

    if explicit is not None:
        feasible = set(explicit)
    elif trusted_sets:
        feasible = set(trusted_sets[0])
    elif weak_sets:
        feasible = set(weak_sets[0])
        for constraints in weak_sets[1:]:
            feasible &= constraints
    else:
        require(False, "no feasible clock mappings: register sync evidence or pass offsets")

    if verified_offset is not None:
        feasible &= {verified_offset}
    require(feasible, "clock evidence conflicts: no single mapping explains the machine")
    return sorted(feasible), syncs, verified_offset


# ---------------------------------------------------------------------------
# Attributable occupancy segments and meter samples
# ---------------------------------------------------------------------------

def occupancy_segments(db, worker_id):
    """Lease start plus settlement stop form half-open attributable segments."""
    rows = db.execute("""
        SELECT l.id AS lease, l.job AS job, l.started AS started, s.stop AS stop
        FROM leases l JOIN settlements s ON s.lease = l.id
        WHERE l.worker = ?
        ORDER BY l.started, l.id""", (worker_id,)).fetchall()
    segments = []
    for row in rows:
        require(row["started"] < row["stop"], "occupancy segment has no duration")
        segments.append({"lease": row["lease"], "job": row["job"],
                         "start": row["started"], "stop": row["stop"]})
    return segments


def meter_samples(db, worker_id, reading_ids=None, start=None, stop=None):
    sql = "SELECT id, period, joules FROM meters WHERE worker=?"
    params = [worker_id]
    if reading_ids:
        sql += " AND id IN (%s)" % ",".join("?" for _ in reading_ids)
        params.extend(reading_ids)
    if start is not None:
        sql += " AND period >= ?"
        params.append(start)
    if stop is not None:
        sql += " AND period < ?"
        params.append(stop)
    sql += " ORDER BY period, id"
    return [{"reading": row["id"], "period": row["period"], "joules": row["joules"]}
            for row in db.execute(sql, params)]


def align_sample(sample, offset, segments):
    """Place one local tick increment on the pool timeline under one mapping."""
    lo = sample["period"] + offset
    hi = lo + 1
    hit = None
    for segment in segments:
        if segment["start"] <= lo and hi <= segment["stop"]:
            hit = segment
            break
    return {"offset": offset, "interval": [lo, hi],
            "job": hit["job"] if hit else None,
            "lease": hit["lease"] if hit else None,
            "segment": [hit["start"], hit["stop"]] if hit else None}


def evaluate_sample(sample, mappings, segments):
    """Decide one increment over the whole global mapping set.

    Certain only when every feasible mapping lands the increment in the same
    real job.  Otherwise the increment is retained as unassigned with the
    distinct possible jobs and the per-mapping alignment evidence.
    """
    alignments = [align_sample(sample, offset, segments) for offset in mappings]
    outcomes = [item["job"] for item in alignments]
    candidates = []
    for job in outcomes:
        if job is not None and job not in candidates:
            candidates.append(job)
    certain = bool(outcomes) and all(job == outcomes[0] for job in outcomes) and outcomes[0] is not None
    base = {"reading": sample["reading"], "id": sample["reading"],
            "worker": sample.get("worker"), "period": sample["period"],
            "joules": sample["joules"], "amount": sample["joules"],
            "alignments": alignments, "candidates": candidates,
            "possible_jobs": list(candidates)}
    if certain:
        job = outcomes[0]
        base.update({"verdict": "attributed", "decision": "attributed",
                     "status": "certain", "certain": True, "provable": True,
                     "job": job, "attributed_to": job, "owner": job})
    else:
        base.update({"verdict": "unassigned", "decision": "unassigned",
                     "status": "uncertain", "certain": False, "provable": False,
                     "job": None, "attributed_to": None, "owner": None,
                     "maps_to_occupancy_gap": any(job is None for job in outcomes)})
    return base


def build_slip(slip_id, worker_id, mappings, syncs, verified_offset, quote_id,
               quote_record, samples, segments, requested_mode=None):
    lines = [evaluate_sample(sample, mappings, segments) for sample in samples]
    attributed = {}
    unassigned_lines = []
    unassigned_total = 0
    for line in lines:
        if line["certain"]:
            attributed[line["job"]] = attributed.get(line["job"], 0) + line["joules"]
        else:
            unassigned_total += line["joules"]
            unassigned_lines.append({"reading": line["reading"], "period": line["period"],
                                     "joules": line["joules"], "candidates": line["candidates"],
                                     "maps_to_occupancy_gap": line["maps_to_occupancy_gap"]})

    total = sum(sample["joules"] for sample in samples)
    signed_total = sum(attributed.values())
    balanced = signed_total + unassigned_total == total

    # A complete shift attribution needs one mapping fixed by independently
    # verified sync evidence and no residual ambiguity.  Conservative slips
    # only sign the shares that are invariant across every feasible mapping.
    complete_basis = (verified_offset is not None and mappings == [verified_offset]
                      and unassigned_total == 0)
    issuance = "complete" if complete_basis else "conservative"
    if requested_mode in ("complete", "full", "verified", "strict-complete") and not complete_basis:
        require(False, "complete attribution requires a verified sync fixing one clock mapping")
    if requested_mode in ("conservative", "safe", "partial"):
        issuance = "conservative"

    job_order = []
    for segment in segments:
        if segment["job"] not in job_order:
            job_order.append(segment["job"])
    for line in lines:
        for job in line["candidates"]:
            if job not in job_order:
                job_order.append(job)
    by_job = []
    for job in job_order:
        signed = attributed.get(job, 0)
        candidate_joules = sum(line["joules"] for line in lines if job in line["candidates"])
        signed_lines = [line["reading"] for line in lines if line["certain"] and line["job"] == job]
        candidate_lines = [line["reading"] for line in lines if job in line["candidates"]]
        by_job.append({"job": job, "attributed": signed, "certified": signed, "certain": signed,
                       "signed": signed, "candidate_joules": candidate_joules,
                       "possible_joules": candidate_joules,
                       "lines": signed_lines, "attributed_lines": signed_lines,
                       "candidate_lines": candidate_lines})

    job_map = {item["job"]: item for item in by_job}
    allocations = [{"reading": line["reading"], "period": line["period"],
                    "job": line["job"], "joules": line["joules"]}
                   for line in lines if line["certain"]]

    slip = {
        "attribution": slip_id, "id": slip_id, "slip": slip_id,
        "worker": worker_id, "meter": worker_id,
        "issuance": issuance, "kind": issuance, "mode": requested_mode or issuance,
        "complete": issuance == "complete", "conservative": issuance == "conservative",
        "fully_attributed": unassigned_total == 0,
        "mappings": mappings, "offsets": list(mappings), "mapping": {"offsets": list(mappings)},
        "verified_offset": verified_offset,
        "syncs": [sync["sync"] for sync in syncs],
        "quote": quote_id,
        "total": total, "total_joules": total,
        "attributed": attributed, "assigned": dict(attributed),
        "certified": dict(attributed), "signed": dict(attributed),
        "allocated": dict(attributed), "job_totals": dict(attributed),
        "unassigned": unassigned_total, "unallocated": unassigned_total,
        "pending": unassigned_total, "undistributed": unassigned_total,
        "reconciliation": {"total": total, "attributed": signed_total,
                           "unassigned": unassigned_total, "balanced": balanced},
        "by_job": by_job, "jobs": job_map, "job_breakdown": by_job,
        "allocations": allocations, "signed_lines": allocations,
        "lines": lines, "samples": lines, "decisions": lines,
        "unassigned_lines": unassigned_lines, "pending_lines": unassigned_lines,
        "basis": {"convention": "pool_interval = local_period + offset; segments are [started,stop)",
                  "segments": segments,
                  "sync_points": [{k: v for k, v in sync.items() if not k.startswith("_")} for sync in syncs],
                  "quote": quote_record},
    }
    require(balanced, "attribution totals do not conserve meter energy")
    return slip


def attribution(db, args):
    """Issue a local attribution slip from meter samples and sync evidence."""
    slip_id = token(pick_field(args, SLIP_ID_FIELDS))
    worker_id = token(pick_field(args, WORKER_FIELDS))
    one(db, "SELECT id FROM workers WHERE id=?", (worker_id,))
    require(not db.execute("SELECT 1 FROM attribution_slips WHERE id=?", (slip_id,)).fetchone(),
            "attribution slip already exists")

    mappings, syncs, verified_offset = resolve_mappings(db, worker_id, args)

    reading_refs = pick_field(args, READING_REF_FIELDS)
    reading_ids = None
    if isinstance(reading_refs, list) and reading_refs:
        reading_ids = [token(item) for item in reading_refs]
    elif isinstance(reading_refs, str) and reading_refs.strip():
        reading_ids = [token(reading_refs)]

    window_start = optional_tick(args, ("start", "window_start", "from"))
    window_stop = optional_tick(args, ("stop", "window_stop", "to"))
    samples = meter_samples(db, worker_id, reading_ids, window_start, window_stop)

    quote_id = pick_field(args, QUOTE_REF_FIELDS)
    if quote_id is not None:
        quote_id = token(quote_id)
        quote_row = db.execute("SELECT record FROM power_quotes WHERE id=?", (quote_id,)).fetchone()
        require(quote_row is not None, "unknown power quote")
        quote_record = json.loads(quote_row["record"])
    else:
        quote_record = None

    requested_mode = pick_field(args, MODE_FIELDS)
    if requested_mode is not None:
        requested_mode = token(requested_mode)

    slip = build_slip(slip_id, worker_id, mappings, syncs, verified_offset, quote_id,
                      quote_record, samples, occupancy_segments(db, worker_id), requested_mode)
    db.execute("INSERT INTO attribution_slips VALUES (?,?,?,?,?)",
               (slip_id, worker_id, slip["issuance"], encode(mappings), encode(slip)))
    return slip


def read_attribution(db, args):
    identity = token(pick_field(args, SLIP_ID_FIELDS))
    return json.loads(one(db, "SELECT record FROM attribution_slips WHERE id=?", (identity,))["record"])


def inspect(db):
    tables = ("benchmarks", "meters", "power_quotes", "sync_points", "attribution_slips")
    result = {table: rows(db, f"SELECT * FROM {table} ORDER BY id") for table in tables}
    # Convenience aliases for callers that refer to the review objects by their
    # domain names; the canonical persisted tables remain the source of truth.
    result["syncs"] = result["sync_points"]
    result["attributions"] = result["attribution_slips"]
    result["slips"] = result["attribution_slips"]
    result["quotes"] = result["power_quotes"]
    return result


COMMANDS = {
    "observe": observe,
    "read-observation": read_observation,
    "reading": reading,
    "read-reading": read_reading,
    "power-quote": power_quote,
    "read-quote": read_quote,
    "sync": sync_point,
    "sync-point": sync_point,
    "sync-observation": sync_point,
    "register-sync": sync_point,
    "clock-sync": sync_point,
    "synchronize": sync_point,
    "attribution": attribution,
    "attribute": attribution,
    "review": attribution,
    "reconcile": attribution,
    "issue-attribution": attribution,
    "read-attribution": read_attribution,
    "read-slip": read_attribution,
}
