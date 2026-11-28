"""Register repeatable render recipes and accept finished stage evidence."""
import json

from . import admission
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "recipe"
SCHEMA = """
CREATE TABLE IF NOT EXISTS recipes(
    id TEXT PRIMARY KEY, stages TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stage_runs(
    recipe TEXT NOT NULL REFERENCES recipes(id), stage TEXT NOT NULL,
    job TEXT NOT NULL UNIQUE REFERENCES jobs(id), inputs TEXT NOT NULL, PRIMARY KEY(recipe,stage,job));
CREATE TABLE IF NOT EXISTS stage_outputs(
    job TEXT PRIMARY KEY REFERENCES stage_runs(job), evidence TEXT NOT NULL, checksum TEXT NOT NULL);
"""


def define(db, args):
    keys(args, ("recipe", "stages"))
    identity = token(args["recipe"])
    definitions = args["stages"]
    require(isinstance(definitions, dict) and definitions, "recipe requires stages")
    require(not db.execute("SELECT 1 FROM recipes WHERE id=?", (identity,)).fetchone(), "recipe already defined")
    stages = {}
    for stage, source in definitions.items():
        name = token(stage)
        keys(source, ("requires", "capability", "resources", "work"))
        require(isinstance(source["requires"], list), "requires must be a list")
        required = [token(item) for item in source["requires"]]
        require(set(required) <= definitions.keys() and len(set(required)) == len(required),
                "stages must declare distinct prerequisites that exist")
        stages[name] = {"requires": sorted(required), "capability": token(source["capability"]),
                        "resources": admission.vector(source["resources"]), "work": integer(source["work"], 1)}
    pending = set(stages)
    done = set()
    while pending:
        ready = {stage for stage in pending if set(stages[stage]["requires"]) <= done}
        require(bool(ready), "recipe dependency cycle")
        pending -= ready
        done.update(ready)
    checksum = digest(stages)
    db.execute("INSERT INTO recipes VALUES (?,?,?)", (identity, encode(stages), checksum))
    return {"recipe": identity, "checksum": checksum, "stages": sorted(stages)}


def run(db, args):
    keys(args, ("recipe", "stage", "job", "inputs", "pool", "tenant", "at"))
    recipe, stage, job = (token(args[k]) for k in ("recipe", "stage", "job"))
    raw = one(db, "SELECT * FROM recipes WHERE id=?", (recipe,))
    stages = json.loads(raw["stages"])
    require(stage in stages, "stage not declared")
    selected = stages[stage]
    inputs = args["inputs"]
    require(isinstance(inputs, dict) and inputs.keys() == set(selected["requires"]), "stage inputs do not match recipe")
    evidence = {}
    for parent, previous in inputs.items():
        source = one(db, """SELECT r.stage,r.recipe,o.checksum FROM stage_runs r JOIN stage_outputs o USING(job)
                             WHERE r.job=?""", (token(previous),))
        require(source["recipe"] == recipe and source["stage"] == parent, "wrong recipe source")
        evidence[parent] = {"job": previous, "checksum": source["checksum"]}
    admitted = admission.accept(db, {"job": job, "pool": args["pool"], "tenant": args["tenant"],
                                     "at": args["at"], "priority": 0, "resumable": True,
                                     **{k: selected[k] for k in ("capability", "resources", "work")}})
    db.execute("INSERT INTO stage_runs VALUES (?,?,?,?)", (recipe, stage, job, encode(evidence)))
    return {**admitted, "recipe": recipe, "stage": stage, "inputs": evidence}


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
            for table, order in (("recipes", "id"), ("stage_runs", "job"), ("stage_outputs", "job"))}


COMMANDS = {"define": define, "run": run, "collect": collect, "read": read}
