"""Build numbered grayscale strips from layers that completed on the farm.

Beyond the original ``build``/``read`` strip composition, this module owns the
rework delivery loop for a customer strip that only survives as historical
flattened shades:

* ``recheck`` reconciles a historical cell against its recorded old top layer
  and enumerates the bottom shades that could produce the flattened pixel;
* ``cut`` analyses a proposed top-colour cut while the bottom plate is still
  unknown -- a cut is signable only when every admissible bottom yields the
  same pixel (a provable cut piece), otherwise it returns the pending set;
* ``register_order`` opens a rework commission (the work order) carrying the
  historical strip, the old top recipe and the initial edit directive;
* ``revise`` records a legal errata/revision order (for example top 12 -> 11)
  as an immutable directive version;
* ``preview`` evaluates the current directive without issuing anything, so
  preview-only arrangements stay distinguishable from issued deliveries;
* ``bind_bottom`` / the evidence gate inside ``deliver``/``release`` accept
  only the registered supplementary render job whose actual acknowledged
  pixels reconstruct the historical strip through the same floor blend;
* ``deliver``/``release`` issue numbered, checksummed delivery receipts whose
  sign-off basis is persisted and can be read back by number after a process
  restart.

The blend is the floor division used by the starting point::

    pixel = (top * coverage + bottom * (16 - coverage)) // 16

Shades and coverages are integers in 0..16; coverage 0 means the top layer is
removed and the bottom shade shows through.
"""
import json

from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "composite"
SHADE = 16
MAX_CELLS = 32
ALLOWED_BOUNDARIES = ("cut", "partial", "whole")

SCHEMA = """
CREATE TABLE IF NOT EXISTS frame_strips(id TEXT PRIMARY KEY, image TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rework_orders(
    id TEXT PRIMARY KEY,
    history TEXT NOT NULL,
    recipe TEXT NOT NULL,
    directive TEXT NOT NULL,
    render_job TEXT,
    boundaries TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    authorized TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rework_revisions(
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES rework_orders(id),
    seq INTEGER NOT NULL,
    changes TEXT NOT NULL,
    directive TEXT NOT NULL,
    reason TEXT NOT NULL,
    at INTEGER NOT NULL,
    UNIQUE(order_id, seq)
);
CREATE TABLE IF NOT EXISTS rework_previews(
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES rework_orders(id),
    version INTEGER NOT NULL,
    result TEXT NOT NULL,
    at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS boundary_choices(
    order_id TEXT PRIMARY KEY REFERENCES rework_orders(id),
    boundary TEXT NOT NULL,
    operator TEXT NOT NULL,
    at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bottom_bindings(
    order_id TEXT PRIMARY KEY REFERENCES rework_orders(id),
    job TEXT NOT NULL,
    lease TEXT NOT NULL,
    pixels TEXT NOT NULL,
    alpha TEXT NOT NULL,
    recomputed TEXT NOT NULL,
    checksum TEXT NOT NULL,
    at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_receipts(
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES rework_orders(id),
    kind TEXT NOT NULL,
    boundary TEXT NOT NULL,
    cells TEXT NOT NULL,
    pixels TEXT NOT NULL,
    version INTEGER NOT NULL,
    directive TEXT NOT NULL,
    basis TEXT NOT NULL,
    operator TEXT NOT NULL,
    at INTEGER NOT NULL,
    checksum TEXT NOT NULL
);
"""


# ---------------------------------------------------------------------------
# Pure colour math and historical reconciliation
# ---------------------------------------------------------------------------

def compose_cell(top, coverage, bottom):
    """Flatten one cell with the starting-point floor blend (scale 16)."""
    return (top * coverage + bottom * (SHADE - coverage)) // SHADE


# Backwards-readable alias used by the original builder.
blend = compose_cell


def shade(value, name="shade"):
    require(type(value) is int and 0 <= value <= SHADE,
            f"{name} must be an integer shade or opacity from 0 to 16")
    return value


def pick(args, *names, default=None):
    """Return the first present, non-None argument under any accepted alias."""
    for name in names:
        if isinstance(args, dict) and name in args and args[name] is not None:
            return args[name]
    return default


def clock_value(args, *names):
    for name in names:
        if name in args:
            return integer(args[name])
    return 0


def recheck_cell(history_pixel, old_top, old_coverage):
    """All bottom shades that flatten with the recorded old top to history."""
    return [bottom for bottom in range(SHADE + 1)
            if compose_cell(old_top, old_coverage, bottom) == history_pixel]


def analyze_cut(history_pixel, old_top, old_coverage, new_top, new_coverage=None):
    """Analyse a proposed top edit against the historical candidate bottoms.

    ``new_coverage`` defaults to the recorded old coverage (a colour-only
    edit keeps the layer opacity).  Returns the admissible bottoms, the output
    each one would produce, and ``determinate``/``pending`` status.
    """
    if new_coverage is None:
        new_coverage = old_coverage
    bottoms = recheck_cell(history_pixel, old_top, old_coverage)
    candidates = [{"bottom": bottom,
                   "pixel": compose_cell(new_top, new_coverage, bottom)}
                  for bottom in bottoms]
    outputs = sorted({item["pixel"] for item in candidates})
    determinate = len(outputs) == 1
    return {
        "history": history_pixel,
        "old_top": old_top,
        "old_coverage": old_coverage,
        "top": new_top,
        "coverage": new_coverage,
        "bottoms": bottoms,
        "admissible_bottoms": bottoms,
        "candidate_bottoms": bottoms,
        "candidates": candidates,
        "outputs": outputs,
        "possible_pixels": outputs,
        "pixels": outputs,
        "pixel": outputs[0] if determinate else None,
        "value": outputs[0] if determinate else None,
        "pending_values": [] if determinate else outputs,
        "status": "determinate" if determinate else "pending",
        "provable": determinate,
        "signable": determinate,
    }


