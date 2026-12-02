"""Register repeatable render recipes and accept finished stage evidence.

Recipes are versioned graphs. A later recipe may adopt finished outputs from an
earlier recipe when the stage contracts are verified equivalent. Adoptions keep
the original completion as the only registered result: no transformed stage is
ever booked as a native run of its predecessor, and every downstream receipt
records the recipe and stage that actually produced its inputs.
"""
import json

from . import admission
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "recipe"
FRESH = "fresh"
INHERIT = "inherit"
CONTRACTS = (FRESH, INHERIT)
STAGE_FIELDS = ("requires", "capability", "resources", "work")
SCHEMA = """
CREATE TABLE IF NOT EXISTS recipes(
    id TEXT PRIMARY KEY, stages TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stage_runs(
    recipe TEXT NOT NULL REFERENCES recipes(id), stage TEXT NOT NULL,
    job TEXT NOT NULL UNIQUE REFERENCES jobs(id), inputs TEXT NOT NULL, PRIMARY KEY(recipe,stage,job));
CREATE TABLE IF NOT EXISTS stage_outputs(
    job TEXT PRIMARY KEY REFERENCES stage_runs(job), evidence TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stage_adoptions(
    recipe TEXT NOT NULL REFERENCES recipes(id), stage TEXT NOT NULL,
    source_recipe TEXT NOT NULL, source_stage TEXT NOT NULL,
    job TEXT NOT NULL REFERENCES stage_outputs(job), checksum TEXT NOT NULL,
    PRIMARY KEY(recipe,stage));
"""


def contract_value(raw, default):
    if raw is None:
        return default
    policy = token(raw)
    require(policy in CONTRACTS, "unknown stage contract")
    return policy


def define(db, args):
    require(isinstance(args, dict) and {"recipe", "stages"} <= set(args)
            and set(args) <= {"recipe", "stages", "contract"}, "unexpected object fields")
    identity = token(args["recipe"])
    policy = contract_value(args.get("contract"), FRESH)
    definitions = args["stages"]
    require(isinstance(definitions, dict) and definitions, "recipe requires stages")
    require(not db.execute("SELECT 1 FROM recipes WHERE id=?", (identity,)).fetchone(), "recipe already defined")
    stages = {}
    for stage, source in definitions.items():
        name = token(stage)
        require(isinstance(source, dict) and set(STAGE_FIELDS) <= set(source)
                and set(source) <= {*STAGE_FIELDS, "contract", "from"}, "unexpected stage fields")
        require(isinstance(source["requires"], list), "requires must be a list")
        required = [token(item) for item in source["requires"]]
        require(set(required) <= definitions.keys() and len(set(required)) == len(required),
                "stages must declare distinct prerequisites that exist")
        spec = {"requires": sorted(required), "capability": token(source["capability"]),
                "resources": admission.vector(source["resources"]), "work": integer(source["work"], 1),
                "policy": contract_value(source.get("contract"), policy)}
        if "from" in source:
            origin = source["from"]
            keys(origin, ("recipe", "stage"))
            spec["from"] = {"recipe": token(origin["recipe"]), "stage": token(origin["stage"])}
            require(spec["policy"] == INHERIT, "adoption origin requires inherit contract")
        stages[name] = spec
    pending = set(stages)
    done = set()
    while pending:
        ready = {stage for stage in pending if set(stages[stage]["requires"]) <= done}
        require(bool(ready), "recipe dependency cycle")
        pending -= ready
        done.update(ready)
    for name, spec in stages.items():
        origin = spec.get("from")
        if origin is None:
            continue
        require(origin["recipe"] != identity, "recipe cannot adopt from itself")
        source_row = db.execute("SELECT stages FROM recipes WHERE id=?", (origin["recipe"],)).fetchone()
        require(source_row is not None, "unknown adoption origin recipe")
        require(origin["stage"] in json.loads(source_row["stages"]), "unknown adoption origin stage")
    checksum = digest(stages)
    db.execute("INSERT INTO recipes VALUES (?,?,?)", (identity, encode(stages), checksum))
    return {"recipe": identity, "checksum": checksum, "contract": policy, "stages": sorted(stages)}


def output_evidence(db, job):
    stored = one(db, "SELECT * FROM stage_outputs WHERE job=?", (job,))
    return stored, json.loads(stored["evidence"])


def conflict_reason(key, first, second):
    left, right = sorted((first, second))
    return f"conflicting inputs for {key[0]}/{key[1]}: {left} vs {right}"


def reject_conflict(key, first, second):
    if first is not None and first != second:
        require(False, conflict_reason(key, first, second))


def lineage(db, job):
    """Map every (origin recipe, origin stage) in a receipt's ancestry to its job."""
    roots = {}
    stack = [job]
    seen = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        _, evidence = output_evidence(db, current)
        key = (evidence["recipe"], evidence["stage"])
        reject_conflict(key, roots.get(key), current)
        roots[key] = current
        for entry in evidence["inputs"].values():
            stack.append(entry["job"])
    return roots


