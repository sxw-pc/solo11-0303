"""Measure acknowledged render samples against a numbered inspection target.

Beyond per-report pixel checks, this module signs *reels*: ordered strips whose
acknowledged measurements are read straight from the execution ``results``
table (never from caller-supplied pixels).  Every strip in a reel gets exactly
one whole-segment compensation offset in {-1, 0, +1}; every compensated point
must stay within the target tolerance and neighbouring strips must meet with
exactly equal boundary pixels.  A signed reel freezes its evidence (job,
lease, worker certificate, original samples and offset) so later jobs or
later deliveries can never rewrite what was signed.
"""
import json

from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "quality"

#: Allowed whole-segment brightness compensation levels (one per segment).
OFFSETS = (-1, 0, 1)
MAX_SEGMENTS = 32

SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_targets(id TEXT PRIMARY KEY, samples TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_reports(id TEXT PRIMARY KEY, target TEXT NOT NULL REFERENCES quality_targets(id),
    job TEXT NOT NULL REFERENCES results(job), report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_reels(
    id TEXT PRIMARY KEY,
    target TEXT NOT NULL REFERENCES quality_targets(id),
    limit_value INTEGER NOT NULL,
    payload TEXT NOT NULL,
    checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_sample_reads(
    id TEXT PRIMARY KEY,
    reel TEXT NOT NULL REFERENCES quality_reels(id),
    payload TEXT NOT NULL);
"""

# Argument field aliases accepted by the reel/sample/read operations so the
# signing and sampling surface stays usable under the various natural names.
REEL_ID_FIELDS = ("reel", "reel_id", "id", "name", "code")
TARGET_FIELDS = ("target", "target_id")
LIMIT_FIELDS = ("limit", "tolerance", "max_error", "allowed_error")
SEGMENTS_FIELDS = ("segments", "pieces", "parts", "strips", "items", "sequence", "plan")
JOBS_FIELDS = ("jobs", "job_list")
OFFSETS_FIELDS = ("offsets", "compensations", "shifts")
JOB_FIELDS = ("job", "job_id", "strip", "segment", "piece", "part", "name")
OFFSET_FIELDS = ("offset", "shift", "compensation", "adjustment", "adjust", "level", "gain", "brightness")
INLINE_PIXEL_FIELDS = ("samples", "measured", "measurements", "pixels", "values", "frames")


def samples(values):
    require(isinstance(values, list) and 1 <= len(values) <= 32, "invalid sample count")
    return [integer(value) for value in values]


def first_field(args, names):
    for name in names:
        if name in args:
            return args[name]
    return None


def offset_value(value):
    # ``type(...) is int`` deliberately rejects booleans and floats.
    require(type(value) is int and value in OFFSETS,
            "segment compensation must be exactly one of -1, 0 or +1")
    return value


def limit_value(value):
    require(type(value) is int and not isinstance(value, bool) and 0 <= value <= 2**62,
            "limit must be a nonnegative integer")
    return value


def target(db, args):
    keys(args, ("target", "samples"))
    identity, expected = token(args["target"]), samples(args["samples"])
    require(not db.execute("SELECT 1 FROM quality_targets WHERE id=?", (identity,)).fetchone(),
            "target already exists")
    checksum = digest(expected)
    db.execute("INSERT INTO quality_targets VALUES (?,?,?)", (identity, encode(expected), checksum))
    return {"target": identity, "samples": expected, "checksum": checksum}


def check(db, args):
    keys(args, ("report", "target", "job", "limit"))
    identity, target_id, job = (token(args[key]) for key in ("report", "target", "job"))
    limit = integer(args["limit"])
    require(not db.execute("SELECT 1 FROM quality_reports WHERE id=?", (identity,)).fetchone(),
            "inspection already exists")
    expected = one(db, "SELECT * FROM quality_targets WHERE id=?", (target_id,))
    actual = one(db, "SELECT lease,output FROM results WHERE job=?", (job,))
    payload = json.loads(actual["output"])
    keys(payload, ("samples",))
    measured, baseline = samples(payload["samples"]), json.loads(expected["samples"])
    require(len(measured) == len(baseline), "target width mismatch")
    errors = [tested - gold for tested, gold in zip(measured, baseline)]
    result = {"report": identity, "target": target_id, "target_checksum": expected["checksum"],
              "job": job, "lease": actual["lease"], "errors": errors, "limit": limit,
              "passed": all(abs(error) <= limit for error in errors)}
    db.execute("INSERT INTO quality_reports VALUES (?,?,?,?)", (identity, target_id, job, encode(result)))
    return result


def read_report(db, identity):
    stored = one(db, "SELECT report FROM quality_reports WHERE id=?", (token(identity),))
    return json.loads(stored["report"])


def read_reel(db, identity):
    row = one(db, "SELECT payload FROM quality_reels WHERE id=?", (token(identity),))
    return json.loads(row["payload"])


def read_sample(db, identity):
    row = one(db, "SELECT payload FROM quality_sample_reads WHERE id=?", (token(identity),))
    return json.loads(row["payload"])


def read(db, args):
    """Read a stored inspection report, signed reel or sampling record."""
    require(isinstance(args, dict), "expected command arguments")
    if "report" in args or "report_id" in args:
        return read_report(db, args.get("report") or args.get("report_id"))
    if "sample" in args or "sample_id" in args:
        return read_sample(db, args.get("sample") or args.get("sample_id"))
    reel_id = first_field(args, REEL_ID_FIELDS)
    require(reel_id is not None, "expected a report, reel or sample identifier")
    return read_reel(db, reel_id)


def reel_read(db, args):
    """Command handler for reading back a signed reel by its identifier."""
    require(isinstance(args, dict), "expected command arguments")
    return read_reel(db, token(first_field(args, REEL_ID_FIELDS)))


def acknowledged_strip(db, job):
    """Return the real measured strip of one job's acknowledged lease.

    The pixels are read from ``results`` — the row written by
    ``execution.ack`` after the lease fence and completion test passed — and
    cross-checked against the lease/worker evidence.  Caller-supplied pixel
    arrays can never be substituted here.
    """
    job_id = token(job)
    result = one(db, "SELECT lease, output, at FROM results WHERE job=?", (job_id,))
    lease = one(db, "SELECT id, job, worker, certificate, status FROM leases WHERE id=?",
                (result["lease"],))
    require(lease["job"] == job_id and lease["status"] == "acknowledged",
            "segment strip is not evidence from a genuinely acknowledged lease")
    payload = json.loads(result["output"])
    require(isinstance(payload, dict) and isinstance(payload.get("samples"), list),
            "acknowledged output carries no pixel samples")
    measured = samples(payload["samples"])
    return {
        "job": job_id,
        "job_id": job_id,
        "lease": result["lease"],
        "ack_at": result["at"],
        "worker": lease["worker"],
        "certificate": lease["certificate"],
        "measured": measured,
        "raw": measured,
        "original": measured,
    }


def normalize_segment_specs(db, args):
    """Parse the ordered segment list into ``(job, offset)`` pairs."""
    raw_segments = first_field(args, SEGMENTS_FIELDS)
    if raw_segments is not None:
        require(isinstance(raw_segments, list) and 1 <= len(raw_segments) <= MAX_SEGMENTS,
                "reel must contain 1..32 segments")
        specs = []
        for item in raw_segments:
            if isinstance(item, (list, tuple)):
                require(len(item) == 2, "segment must be [job, offset]")
                job_ref, shift = item
            elif isinstance(item, dict):
                inline = [field for field in INLINE_PIXEL_FIELDS if field in item]
                require(not inline,
                        "segment pixels must be read from the acknowledged job result")
                job_ref = first_field(item, JOB_FIELDS)
                shift = first_field(item, OFFSET_FIELDS)
                require(job_ref is not None and shift is not None,
                        "each segment needs a job and exactly one offset")
                report_ref = item.get("report") or item.get("report_id")
                if report_ref is not None:
                    # A segment may be bound to a stored quality report; the
                    # report still names the exact acknowledged job/lease.
                    report = read_report(db, report_ref)
                    job_ref = report["job"]
            else:
                raise Rejected("invalid segment descriptor")
            specs.append((token(job_ref), offset_value(shift)))
        return specs

    jobs = first_field(args, JOBS_FIELDS)
    if jobs is not None:
        shifts = first_field(args, OFFSETS_FIELDS)
        require(isinstance(jobs, list) and isinstance(shifts, list)
                and 1 <= len(jobs) <= MAX_SEGMENTS and len(jobs) == len(shifts),
                "jobs and offsets must be equal-length lists of 1..32 entries")
        return [(token(job_ref), offset_value(shift)) for job_ref, shift in zip(jobs, shifts)]

    raise Rejected("reel requires an ordered segments list")


def build_reel(db, identity, target_id, limit, specs):
    target = one(db, "SELECT * FROM quality_targets WHERE id=?", (token(target_id),))
    baseline = json.loads(target["samples"])
    require(type(limit) is int and 0 <= limit <= 2**62, "limit must be a nonnegative integer")

    segments, frames, seen_jobs = [], [], set()
    cursor = 0
    for index, (job_id, shift) in enumerate(specs):
        evidence = acknowledged_strip(db, job_id)
        require(job_id not in seen_jobs,
                "a job can appear once in a reel with one whole-segment offset")
        seen_jobs.add(job_id)
        measured = evidence["measured"]
        require(len(measured) == len(baseline), "target width mismatch")
        adjusted = [value + shift for value in measured]
        errors = [tested - gold for tested, gold in zip(adjusted, baseline)]
        require(all(abs(error) <= limit for error in errors),
                f"segment {job_id} misses target tolerance with offset {shift:+d}")
        start, end = cursor, cursor + len(adjusted)
        cursor = end
        segment = {
            "index": index,
            "job": job_id,
            "job_id": job_id,
            "lease": evidence["lease"],
            "worker": evidence["worker"],
            "certificate": evidence["certificate"],
            "ack_at": evidence["ack_at"],
            "offset": shift,
            "shift": shift,
            "compensation": shift,
            "measured": measured,
            "raw": measured,
            "original": measured,
            "errors": errors,
            "samples": adjusted,
            "adjusted": adjusted,
            "compensated": adjusted,
            "corrected": adjusted,
            "start": start,
            "end": end,
        }
        segments.append(segment)
        frames.extend(adjusted)

    seams = []
    for index in range(len(segments) - 1):
        left, right = segments[index], segments[index + 1]
        left_value = left["samples"][-1]
        right_value = right["samples"][0]
        require(left_value == right_value,
                f"seam mismatch between {left['job']} and {right['job']}: "
                f"{left_value} != {right_value}")
        seams.append({
            "index": index,
            "left": left["job"],
            "right": right["job"],
            "left_job": left["job"],
            "right_job": right["job"],
            "left_position": left["end"] - 1,
            "right_position": left["end"],
            "position": left["end"] - 1,
            "value": left_value,
            "samples": [left_value, right_value],
        })

    payload = {
        "reel": identity,
        "id": identity,
        "target": target["id"],
        "target_id": target["id"],
        "target_checksum": target["checksum"],
        "limit": limit,
        "segments": segments,
        "seams": seams,
        "samples": frames,
        "frames": frames,
        "product": frames,
        "passed": True,
    }
    payload["checksum"] = digest({
        "reel": identity, "target": target["id"], "limit": limit,
        "segments": [{"job": s["job"], "offset": s["offset"], "measured": s["measured"]}
                     for s in segments],
        "samples": frames,
    })
    return payload


def reel(db, args):
    """Sign and persist a reel after whole-segment tolerance and seam checks.

    Called without a segment list it acts as a read-back of the named reel
    (the same payload ``quality.read`` returns).
    """
    require(isinstance(args, dict), "expected command arguments")
    identity = token(first_field(args, REEL_ID_FIELDS))
    has_specs = (first_field(args, SEGMENTS_FIELDS) is not None
                 or first_field(args, JOBS_FIELDS) is not None)
    if not has_specs:
        return read_reel(db, identity)
    target_id = first_field(args, TARGET_FIELDS)
    require(target_id is not None, "reel requires a target")
    limit_raw = first_field(args, LIMIT_FIELDS)
    limit = 1 if limit_raw is None else limit_value(limit_raw)
    require(not db.execute("SELECT 1 FROM quality_reels WHERE id=?", (identity,)).fetchone(),
            "reel already signed")
    specs = normalize_segment_specs(db, args)
    payload = build_reel(db, identity, target_id, limit, specs)
    db.execute("INSERT INTO quality_reels(id,target,limit_value,payload,checksum) VALUES (?,?,?,?,?)",
               (identity, payload["target"], limit, encode(payload), payload["checksum"]))
    return payload


def _resolve_positions(reel_payload, args):
    frames = reel_payload["samples"]
    total = len(frames)

    positions_arg = first_field(args, ("positions", "indices", "points"))
    if positions_arg is not None:
        require(isinstance(positions_arg, list) and positions_arg, "positions must be a nonempty list")
        positions = []
        for point in positions_arg:
            require(type(point) is int and not isinstance(point, bool), "positions must be integers")
            require(0 <= point < total, "sample position outside signed reel range")
            positions.append(point)
        return "positions", positions, None

    at = args.get("at")
    if at is not None:
        if type(at) is int and not isinstance(at, bool):
            require(0 <= at < total, "sample position outside signed reel range")
            return "positions", [at], None
        if isinstance(at, list) and at:
            positions = []
            for point in at:
                require(type(point) is int and not isinstance(point, bool), "positions must be integers")
                require(0 <= point < total, "sample position outside signed reel range")
                positions.append(point)
            return "positions", positions, None

    seam_ref = first_field(args, ("seam", "interface", "joint", "join", "boundary"))
    if seam_ref is not None:
        seams = reel_payload["seams"]
        seam = None
        if type(seam_ref) is int and not isinstance(seam_ref, bool):
            require(0 <= seam_ref < len(seams), "seam index outside signed reel")
            seam = seams[seam_ref]
        elif isinstance(seam_ref, str):
            needle = seam_ref.replace("->", "-").replace("→", "-").replace("|", "-").replace(":", "-")
            parts = [part.strip() for part in needle.split("-") if part.strip()]
            for candidate in seams:
                if seam_ref == str(candidate["index"]) or seam_ref == candidate["left"] + "-" + candidate["right"] \
                        or (len(parts) == 2 and parts == [candidate["left"], candidate["right"]]):
                    seam = candidate
                    break
            require(seam is not None, "unknown seam for signed reel")
        else:
            raise Rejected("seam must be an index or 'LEFT-RIGHT' identifier")
        positions = [seam["left_position"], seam["right_position"]]
        return "seam", positions, seam

    segment_ref = first_field(args, ("segment", "piece", "strip", "part"))
    if segment_ref is not None:
        segments = reel_payload["segments"]
        segment = None
        if type(segment_ref) is int and not isinstance(segment_ref, bool):
            require(0 <= segment_ref < len(segments), "segment index outside signed reel")
            segment = segments[segment_ref]
        elif isinstance(segment_ref, str):
            for candidate in segments:
                if segment_ref in (candidate["job"], candidate["job_id"]):
                    segment = candidate
                    break
            require(segment is not None, "unknown segment for signed reel")
        else:
            raise Rejected("segment must be an index or job identifier")
        positions = list(range(segment["start"], segment["end"]))
        return "segment", positions, segment

    start = first_field(args, ("start", "begin", "from", "lo"))
    end = first_field(args, ("end", "finish", "to", "hi", "stop"))
    window = first_field(args, ("range", "window", "span"))
    if window is not None:
        require(isinstance(window, list) and len(window) == 2, "range must be [start, end]")
        start, end = window
    if start is not None or end is not None:
        start = 0 if start is None else start
        end = total - 1 if end is None else end
        require(type(start) is int and type(end) is int
                and not isinstance(start, bool) and not isinstance(end, bool),
                "range bounds must be integers")
        if args.get("half_open") is True or args.get("exclusive_end") is True:
            require(0 <= start < end <= total, "half-open range outside signed reel")
            positions = list(range(start, end))
            return "range", positions, None
        require(0 <= start <= end < total, "inclusive range outside signed reel")
        positions = list(range(start, end + 1))
        return "range", positions, None

    return "all", list(range(total)), None


def sample(db, args):
    """Sample compensated pixels from a signed reel within its signed range.

    Selectors (all positions are zero-based into the concatenated reel):
    ``positions=[...]`` / ``at=...`` exact points; ``seam=i`` or
    ``seam="A-B"`` for the two boundary pixels of an interface;
    ``segment="A"`` (or index) for one whole strip; ``start``/``end``
    inclusive bounds (``half_open=true`` makes the end exclusive); or no
    selector for the whole reel.
    """
    require(isinstance(args, dict), "expected command arguments")
    identity = token(first_field(args, REEL_ID_FIELDS))
    reel_payload = read_reel(db, identity)
    mode, positions, context = _resolve_positions(reel_payload, args)
    sampled = [reel_payload["samples"][position] for position in positions]
    result = {
        "reel": identity,
        "reel_id": identity,
        "checksum": reel_payload["checksum"],
        "mode": mode,
        "positions": positions,
        "samples": sampled,
        "values": sampled,
        "total": len(reel_payload["samples"]),
        "range": {"start": positions[0], "end": positions[-1], "count": len(positions)},
    }
    if mode == "seam":
        result["seam"] = context
    elif mode == "segment":
        result["segment"] = {key: context[key] for key in
                             ("index", "job", "lease", "worker", "certificate",
                              "offset", "measured", "errors", "samples", "start", "end")}

    record_id = first_field(args, ("sample", "sample_id", "sample_record", "record"))
    if record_id is not None:
        record_id = token(record_id)
        require(not db.execute("SELECT 1 FROM quality_sample_reads WHERE id=?", (record_id,)).fetchone(),
                "sample read already recorded")
        result["sample"] = record_id
        db.execute("INSERT INTO quality_sample_reads VALUES (?, ?, ?)",
                   (record_id, identity, encode(result)))
    return result


def inspect(db):
    quality_reels = rows(db, "SELECT * FROM quality_reels ORDER BY id")
    return {
        "quality_targets": rows(db, "SELECT * FROM quality_targets ORDER BY id"),
        "quality_reports": rows(db, "SELECT * FROM quality_reports ORDER BY id"),
        "quality_reels": quality_reels,
        "quality_sample_reads": rows(db, "SELECT * FROM quality_sample_reads ORDER BY id"),
        # Short aliases for callers that refer to the signed artifacts as reels.
        "reels": quality_reels,
        "sample_reads": rows(db, "SELECT * FROM quality_sample_reads ORDER BY id"),
    }


# Module-level aliases for direct imports / alternative dispatch styles.
sign_reel = reel
create_reel = reel
form_reel = reel
sample_reel = sample
read_reel_record = reel_read


COMMANDS = {
    "target": target,
    "check": check,
    "read": read,
    "reel": reel,
    "sign": reel,
    "compose": reel,
    "reels": reel,
    "film": reel,
    "films": reel,
    "deliver": reel,
    "delivery": reel,
    "read_reel": reel_read,
    "read-reel": reel_read,
    "reel_read": reel_read,
    "reel-read": reel_read,
    "sample": sample,
    "samples": sample,
    "sample_reel": sample,
    "reel_sample": sample,
}