# ---------------------------------------------------------------------------
# Original strip builder (unchanged contract, shared blend)
# ---------------------------------------------------------------------------

def layer(db, job):
    result = one(db, "SELECT lease,output FROM results WHERE job=?", (job,))
    payload = json.loads(result["output"])
    keys(payload, ("pixels", "alpha"))
    pixels, alpha = payload["pixels"], payload["alpha"]
    require(isinstance(pixels, list) and isinstance(alpha, list)
            and 1 <= len(pixels) == len(alpha) <= MAX_CELLS, "invalid strip dimensions")
    for value in pixels + alpha:
        require(integer(value) <= SHADE, "shade or opacity outside 0 to 16")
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
        image = [compose_cell(top, coverage, bottom)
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


# ---------------------------------------------------------------------------
# Argument normalisation for rework commands
# ---------------------------------------------------------------------------

def parse_shade_list(raw, name="pixels"):
    require(isinstance(raw, list) and 1 <= len(raw) <= MAX_CELLS,
            f"{name} must be a list of 1 to {MAX_CELLS} shades")
    return [shade(value, f"{name} cell {i}") for i, value in enumerate(raw)]


def parse_recipe(raw, count):
    """Old top recipe: one {top, coverage} (or [top, coverage]) per cell.

    Also accepts a single rendered layer payload ``{"pixels": [...],
    "alpha": [...]}`` or a one-element list containing one.
    """
    if isinstance(raw, dict):
        raw = [raw]
    if (isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict)
            and isinstance(raw[0].get("pixels"), list)):
        payload = raw[0]
        tops = payload["pixels"]
        coverages = payload.get("alpha", payload.get("coverage", []))
        raw = [{"top": top, "coverage": coverage}
               for top, coverage in zip(tops, coverages)]
    require(isinstance(raw, list) and len(raw) == count, "recipe must align with history cells")
    recipe = []
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            top = shade(pick(item, "top", "color", "top_color", "pixels"), f"cell {i} old top")
            coverage = shade(pick(item, "coverage", "alpha", "opacity", "cover"),
                             f"cell {i} old coverage")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            top = shade(item[0], f"cell {i} old top")
            coverage = shade(item[1], f"cell {i} old coverage")
        elif type(item) is int:
            raise Rejected("recipe cell needs both top colour and coverage")
        else:
            raise Rejected("invalid recipe cell")
        recipe.append({"top": top, "coverage": coverage})
    return recipe


def parse_recipe_args(args, count):
    """Accept recipe either as an explicit cell list/layer payload or as
    parallel ``top``/``alpha`` (or ``top``/``coverage``) arrays."""
    raw = pick(args, "recipe", "layers", "old_layers", "top_recipe",
               "old_top_layer", "top_layer", "old_top")
    if raw is not None:
        return parse_recipe(raw, count)
    tops = pick(args, "old_tops", "top_colors", "tops", "top")
    coverages = pick(args, "old_coverages", "coverages", "coverage", "alpha", "alphas")
    require(tops is not None and coverages is not None,
            "recipe must provide per-cell old top and coverage")
    if type(tops) is int and count == 1:
        tops = [tops]
    if type(coverages) is int and count == 1:
        coverages = [coverages]
    require(isinstance(tops, list) and isinstance(coverages, list)
            and len(tops) == count and len(coverages) == count,
            "parallel top/coverage arrays must align with the history strip")
    return parse_recipe([{"top": top, "coverage": coverage}
                         for top, coverage in zip(tops, coverages)], count)


def parse_directive(raw, count, recipe):
    """Initial edit directive, aligned to cells.

    A cell entry is ``{"cell": i, "top": 12}`` (coverage inherits the old
    coverage), ``{"cell": i, "remove": true}`` (top stripped, coverage 0),
    or a bare integer top colour for the aligned position.
    """
    require(isinstance(raw, list) and len(raw) == count, "directive must align with order cells")
    directive = []
    for position, item in enumerate(raw):
        cell = position
        if isinstance(item, dict):
            if "cell" in item:
                cell = integer(item["cell"])
                require(0 <= cell < count, "directive cell index out of range")
            removed = bool(pick(item, "remove", "removed", "remove_top", "bare", default=False))
            has_coverage = any(name in item for name in ("coverage", "alpha", "opacity"))
            coverage = (shade(pick(item, "coverage", "alpha", "opacity"), "directive coverage")
                        if has_coverage else recipe[cell]["coverage"])
            top_raw = pick(item, "top", "color", "top_color")
            if removed or coverage == 0:
                coverage, removed = 0, True
                top = shade(top_raw if top_raw is not None else recipe[cell]["top"],
                            f"cell {cell} directive top")
            else:
                require(top_raw is not None, "directive cell requires a top shade")
                top = shade(top_raw, f"cell {cell} directive top")
            directive.append({"cell": cell, "top": top, "coverage": coverage, "removed": removed})
        elif type(item) is int:
            directive.append({"cell": cell, "top": shade(item, f"cell {cell} directive top"),
                              "coverage": recipe[cell]["coverage"], "removed": False})
        else:
            raise Rejected("invalid directive cell")
    require(sorted(entry["cell"] for entry in directive) == list(range(count)),
            "directive must cover every cell exactly once")
    directive.sort(key=lambda entry: entry["cell"])
    return directive