def run(db, args):
    keys(args, ("recipe", "stage", "job", "inputs", "pool", "tenant", "at"))
    recipe, stage, job = (token(args[k]) for k in ("recipe", "stage", "job"))
    raw = one(db, "SELECT * FROM recipes WHERE id=?", (recipe,))
    stages = json.loads(raw["stages"])
    require(stage in stages, "stage not declared")
    selected = stages[stage]
    require(not db.execute("SELECT 1 FROM stage_adoptions WHERE recipe=? AND stage=?", (recipe, stage)).fetchone(),
            "stage already adopted")
    inputs = args["inputs"]
    require(isinstance(inputs, dict) and inputs.keys() == set(selected["requires"]), "stage inputs do not match recipe")
    evidence = {}
    ancestry = {}
    for parent, previous in inputs.items():
        previous = token(previous)
        stored, source = output_evidence(db, previous)
        origin_recipe, origin_stage = source["recipe"], source["stage"]
        if not (origin_recipe == recipe and origin_stage == parent):
            adopted = db.execute("""SELECT * FROM stage_adoptions WHERE recipe=? AND stage=? AND job=?""",
                                 (recipe, parent, previous)).fetchone()
            require(adopted is not None, "stage input is not an adopted completion")
            require(adopted["checksum"] == stored["checksum"], "adoption receipt no longer matches evidence")
        evidence[parent] = {"job": previous, "checksum": stored["checksum"],
                            "recipe": origin_recipe, "stage": origin_stage}
        for key, origin in lineage(db, previous).items():
            reject_conflict(key, ancestry.get(key), origin)
            ancestry[key] = origin
    admitted = admission.accept(db, {"job": job, "pool": args["pool"], "tenant": args["tenant"],
                                     "at": args["at"], "priority": 0, "resumable": True,
                                     **{k: selected[k] for k in ("capability", "resources", "work")}})
    db.execute("INSERT INTO stage_runs VALUES (?,?,?,?)", (recipe, stage, job, encode(evidence)))
    return {**admitted, "recipe": recipe, "stage": stage, "inputs": evidence}


def adopt(db, args):
    keys(args, ("recipe", "stage", "job"))
    recipe, stage, job = (token(args[k]) for k in ("recipe", "stage", "job"))
    raw = one(db, "SELECT * FROM recipes WHERE id=?", (recipe,))
    stages = json.loads(raw["stages"])
    require(stage in stages, "stage not declared")
    selected = stages[stage]
    require(not db.execute("SELECT 1 FROM stage_runs WHERE recipe=? AND stage=?", (recipe, stage)).fetchone(),
            "stage already ran in this recipe")
    require(not db.execute("SELECT 1 FROM stage_adoptions WHERE recipe=? AND stage=?", (recipe, stage)).fetchone(),
            "stage already adopted")
    require(selected["policy"] == INHERIT, "stage contract requires a fresh run")
    stored, evidence = output_evidence(db, job)
    origin = {"recipe": evidence["recipe"], "stage": evidence["stage"]}
    declared = selected.get("from")
    if declared is not None:
        require(origin == declared, "adoption source does not match declared origin")
    else:
        require(origin["stage"] == stage and origin["recipe"] != recipe,
                "adoption source does not match declared origin")
    source_recipe = one(db, "SELECT * FROM recipes WHERE id=?", (origin["recipe"],))
    source_stage = json.loads(source_recipe["stages"])[origin["stage"]]
    require(all(selected[field] == source_stage[field] for field in ("capability", "resources", "work")),
            "stage definitions are not equivalent")
    db.execute("INSERT INTO stage_adoptions VALUES (?,?,?,?,?,?)",
               (recipe, stage, origin["recipe"], origin["stage"], job, stored["checksum"]))
    return {"recipe": recipe, "stage": stage, "job": job, "source": origin, "checksum": stored["checksum"]}


def collect(db, args):
    keys(args, ("job",))
    job = token(args["job"])
    run_row = one(db, "SELECT * FROM stage_runs WHERE job=?", (job,))
    finished = one(db, "SELECT * FROM results WHERE job=?", (job,))
    require(not db.execute("SELECT 1 FROM stage_outputs WHERE job=?", (job,)).fetchone(), "stage result already collected")
    evidence = {"job": job, "recipe": run_row["recipe"], "stage": run_row["stage"],
                "lease": finished["lease"], "inputs": json.loads(run_row["inputs"]), "output": json.loads(finished["output"])}
    checksum = digest(evidence)
    db.execute("INSERT INTO stage_outputs VALUES (?,?,?)", (job, encode(evidence), checksum))
    return {"checksum": checksum, **evidence}


def read(db, args):
    keys(args, ("job",))
    stored = one(db, "SELECT * FROM stage_outputs WHERE job=?", (token(args["job"]),))
    return {"checksum": stored["checksum"], **json.loads(stored["evidence"])}


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY {order}")
            for table, order in (("recipes", "id"), ("stage_runs", "job"),
                                 ("stage_outputs", "job"), ("stage_adoptions", "recipe,stage"))}


COMMANDS = {"define": define, "run": run, "adopt": adopt, "collect": collect, "read": read}
