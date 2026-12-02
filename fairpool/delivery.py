"""Collect locally produced work fragments and deliver numbered bundles.

A bundle is only as durable as the mirrors that hold its fragments.  The
execution subsystem confirms the real fragments (and their stream) through
``publish``; ``pack`` freezes the exact block list a delivery promise depends
on.  Mirror placement is therefore planned against those promises:

* a promise names the reading group that must jointly cover every block, so a
  bundle is readable when the union of the surviving members' fragments
  assembles the whole frozen manifest;
* mirrors live in network segments; cross-segment migration needs an
  authorized (possibly temporary) transit route, and reading groups only pull
  blocks through the links that are still up;
* every relocation step keeps every promise jointly readable, so the only
  readable copy of a fragment can never be deleted to make room;
* a new layout is only signed off when each promised link-loss scenario still
  allows the surviving members to assemble the complete bundle.
"""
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
CREATE TABLE IF NOT EXISTS mirrors(
    id TEXT PRIMARY KEY, capacity INTEGER NOT NULL, segment TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS mirrored(
    mirror TEXT NOT NULL REFERENCES mirrors(id), fragment TEXT NOT NULL REFERENCES fragments(id),
    PRIMARY KEY(mirror,fragment));
CREATE TABLE IF NOT EXISTS routes(
    id TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES mirrors(id),
    destination TEXT NOT NULL REFERENCES mirrors(id), UNIQUE(source,destination));
CREATE TABLE IF NOT EXISTS promises(
    id TEXT PRIMARY KEY, bundle TEXT NOT NULL REFERENCES bundles(id),
    members TEXT NOT NULL, failures TEXT NOT NULL);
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
    db.execute("INSERT INTO mirrors(id,capacity,segment) VALUES (?,?,?)", (identity, capacity, ""))
    return {"mirror": identity, "capacity": capacity, "segment": ""}


def segment(db, args):
    keys(args, ("mirror", "segment"))
    identity, label = token(args["mirror"]), token(args["segment"])
    one(db, "SELECT * FROM mirrors WHERE id=?", (identity,))
    db.execute("UPDATE mirrors SET segment=? WHERE id=?", (label, identity))
    return {"mirror": identity, "segment": label}


def route(db, args):
    keys(args, ("route", "source", "destination"))
    identity, source, destination = token(args["route"]), token(args["source"]), token(args["destination"])
    one(db, "SELECT * FROM mirrors WHERE id=?", (source,))
    one(db, "SELECT * FROM mirrors WHERE id=?", (destination,))
    require(source != destination, "a transit route must connect distinct mirrors")
    require(not db.execute("SELECT 1 FROM routes WHERE id=?", (identity,)).fetchone(), "route already registered")
    require(not db.execute("SELECT 1 FROM routes WHERE source=? AND destination=?", (source, destination)).fetchone(),
            "transit route between these mirrors already authorized")
    db.execute("INSERT INTO routes VALUES (?,?,?)", (identity, source, destination))
    return {"route": identity, "source": source, "destination": destination}


def _bundle_fragments(db, bundle):
    """The blocks a bundle really needs, taken from its frozen manifest."""
    row = one(db, "SELECT manifest FROM bundles WHERE id=?", (bundle,))
    return [entry["id"] for entry in json.loads(row["manifest"])]


def _all_promises(db):
    result = []
    for row in rows(db, "SELECT * FROM promises ORDER BY id"):
        failures = [(frozenset(failed_mirrors), frozenset(failed_routes))
                    for failed_mirrors, failed_routes in json.loads(row["failures"])]
        result.append({"id": row["id"], "bundle": row["bundle"],
                       "members": json.loads(row["members"]), "failures": failures})
    return result


def _live_holders(db):
    holders = {}
    for row in db.execute("SELECT mirror,fragment FROM mirrored"):
        holders.setdefault(row["fragment"], set()).add(row["mirror"])
    return holders


def _topology(db):
    machines = {row["id"]: dict(row) for row in db.execute("SELECT * FROM mirrors")}
    route_rows = rows(db, "SELECT * FROM routes")
    return machines, route_rows, _live_holders(db)


def _scenarios(raw, known_mirrors, route_ids):
    """Normalize declared failures into (failed mirrors, failed routes) pairs."""
    require(isinstance(raw, list), "failure scenarios must be a list")
    normalized = []
    for scenario in raw:
        if isinstance(scenario, dict):
            keys(scenario, ("mirrors", "routes"))
            mirrors = [token(value) for value in scenario["mirrors"]]
            routes = [token(value) for value in scenario["routes"]]
        else:
            require(isinstance(scenario, list), "each failure scenario lists the mirrors taken offline")
            mirrors, routes = [token(value) for value in scenario], []
        require(all(identity in known_mirrors for identity in mirrors), "unknown mirror in failure scenario")
        require(all(identity in route_ids for identity in routes), "unknown route in failure scenario")
        normalized.append((frozenset(mirrors), frozenset(routes)))
    return normalized


def _missing(db, promise, failed_mirrors, holders):
    """Blocks the surviving reading members cannot jointly cover."""
    surviving = set(promise["members"]) - failed_mirrors
    missing = []
    for fragment in _bundle_fragments(db, promise["bundle"]):
        if not (holders.get(fragment, set()) - failed_mirrors) & surviving:
            missing.append(fragment)
    return missing


def _retrievable(db, promise, failed_mirrors=frozenset(), failed_routes=frozenset(), holders=None):
    if holders is None:
        holders = _live_holders(db)
    missing = _missing(db, promise, failed_mirrors, holders)
    return not missing, missing


def _guard_readability(db, holders=None):
    """Every promise must stay jointly readable; used before each mutating step."""
    if holders is None:
        holders = _live_holders(db)
    for promise in _all_promises(db):
        ok, missing = _retrievable(db, promise, holders=holders)
        require(ok, f"promise {promise['id']} would lose readable fragments {sorted(missing)}")


def _used(db, identity):
    return db.execute("""SELECT coalesce(sum(f.stop-f.start),0) FROM mirrored m
                         JOIN fragments f ON f.id=m.fragment WHERE m.mirror=?""", (identity,)).fetchone()[0]


def _route_between(db, source, destination):
    return db.execute("SELECT * FROM routes WHERE source=? AND destination=?",
                      (source, destination)).fetchone()


def mirror_write(db, args):
    require(isinstance(args, dict) and set(args) <= {"mirror", "fragment", "source"}, "unexpected object fields")
    identity, fragment = token(args["mirror"]), token(args["fragment"])
    machine = one(db, "SELECT * FROM mirrors WHERE id=?", (identity,))
    row = one(db, "SELECT * FROM fragments WHERE id=?", (fragment,))
    if db.execute("SELECT 1 FROM mirrored WHERE mirror=? AND fragment=?", (identity, fragment)).fetchone():
        return {"mirror": identity, "fragment": fragment, "checksum": row["checksum"]}
    source = token(args["source"]) if "source" in args else None
    if source is not None:
        one(db, "SELECT * FROM mirrors WHERE id=?", (source,))
        require(db.execute("SELECT 1 FROM mirrored WHERE mirror=? AND fragment=?", (source, fragment)).fetchone(),
                "source mirror does not hold this fragment")
        source_segment = one(db, "SELECT segment FROM mirrors WHERE id=?", (source,))["segment"]
        if source_segment != machine["segment"]:
            require(_route_between(db, source, identity),
                    "no authorized transit route for cross-segment migration")
    require(_used(db, identity) + row["stop"] - row["start"] <= machine["capacity"], "mirror capacity exhausted")
    db.execute("INSERT INTO mirrored VALUES (?,?)", (identity, fragment))
    return {"mirror": identity, "fragment": fragment, "checksum": row["checksum"]}


def evict(db, args):
    keys(args, ("mirror", "fragment"))
    identity, fragment = token(args["mirror"]), token(args["fragment"])
    one(db, "SELECT * FROM mirrors WHERE id=?", (identity,))
    one(db, "SELECT * FROM fragments WHERE id=?", (fragment,))
    require(db.execute("SELECT 1 FROM mirrored WHERE mirror=? AND fragment=?", (identity, fragment)).fetchone(),
            "mirror does not hold this fragment")
    db.execute("DELETE FROM mirrored WHERE mirror=? AND fragment=?", (identity, fragment))
    _guard_readability(db)
    return {"mirror": identity, "fragment": fragment, "evicted": True}


def promise(db, args):
    keys(args, ("promise", "bundle", "members", "failures"))
    identity, bundle = token(args["promise"]), token(args["bundle"])
    one(db, "SELECT * FROM bundles WHERE id=?", (bundle,))
    require(isinstance(args["members"], list) and args["members"], "a promise needs a reading group")
    members = [token(value) for value in args["members"]]
    require(len(members) == len(set(members)), "reading group members must be distinct")
    for member in members:
        one(db, "SELECT * FROM mirrors WHERE id=?", (member,))
    require(not db.execute("SELECT 1 FROM promises WHERE id=?", (identity,)).fetchone(), "promise already registered")
    known_mirrors = {row["id"] for row in db.execute("SELECT id FROM mirrors")}
    route_ids = {row["id"] for row in db.execute("SELECT id FROM routes")}
    failures = _scenarios(args["failures"], known_mirrors, route_ids)
    for failed_mirrors, _ in failures:
        require(failed_mirrors <= set(members), "failure scenarios can only take reading members offline")
    record = {"id": identity, "bundle": bundle, "members": members, "failures": failures}
    ok, missing = _retrievable(db, record)
    require(ok, f"bundle {bundle} is not jointly readable across the reading group: missing {sorted(missing)}")
    stored = [[sorted(failed_mirrors), sorted(failed_routes)] for failed_mirrors, failed_routes in failures]
    db.execute("INSERT INTO promises VALUES (?,?,?,?)", (identity, bundle, encode(members), encode(stored)))
    checksum = one(db, "SELECT checksum FROM bundles WHERE id=?", (bundle,))["checksum"]
    return {"promise": identity, "bundle": bundle, "checksum": checksum, "members": members,
            "failures": [{"mirrors": sorted(m), "routes": sorted(r)} for m, r in failures]}


def _promise_scenarios(db, extra):
    known_mirrors = {row["id"] for row in db.execute("SELECT id FROM mirrors")}
    route_ids = {row["id"] for row in db.execute("SELECT id FROM routes")}
    extras = _scenarios(extra, known_mirrors, route_ids)
    result = []
    for promise in _all_promises(db):
        scenarios = list(dict.fromkeys(promise["failures"] + extras))
        result.append((promise, scenarios))
    return result


def sign_off(db, extra_failures):
    """Reject unless every promise survives every declared link-loss case."""
    checked = 0
    holders = _live_holders(db)
    for promise, scenarios in _promise_scenarios(db, extra_failures):
        for failed_mirrors, failed_routes in scenarios:
            ok, missing = _retrievable(db, promise, failed_mirrors, failed_routes, holders)
            checked += 1
            if not ok:
                require(False, f"bundle {promise['bundle']} cannot be retrieved under declared link loss; "
                               f"missing fragments {sorted(missing)}")
    return {"checked_out": True, "scenarios": checked, "promises": len(_all_promises(db))}


def checkout(db, args):
    keys(args, ("failures",))
    return sign_off(db, args["failures"])


def _simulate_plan(db, steps, failed_mirrors, failed_routes):
    """Replay an ordered plan in one failure window on a hypothetical layout."""
    machines, route_rows, holders = _topology(db)
    sizes = {row["id"]: row["stop"] - row["start"]
             for row in db.execute("SELECT id,stop,start FROM fragments")}
    segments = {identity: machine["segment"] for identity, machine in machines.items()}
    routed = {(row["source"], row["destination"]): row["id"] for row in route_rows}
    used = {identity: sum(sizes[fragment] for fragment, mirrors in holders.items()
                          if identity in mirrors) for identity in machines}
    for index, step in enumerate(steps, 1):
        require(isinstance(step, dict), "each relocation step must be an object")
        require(set(step) <= {"op", "mirror", "fragment", "source"}, "unexpected relocation step fields")
        operation, identity, fragment = token(step["op"]), token(step["mirror"]), token(step["fragment"])
        require(operation in ("copy", "evict"), "relocation steps copy or evict fragments")
        require(identity in machines, "unknown mirror in relocation step")
        require(fragment in sizes, "unknown fragment in relocation step")
        require(identity not in failed_mirrors, "cannot relocate through a mirror declared offline")
        if operation == "copy":
            if identity in holders.get(fragment, set()):
                continue
            source = step.get("source")
            if source is None:
                source = None  # local ingestion of a published fragment
            else:
                source = token(source)
                require(source not in failed_mirrors, "cannot pull from a mirror declared offline")
                require(source in holders.get(fragment, set()), "source mirror does not hold this fragment")
                if segments[source] != segments[identity]:
                    route_id = routed.get((source, identity))
                    require(route_id, "no authorized transit route for cross-segment migration")
                    require(route_id not in failed_routes, "transit route is declared offline for this window")
            require(used[identity] + sizes[fragment] <= machines[identity]["capacity"], "mirror capacity exhausted")
            holders.setdefault(fragment, set()).add(identity)
            used[identity] += sizes[fragment]
        else:
            require(identity in holders.get(fragment, set()), "mirror does not hold this fragment")
            trial = {key: set(value) for key, value in holders.items()}
            trial[fragment].discard(identity)
            for promise in _all_promises(db):
                missing = _missing(db, promise, failed_mirrors, trial)
                require(not missing,
                        f"step {index} breaks promise {promise['id']}: missing fragments {sorted(missing)}")
            holders[fragment].discard(identity)
            used[identity] -= sizes[fragment]
    for promise in _all_promises(db):
        missing = _missing(db, promise, failed_mirrors, holders)
        require(not missing, f"bundle {promise['bundle']} cannot be retrieved under declared link loss; "
                             f"missing fragments {sorted(missing)}")


def relocate(db, args):
    keys(args, ("steps", "failures"))
    require(isinstance(args["steps"], list) and args["steps"], "relocation needs an ordered step list")
    known_mirrors = {row["id"] for row in db.execute("SELECT id FROM mirrors")}
    route_ids = {row["id"] for row in db.execute("SELECT id FROM routes")}
    scenarios = _scenarios(args["failures"], known_mirrors, route_ids) or [(frozenset(), frozenset())]
    # The same ordered plan must be executable, and keep every promise, under
    # every declared window; the final layout alone cannot prove the path.
    for failed_mirrors, failed_routes in scenarios:
        _simulate_plan(db, args["steps"], failed_mirrors, failed_routes)
    # Apply once for real; each eviction keeps every promise jointly readable.
    for step in args["steps"]:
        if step["op"] == "copy":
            mirror_write(db, {key: value for key, value in step.items() if key != "op"})
        else:
            evict(db, {"mirror": step["mirror"], "fragment": step["fragment"]})
    return {"relocated": True, "steps": len(args["steps"]), **sign_off(db, args["failures"])}


def _held(db, identity):
    return {row["fragment"] for row in db.execute("SELECT fragment FROM mirrored WHERE mirror=?", (identity,))}


def _eviction_safe(db, mirror, fragment):
    """Trial deletion against the live layout: every promise stays readable."""
    holders = {key: set(value) for key, value in _live_holders(db).items()}
    holders[fragment].discard(mirror)
    return all(not _missing(db, promise, frozenset(), holders) for promise in _all_promises(db))


def place(db, args):
    """Plan and apply a target layout, then sign it off against link losses."""
    keys(args, ("assignments", "failures"))
    require(isinstance(args["assignments"], dict) and args["assignments"], "placement needs a target layout")
    known_mirrors = {row["id"] for row in db.execute("SELECT id FROM mirrors")}
    route_ids = {row["id"] for row in db.execute("SELECT id FROM routes")}
    scenarios = _scenarios(args["failures"], known_mirrors, route_ids)
    failed_mirrors = frozenset().union(*(m for m, _ in scenarios)) if scenarios else frozenset()
    failed_routes = frozenset().union(*(r for _, r in scenarios)) if scenarios else frozenset()
    target = {}
    for mirror, fragments in args["assignments"].items():
        identity = token(mirror)
        one(db, "SELECT * FROM mirrors WHERE id=?", (identity,))
        require(isinstance(fragments, list), "each mirror target must list fragments")
        target[identity] = [token(fragment) for fragment in fragments]
        for fragment in target[identity]:
            one(db, "SELECT * FROM fragments WHERE id=?", (fragment,))
    for identity, fragments in target.items():
        require(len(fragments) == len(set(fragments)), "duplicate fragment in target layout")
        demand = sum(one(db, "SELECT stop-start AS size FROM fragments WHERE id=?", (fragment,))["size"]
                     for fragment in fragments)
        require(demand <= one(db, "SELECT capacity FROM mirrors WHERE id=?", (identity,))["capacity"],
                "target layout exceeds mirror capacity")
    moves = []

    def fail_report():
        holders = _live_holders(db)
        for promise in _all_promises(db):
            for lost_mirrors, lost_routes in scenarios or [(frozenset(), frozenset())]:
                missing = _missing(db, promise, lost_mirrors, holders)
                if missing:
                    return (f"no executable relocation: bundle {promise['bundle']} cannot be retrieved; "
                            f"missing fragments {sorted(missing)}")
        return "no executable relocation reaches the target layout without breaking a promise"

    while any(set(target[identity]) != _held(db, identity) for identity in target):
        progressed = False
        for identity in sorted(target):  # free space first, but never the last readable copy
            for fragment in sorted(_held(db, identity) - set(target[identity])):
                if _eviction_safe(db, identity, fragment):
                    evict(db, {"mirror": identity, "fragment": fragment})
                    moves.append({"op": "evict", "mirror": identity, "fragment": fragment})
                    progressed = True
        for identity in sorted(target):
            machine = one(db, "SELECT * FROM mirrors WHERE id=?", (identity,))
            for fragment in sorted(set(target[identity]) - _held(db, identity)):
                size = one(db, "SELECT stop-start AS size FROM fragments WHERE id=?", (fragment,))["size"]
                if _used(db, identity) + size > machine["capacity"]:
                    continue
                sources = sorted(_live_holders(db).get(fragment, set()) - {identity})
                if not sources:  # locally published fragment not mirrored anywhere yet
                    mirror_write(db, {"mirror": identity, "fragment": fragment})
                    moves.append({"op": "copy", "mirror": identity, "fragment": fragment, "source": None})
                    progressed = True
                    break
                for source in sources:
                    source_segment = one(db, "SELECT segment FROM mirrors WHERE id=?", (source,))["segment"]
                    routed = _route_between(db, source, identity)
                    if source_segment != machine["segment"]:
                        if not routed or routed["id"] in failed_routes:
                            continue
                    mirror_write(db, {"mirror": identity, "fragment": fragment, "source": source})
                    moves.append({"op": "copy", "mirror": identity, "fragment": fragment, "source": source})
                    progressed = True
                    break
        if not progressed:
            require(False, fail_report())
    outcome = sign_off(db, args["failures"])
    return {"placed": True, "moves": moves, **outcome}


def readable(db, args):
    keys(args, ("bundle",))
    bundle = token(args["bundle"])
    row = one(db, "SELECT * FROM bundles WHERE id=?", (bundle,))
    holders = _live_holders(db)
    fragments = []
    complete = True
    for fragment in _bundle_fragments(db, bundle):
        origins = sorted(holders.get(fragment, ()))
        complete = complete and bool(origins)
        fragments.append({"fragment": fragment, "holders": origins})
    reports = []
    for promise in _all_promises(db):
        if promise["bundle"] != bundle:
            continue
        scenarios = []
        for failed_mirrors, failed_routes in promise["failures"] or [(frozenset(), frozenset())]:
            missing = _missing(db, promise, failed_mirrors, holders)
            scenarios.append({"mirrors": sorted(failed_mirrors), "routes": sorted(failed_routes),
                              "retrievable": not missing, "missing": missing})
        reports.append({"promise": promise["id"], "members": promise["members"], "scenarios": scenarios})
    return {"bundle": bundle, "checksum": row["checksum"], "complete": complete,
            "fragments": fragments, "promises": reports}


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY {order}")
            for table, order in (("fragments", "id"), ("bundles", "id"), ("mirrors", "id"),
                                 ("mirrored", "mirror,fragment"), ("routes", "id"), ("promises", "id"))}


COMMANDS = {"publish": publish, "pack": pack, "read-bundle": read_bundle,
            "mirror": mirror, "segment": segment, "route": route, "copy": mirror_write,
            "evict": evict, "promise": promise, "checkout": checkout,
            "relocate": relocate, "place": place, "readable": readable}