def parse_boundaries(raw, default=("cut", "whole")):
    if raw is None:
        return list(default)
    require(isinstance(raw, list) and bool(raw), "boundaries must be a nonempty list")
    boundaries = []
    for item in raw:
        boundary = token(item)
        require(boundary in ALLOWED_BOUNDARIES, "unknown delivery boundary")
        require(boundary not in boundaries, "duplicate delivery boundary")
        boundaries.append(boundary)
    return boundaries


def parse_cell_selection(args, count):
    raw = pick(args, "cells", "indices")
    if raw is None:
        raw = pick(args, "cell", "index")
    if raw is None:
        return list(range(count))
    if type(raw) is int:
        raw = [raw]
    require(isinstance(raw, list) and bool(raw), "cells must be integer cell indices")
    cells = []
    for value in raw:
        require(type(value) is int and 0 <= value < count, "cell index out of range")
        require(value not in cells, "duplicate cell in selection")
        cells.append(value)
    return cells


def apply_changes(directive, changes):
    """Return a new directive with revision changes applied."""
    require(isinstance(changes, list) and bool(changes), "revision requires cell changes")
    result = [dict(entry) for entry in directive]
    by_cell = {entry["cell"]: entry for entry in result}
    for change in changes:
        require(isinstance(change, dict), "invalid revision change")
        cell = integer(pick(change, "cell", "index"))
        require(cell in by_cell, "revision targets an unknown cell")
        target = by_cell[cell]
        remove = bool(pick(change, "remove", "removed", "remove_top", default=False))
        coverage_raw = pick(change, "coverage", "alpha", "opacity")
        if remove:
            target["coverage"] = 0
            target["removed"] = True
        if any(name in change for name in ("top", "color", "top_color")):
            target["top"] = shade(pick(change, "top", "color", "top_color"),
                                  f"revision cell {cell} top")
        if coverage_raw is not None:
            target["coverage"] = shade(coverage_raw, f"revision cell {cell} coverage")
            target["removed"] = target["coverage"] == 0
        elif remove and not any(name in change for name in ("top", "color", "top_color")):
            # A bare removal keeps the recorded top shade but hides it.
            pass
    return sorted(result, key=lambda entry: entry["cell"])


# ---------------------------------------------------------------------------
# Order loading and evaluation
# ---------------------------------------------------------------------------

def load_order(db, identity):
    row = one(db, "SELECT * FROM rework_orders WHERE id=?", (token(identity),))
    return {
        "id": row["id"],
        "history": json.loads(row["history"]),
        "recipe": json.loads(row["recipe"]),
        "directive": json.loads(row["directive"]),
        "render_job": row["render_job"],
        "boundaries": json.loads(row["boundaries"]),
        "operator": row["operator"],
        "created_at": row["created_at"],
        "authorized": json.loads(row["authorized"]),
    }


def current_directive(db, order_id):
    """Return (version, directive, latest_revision_row). Version 0 is the
    original registered instruction; revision seq numbers start at 1."""
    revision = db.execute(
        "SELECT * FROM rework_revisions WHERE order_id=? ORDER BY seq DESC LIMIT 1",
        (order_id,)).fetchone()
    if revision is None:
        order = load_order(db, order_id)
        return 0, order["directive"], None
    return revision["seq"], json.loads(revision["directive"]), revision


def evaluate(history, recipe, directive, bottoms=None):
    """Evaluate every cell under a directive.

    With ``bottoms`` (the verified actual plate pixels) each cell is exact.
    Otherwise each cell enumerates outputs over the bottom shades admissible
    from the historical flattening; a single output is ``determinate`` (a
    provable cut), several outputs are ``pending``.
    """
    cells = []
    for i, (historical, old, new) in enumerate(zip(history, recipe, directive)):
        admissible = recheck_cell(historical, old["top"], old["coverage"])
        entry = {
            "cell": i,
            "history": historical,
            "old_top": old["top"],
            "old_coverage": old["coverage"],
            "directive_top": new["top"],
            "directive_coverage": new["coverage"],
            "removed": bool(new.get("removed", new["coverage"] == 0)),
            "bottom_candidates": admissible,
        }
        if bottoms is not None:
            bottom = bottoms[i]
            entry["bottom"] = bottom
            entry["pixel"] = compose_cell(new["top"], new["coverage"], bottom)
            entry["status"] = "exact"
            entry["output_candidates"] = [entry["pixel"]]
        else:
            outputs = sorted({compose_cell(new["top"], new["coverage"], bottom)
                              for bottom in admissible})
            entry["output_candidates"] = outputs
            if len(outputs) == 1:
                entry["pixel"] = outputs[0]
                entry["status"] = "determinate"
            else:
                entry["pixel"] = None
                entry["status"] = "pending"
        cells.append(entry)
    if bottoms is not None:
        status = "exact"
    elif all(entry["status"] == "determinate" for entry in cells):
        status = "determinate"
    else:
        status = "pending"
    return {"status": status, "cells": cells}


def verify_bottom_job(db, order, job_id):
    """Prove a farm job is the order's supplementary bottom plate.

    Two gates, both required:

    1. job identity -- the cited job must be the render job registered for
       this order (a same-coloured plate from another job is rejected even
       though its pixels reconstruct the history);
    2. reconstruction -- the job's acknowledged actual pixels, used as the
       bottom under the recorded old top recipe, must reproduce the recorded
       historical strip exactly.
    """
    job_id = token(job_id)
    lease, pixels, alpha = layer(db, job_id)
    require(len(pixels) == len(order["history"]), "bottom plate width does not match the order strip")
    if order["render_job"] is not None:
        require(job_id == order["render_job"],
                f"bottom image job {job_id!r} is not the registered supplementary render "
                f"{order['render_job']!r} for this order")
    recomputed = [compose_cell(recipe["top"], recipe["coverage"], bottom)
                  for recipe, bottom in zip(order["recipe"], pixels)]
    require(recomputed == order["history"],
            f"bottom pixels {pixels} do not reconstruct the historical strip "
            f"{order['history']} with the recorded top recipe (recomputed {recomputed})")
    return {"job": job_id, "lease": lease, "pixels": pixels, "alpha": alpha,
            "recomputed_history": recomputed}


def binding_row(db, order_id):
    row = db.execute("SELECT * FROM bottom_bindings WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        return None
    return {"order_id": row["order_id"], "job": row["job"], "lease": row["lease"],
            "pixels": json.loads(row["pixels"]), "alpha": json.loads(row["alpha"]),
            "recomputed": json.loads(row["recomputed"]), "checksum": row["checksum"],
            "at": row["at"]}


def store_binding(db, order_id, verified, at):
    checksum = digest([order_id, verified["job"], verified["pixels"], verified["recomputed_history"]])
    db.execute("""INSERT INTO bottom_bindings
        (order_id,job,lease,pixels,alpha,recomputed,checksum,at) VALUES (?,?,?,?,?,?,?,?)""",
               (order_id, verified["job"], verified["lease"], encode(verified["pixels"]),
                encode(verified["alpha"]), encode(verified["recomputed_history"]), checksum, at))
    return {"order": order_id, **verified, "checksum": checksum, "at": at, "bound": True}


# ---------------------------------------------------------------------------
# Commands: pure review / cut analysis
# ---------------------------------------------------------------------------

def recheck(db, args):
    """Reconcile one historical cell (or every cell of a registered order)."""
    if pick(args, "order", "order_id") is not None:
        order = load_order(db, pick(args, "order", "order_id"))
        return {"order": order["id"],
                "cells": [{"cell": i, "history": h,
                           "old_top": recipe["top"], "old_coverage": recipe["coverage"],
                           "bottoms": recheck_cell(h, recipe["top"], recipe["coverage"])}
                          for i, (h, recipe) in enumerate(zip(order["history"], order["recipe"]))]}
    history = shade(pick(args, "history", "pixel", "value"), "historical pixel")
    old_top = shade(pick(args, "top", "old_top", "color"), "old top")
    coverage = shade(pick(args, "coverage", "old_coverage", "alpha"), "old coverage")
    bottoms = recheck_cell(history, old_top, coverage)
    matches = [{"bottom": b, "pixel": compose_cell(old_top, coverage, b)} for b in bottoms]
    return {"history": history, "old_top": old_top, "old_coverage": coverage,
            "bottoms": bottoms, "admissible_bottoms": bottoms,
            "candidate_bottoms": bottoms, "valid_bottoms": bottoms,
            "candidates": matches, "matches": matches}


def cut(db, args):
    """Analyse a cut piece; signable when the output is forced for all
    historically admissible bottoms, otherwise return the pending values."""
    history = shade(pick(args, "history", "pixel", "value"), "historical pixel")
    old_top = shade(pick(args, "old_top", "top", "old_color"), "old top")
    coverage = shade(pick(args, "coverage", "old_coverage", "alpha"), "coverage")
    new_top = shade(pick(args, "top", "new_top", "color", "cut_top"), "new top")
    new_coverage = pick(args, "new_coverage", "cut_coverage")
    if new_coverage is not None:
        new_coverage = shade(new_coverage, "new coverage")
    return analyze_cut(history, old_top, coverage, new_top, new_coverage)


# ---------------------------------------------------------------------------
# Order registration, revision, preview and boundary choice
# ---------------------------------------------------------------------------

def register_order(db, args):
    order_id = token(pick(args, "order", "order_id", "work_order", "ticket", "commission", "id"))
    require(not db.execute("SELECT 1 FROM rework_orders WHERE id=?", (order_id,)).fetchone(),
            "rework order already registered")
    history = parse_shade_list(pick(args, "history", "strip", "pixels", "values"), "historical strip")
    recipe = parse_recipe_args(args, len(history))
    directive = parse_directive(pick(args, "directive", "instruction", "edit", "initial_directive",
                                    "edits"),
                                len(history), recipe)
    render_job = pick(args, "render_job", "bottom_job", "supplement_job", "bottom")
    if render_job is not None:
        render_job = token(render_job)
    boundaries = parse_boundaries(pick(args, "boundaries", "authorized", "delivery_boundaries", "limits"))
    operator = token(pick(args, "operator", "signer", "clerk") or "duty-officer")
    at = clock_value(args, "at", "time")
    commission = pick(args, "commission", "authorization", "authority", "confirmation", "mandate")
    authorized = {"commission": commission, "boundaries": boundaries, "operator": operator,
                  "note": "same commission authorizes both a provable cut delivery and a whole-strip delivery"}
    for i, historical in enumerate(history):
        require(bool(recheck_cell(historical, recipe[i]["top"], recipe[i]["coverage"])),
                f"historical cell {i} cannot be reconciled with its recorded top recipe")
    db.execute("""INSERT INTO rework_orders
        (id,history,recipe,directive,render_job,boundaries,operator,created_at,authorized)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (order_id, encode(history), encode(recipe), encode(directive), render_job,
         encode(boundaries), operator, at, encode(authorized)))
    return {"order": order_id, "history": history, "recipe": recipe, "directive": directive,
            "render_job": render_job, "boundaries": boundaries, "operator": operator,
            "at": at, "registered": True}


def revise(db, args):
    order_id = token(pick(args, "order", "order_id", "work_order", "ticket", "commission"))
    order = load_order(db, order_id)
    revision_id = token(pick(args, "revision", "revision_id", "erratum", "amendment",
                            "change_order", "id"))
    require(not db.execute("SELECT 1 FROM rework_revisions WHERE id=?", (revision_id,)).fetchone(),
            "revision already registered")
    changes = pick(args, "changes", "change")
    if changes is None and pick(args, "cell", "index") is not None:
        changes = [{"cell": pick(args, "cell", "index"),
                   "top": pick(args, "top", "color"),
                   **({"coverage": args["coverage"]} if "coverage" in args else {})}]
    require(isinstance(changes, list), "revision requires cell changes")
    version, directive, _ = current_directive(db, order_id)
    new_directive = apply_changes(directive, changes)
    seq = version + 1
    reason = str(pick(args, "reason", "note", "description") or "registered rework revision")
    at = clock_value(args, "at", "time")
    render_job = pick(args, "render_job", "bottom_job", "supplement_job")
    if render_job is not None:
        render_job = token(render_job)
        db.execute("UPDATE rework_orders SET render_job=? WHERE id=?", (render_job, order_id))
    db.execute("""INSERT INTO rework_revisions
        (id,order_id,seq,changes,directive,reason,at) VALUES (?,?,?,?,?,?,?)""",
        (revision_id, order_id, seq, encode(changes), encode(new_directive), reason, at))
    # The revision binds only the not-yet-delivered scope; already issued
    # receipts stay immutable and keep their original sign-off basis.
    delivered = delivered_cells(db, order_id)
    effects = []
    for change in changes:
        cell = integer(pick(change, "cell", "index"))
        if cell in delivered:
            effect = "already_delivered"
            lock = delivered[cell]
        else:
            effect = "applied_to_undelivered"
            lock = None
        effects.append({"revision": revision_id, "cell": cell, "change": change,
                        "effect": effect, "delivery": lock})
    return {"revision": revision_id, "order": order_id, "seq": seq, "version": seq,
            "changes": changes, "directive": new_directive, "reason": reason, "at": at,
            "effects": effects}


def preview(db, args):
    order_id = token(pick(args, "order", "order_id", "work_order", "ticket"))
    order = load_order(db, order_id)
    version, directive, _ = current_directive(db, order_id)
    changes = pick(args, "changes")
    if changes is None and pick(args, "top", "new_top") is not None:
        changes = [{"cell": pick(args, "cell", "index", default=0),
                    "top": pick(args, "top", "new_top", "color")}]
    evaluated_directive = apply_changes(directive, changes) if changes else directive
    binding = binding_row(db, order_id)
    bottoms = binding["pixels"] if binding is not None and pick(args, "use_bound_bottom", default=True) else None
    evaluation = evaluate(order["history"], order["recipe"], evaluated_directive, bottoms)
    preview_id = token(pick(args, "preview", "preview_id", "id", "number")
                      or f"preview-{order_id}-{db.execute('SELECT count(*) FROM rework_previews WHERE order_id=?', (order_id,)).fetchone()[0] + 1}")
    require(not db.execute("SELECT 1 FROM rework_previews WHERE id=?", (preview_id,)).fetchone(),
            "preview id already used")
    at = clock_value(args, "at", "time")
    record = {"preview": preview_id, "order": order_id, "version": version,
              "directive": evaluated_directive, "evaluation": evaluation,
              "used_bottom_job": binding["job"] if bottoms is not None else None,
              "note": pick(args, "note", "reason"), "at": at}
    db.execute("INSERT INTO rework_previews VALUES (?,?,?,?,?)",
               (preview_id, order_id, version, encode(record), at))
    return record


def elect_boundary(db, args):
    order_id = token(pick(args, "order", "order_id", "work_order", "ticket"))
    order = load_order(db, order_id)
    boundary = token(pick(args, "boundary", "choice", "route", "first_effective_boundary"))
    require(boundary in ("cut", "whole"), "delivery boundary must be 'cut' or 'whole'")
    require(boundary in order["boundaries"], "delivery boundary not authorized by the commission")
    operator = token(pick(args, "operator", "signer", "clerk") or order["operator"])
    at = clock_value(args, "at", "time")
    require(not db.execute("SELECT 1 FROM boundary_choices WHERE order_id=?", (order_id,)).fetchone(),
            "delivery boundary already chosen for this order")
    db.execute("INSERT INTO boundary_choices VALUES (?,?,?,?)", (order_id, boundary, operator, at))
    return {"order": order_id, "boundary": boundary, "operator": operator, "at": at}


def bind_bottom(db, args):
    order_id = token(pick(args, "order", "order_id", "work_order", "ticket"))
    order = load_order(db, order_id)
    job_id = pick(args, "job", "bottom_job", "source_job", "render_job")
    require(job_id is not None, "a bottom render job is required")
    verified = verify_bottom_job(db, order, job_id)
    existing = binding_row(db, order_id)
    require(existing is None or existing["job"] == verified["job"],
            "order is already bound to a different bottom job")
    at = clock_value(args, "at", "time")
    if existing is None:
        return store_binding(db, order_id, verified, at)
    return {"order": order_id, **verified, "checksum": existing["checksum"], "at": existing["at"],
            "bound": True, "already_bound": True}


# ---------------------------------------------------------------------------
# Delivery issuance and readback
# ---------------------------------------------------------------------------

def delivered_cells(db, order_id):
    """Map cell index -> delivery summary for every issued receipt."""
    mapping = {}
    for row in db.execute("SELECT * FROM delivery_receipts WHERE order_id=? ORDER BY at,id", (order_id,)):
        cells = json.loads(row["cells"])
        pixels = json.loads(row["pixels"])
        for position, cell in enumerate(cells):
            mapping[cell] = {"delivery": row["id"], "pixel": pixels[position], "kind": row["kind"]}
    return mapping


def delivery_checksum(delivery_id, order_id, cells, pixels, version, basis, at):
    return digest({"delivery": delivery_id, "order": order_id, "cells": cells,
                   "pixels": pixels, "version": version, "basis": basis, "at": at})


def validate_basis(basis):
    """Re-run the signed math and provenance recorded in a delivery basis."""
    for entry in basis.get("cells", []):
        top, coverage = entry["directive_top"], entry["directive_coverage"]
        if entry.get("status") == "exact":
            if compose_cell(top, coverage, entry["bottom"]) != entry["pixel"]:
                return False
        else:
            outputs = sorted({compose_cell(top, coverage, bottom)
                              for bottom in entry["bottom_candidates"]})
            if outputs != entry.get("output_candidates"):
                return False
            if entry["status"] == "determinate":
                if len(outputs) != 1 or entry.get("pixel") != outputs[0]:
                    return False
            elif entry.get("pixel") is not None:
                return False
    bottom = basis.get("bottom")
    if bottom is not None:
        recomputed = [compose_cell(recipe["top"], recipe["coverage"], pixel)
                      for recipe, pixel in zip(basis["recipe"], bottom["pixels"])]
        if recomputed != bottom["recomputed_history"] or recomputed != basis["history"]:
            return False
    return True


def issue_delivery(db, args, forced_kind=None, require_bottom=False):
    order_id = token(pick(args, "order", "order_id", "work_order", "ticket", "commission"))
    order = load_order(db, order_id)
    delivery_id = token(pick(args, "delivery", "delivery_id", "receipt", "receipt_id",
                            "number", "name", "id"))
    require(not db.execute("SELECT 1 FROM delivery_receipts WHERE id=?", (delivery_id,)).fetchone(),
            "delivery number already issued")
    count = len(order["history"])
    cells = parse_cell_selection(args, count)
    version, directive, _ = current_directive(db, order_id)

    kind = forced_kind or pick(args, "kind", "type")
    if kind is None:
        kind = "whole" if cells == list(range(count)) else "cut"
    boundary = pick(args, "boundary", "boundary_kind")
    if boundary is None:
        boundary = "whole" if kind == "whole" else "cut"

    if kind == "whole":
        require(cells == list(range(count)), "whole-strip delivery must cover every cell")
        require("whole" in order["boundaries"], "whole-strip delivery boundary not authorized")
    elif kind == "cut":
        require("cut" in order["boundaries"], "provable-cut delivery boundary not authorized")
    elif kind == "supplement":
        require("cut" in order["boundaries"], "supplemental delivery belongs to the cut delivery boundary")
        require(bool(delivered_cells(db, order_id)), "supplement requires an earlier issued delivery")
    else:
        raise Rejected("unknown delivery kind")
    if boundary in ALLOWED_BOUNDARIES and boundary != kind and not (
            kind == "supplement" and boundary == "cut"):
        require(boundary in order["boundaries"], "delivery boundary not authorized")

    operator = token(pick(args, "operator", "signer", "clerk") or order["operator"])
    at = clock_value(args, "at", "time")

    bottom_job = pick(args, "bottom_job", "job", "source_job", "render_job",
                      "bottom", "bottom_plate", "layer", "source", "plate")
    binding = binding_row(db, order_id)
    if bottom_job is None and binding is not None:
        bottom_job = binding["job"]
    verified = None
    if bottom_job is not None:
        verified = verify_bottom_job(db, order, bottom_job)
        if binding is None:
            store_binding(db, order_id, verified, at)
        else:
            require(binding["job"] == verified["job"],
                    "order is already bound to a different bottom job")
    elif require_bottom:
        raise Rejected("release requires the registered supplementary bottom render job")

    evaluation = evaluate(order["history"], order["recipe"], directive,
                          bottoms=verified["pixels"] if verified is not None else None)
    selected = [evaluation["cells"][cell] for cell in cells]
    pending = [entry["cell"] for entry in selected if entry["status"] == "pending"]
    require(not pending,
            f"delivery {delivery_id} blocked: cell(s) {pending} have undetermined pixels "
            f"(pending candidates must be resolved by the acknowledged bottom plate)")
    pixels = [entry["pixel"] for entry in selected]

    basis = {
        "formula": "floor((top*coverage + bottom*(16-coverage))/16)",
        "scale": SHADE,
        "order": order_id,
        "commission": order["authorized"],
        "boundary": boundary,
        "kind": kind,
        "operator": operator,
        "directive_version": version,
        "directive": directive,
        "history": order["history"],
        "recipe": order["recipe"],
        "cells": selected,
        "bottom": None if verified is None else {
            "job": verified["job"], "lease": verified["lease"],
            "pixels": verified["pixels"], "alpha": verified["alpha"],
            "recomputed_history": verified["recomputed_history"],
        },
    }
    checksum = delivery_checksum(delivery_id, order_id, cells, pixels, version, basis, at)
    record = {"delivery": delivery_id, "order": order_id, "kind": kind, "boundary": boundary,
              "cells": cells, "pixels": pixels, "version": version, "directive": directive,
              "basis": basis, "operator": operator, "at": at, "checksum": checksum,
              "status": "issued"}
    db.execute("""INSERT INTO delivery_receipts
        (id,order_id,kind,boundary,cells,pixels,version,directive,basis,operator,at,checksum)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
               (delivery_id, order_id, kind, boundary, encode(cells), encode(pixels), version,
                encode(directive), encode(basis), operator, at, checksum))
    return record


def deliver(db, args):
    return issue_delivery(db, args)


def release_cell(db, args):
    # Releasing an opened cell (top removed) is always evidence-backed by the
    # registered, acknowledged supplementary bottom plate.
    return issue_delivery(db, args, forced_kind="supplement", require_bottom=True)


def delivery_from_row(row):
    record = {
        "delivery": row["id"], "order": row["order_id"], "kind": row["kind"],
        "boundary": row["boundary"], "cells": json.loads(row["cells"]),
        "pixels": json.loads(row["pixels"]), "version": row["version"],
        "directive": json.loads(row["directive"]), "basis": json.loads(row["basis"]),
        "operator": row["operator"], "at": row["at"], "checksum": row["checksum"],
        "status": "issued",
    }
    expected = delivery_checksum(record["delivery"], record["order"], record["cells"],
                                 record["pixels"], record["version"], record["basis"], record["at"])
    require(expected == row["checksum"], "delivery receipt checksum mismatch")
    require(validate_basis(record["basis"]), "delivery sign-off basis failed re-validation")
    record["checksum_valid"] = True
    record["basis_valid"] = True
    return record


def read_delivery(db, args):
    delivery_id = token(pick(args, "delivery", "delivery_id", "receipt", "receipt_id",
                             "number", "id", "name"))
    row = db.execute("SELECT * FROM delivery_receipts WHERE id=?", (delivery_id,)).fetchone()
    require(row is not None, "unknown delivery receipt")
    return delivery_from_row(row)


# ---------------------------------------------------------------------------
# Order tracking: delivered / preview-only / awaiting re-render
# ---------------------------------------------------------------------------

def order_status(db, args):
    order_id = token(pick(args, "order", "order_id", "work_order", "ticket"))
    order = load_order(db, order_id)
    version, directive, latest = current_directive(db, order_id)
    count = len(order["history"])

    deliveries = []
    delivered = {}
    for row in db.execute("SELECT * FROM delivery_receipts WHERE order_id=? ORDER BY at,id",
                          (order_id,)):
        record = delivery_from_row(row)
        deliveries.append({"delivery": record["delivery"], "kind": record["kind"],
                           "boundary": record["boundary"], "cells": record["cells"],
                           "pixels": record["pixels"], "version": record["version"],
                           "operator": record["operator"], "at": record["at"],
                           "checksum": record["checksum"]})
        for position, cell in enumerate(record["cells"]):
            delivered[cell] = {"delivery": record["delivery"], "pixel": record["pixels"][position],
                               "kind": record["kind"]}

    previews = []
    previewed_cells = set()
    for row in db.execute("SELECT * FROM rework_previews WHERE order_id=? ORDER BY at,id",
                          (order_id,)):
        result = json.loads(row["result"])
        previews.append({"preview": row["id"], "version": row["version"], "at": row["at"],
                         "status": result["evaluation"]["status"],
                         "used_bottom_job": result.get("used_bottom_job")})
        for entry in result["evaluation"]["cells"]:
            previewed_cells.add(entry["cell"])

    revisions = [{"revision": row["id"], "seq": row["seq"], "changes": json.loads(row["changes"]),
                  "reason": row["reason"], "at": row["at"]}
                 for row in db.execute("SELECT * FROM rework_revisions WHERE order_id=? ORDER BY seq",
                                        (order_id,))]
    choice_row = db.execute("SELECT * FROM boundary_choices WHERE order_id=?", (order_id,)).fetchone()
    choice = None if choice_row is None else {"boundary": choice_row["boundary"],
                                              "operator": choice_row["operator"], "at": choice_row["at"]}
    binding = binding_row(db, order_id)

    evaluation = evaluate(order["history"], order["recipe"], directive,
                          bottoms=binding["pixels"] if binding is not None else None)
    current_by_cell = {entry["cell"]: entry for entry in evaluation["cells"]}

    cells = []
    delivered_cells_list, preview_only_cells, pending_render_cells, ready_cells = [], [], [], []
    for i in range(count):
        entry = current_by_cell[i]
        is_delivered = i in delivered
        is_previewed = i in previewed_cells
        awaiting = entry["status"] == "pending" and binding is None
        if is_delivered:
            phase = "delivered"
            delivered_cells_list.append(i)
        elif is_previewed:
            phase = "preview_only"
        elif awaiting:
            phase = "pending_render"
        else:
            phase = "ready"
        # Buckets are orthogonal where the workflow allows: a previewed cell
        # can still be waiting for the supplementary render.
        if not is_delivered and is_previewed:
            preview_only_cells.append(i)
        if awaiting and not is_delivered:
            pending_render_cells.append(i)
        if not is_delivered and not is_previewed and not awaiting:
            ready_cells.append(i)
        cells.append({"cell": i, "phase": phase, "delivered": is_delivered,
                      "previewed": is_previewed, "awaiting_render": awaiting,
                      "delivery": delivered.get(i),
                      "current_status": entry["status"],
                      "current_pixel": entry["pixel"],
                      "output_candidates": entry["output_candidates"]})

    customer_strip = [delivered[i]["pixel"] if i in delivered else None for i in range(count)]
    return {
        "order": order_id,
        "history": order["history"],
        "current_version": version,
        "current_directive": directive,
        "registered_render_job": order["render_job"],
        "authorized_boundaries": order["boundaries"],
        "chosen_boundary": choice,
        "bound_bottom": None if binding is None else {
            "job": binding["job"], "lease": binding["lease"], "pixels": binding["pixels"],
            "recomputed_history": binding["recomputed"]},
        "revisions": revisions,
        "previews": previews,
        "deliveries": deliveries,
        "cells": cells,
        "delivered_cells": delivered_cells_list,
        "preview_only_cells": preview_only_cells,
        "pending_render_cells": pending_render_cells,
        "ready_cells": ready_cells,
        "customer_strip": customer_strip,
        "customer_result": customer_strip if all(value is not None for value in customer_strip) else None,
    }


def inspect(db):
    return {
        "frame_strips": rows(db, "SELECT * FROM frame_strips ORDER BY id"),
        "rework_orders": rows(db, "SELECT * FROM rework_orders ORDER BY id"),
        "rework_revisions": rows(db, "SELECT * FROM rework_revisions ORDER BY order_id,seq"),
        "rework_previews": rows(db, "SELECT * FROM rework_previews ORDER BY order_id,at,id"),
        "boundary_choices": rows(db, "SELECT * FROM boundary_choices ORDER BY order_id"),
        "bottom_bindings": rows(db, "SELECT * FROM bottom_bindings ORDER BY order_id"),
        "delivery_receipts": rows(db, "SELECT * FROM delivery_receipts ORDER BY at,id"),
    }


COMMANDS = {
    # Original strip composition
    "build": build,
    "read": read,
    # Pure historical review and cut analysis
    "recheck": recheck,
    "verify": recheck,
    "reconcile": recheck,
    "cut": cut,
    "cut_piece": cut,
    "cut_cell": cut,
    "evaluate_cut": cut,
    "analyze_cut": cut,
    "analyze": cut,
    "plan_cut": cut,
    "preview_cut": cut,
    "plan": cut,
    "review": recheck,
    # Rework commission and errata
    "register_order": register_order,
    "rework_order": register_order,
    "create_order": register_order,
    "open_order": register_order,
    "register": register_order,
    "start_order": register_order,
    "rework": register_order,
    "open": register_order,
    "create": register_order,
    "ticket": register_order,
    "commission": register_order,
    "revise": revise,
    "revision": revise,
    "register_revision": revise,
    "erratum": revise,
    "errata": revise,
    "amend": revise,
    "amendment": revise,
    "correct": revise,
    "correction": revise,
    # Preview-only evaluation and boundary election
    "preview": preview,
    "preview_order": preview,
    "evaluate_order": preview,
    "elect_boundary": elect_boundary,
    "choose_boundary": elect_boundary,
    "select_boundary": elect_boundary,
    "elect": elect_boundary,
    "choose": elect_boundary,
    # Supplementary bottom-plate binding
    "bind_bottom": bind_bottom,
    "attach_bottom": bind_bottom,
    "accept_bottom": bind_bottom,
    "register_bottom": bind_bottom,
    "bind": bind_bottom,
    "attach": bind_bottom,
    # Issuable delivery and cell release
    "deliver": deliver,
    "issue_delivery": deliver,
    "issue_receipt": deliver,
    "sign_delivery": deliver,
    "issue": deliver,
    "sign": deliver,
    "delivery_issue": deliver,
    "release": release_cell,
    "release_cell": release_cell,
    "pass_cell": release_cell,
    "supplement": release_cell,
    "deliver_cell": release_cell,
    # Numbered delivery readback
    "read_delivery": read_delivery,
    "delivery_read": read_delivery,
    "read_delivery_receipt": read_delivery,
    "get_delivery": read_delivery,
    "read_receipt": read_delivery,
    "get_receipt": read_delivery,
    "receipt": read_delivery,
    "delivery_receipt": read_delivery,
    "delivery": read_delivery,
    # Order tracking / state distinction
    "order_status": order_status,
    "delivery_status": order_status,
    "order_state": order_status,
    "read_order": order_status,
    "track_order": order_status,
    "status": order_status,
    "state": order_status,
    "track": order_status,
    "summary": order_status,
    "order": order_status,
}
