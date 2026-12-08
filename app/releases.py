from collections import OrderedDict
from threading import Lock

from app.errors import Conflict, Missing
from app.inventory import change_number, rows_at_head_raw, snapshot_digest
from app.jsoncodec import integer, load
from app.policies import get
from app.postings import build

# Parsed snapshots are content-addressed by their verified checksum, so entries
# are safe to share across generations, databases and threads. Consumers must
# treat the returned record dicts as read-only.
_PARSED_SNAPSHOT_LIMIT = 16
_PARSED_SNAPSHOTS = OrderedDict()
_PARSED_SNAPSHOTS_LOCK = Lock()


def active(db):
    row = db.execute("SELECT releases.* FROM releases JOIN live USING(generation)").fetchone()
    return dict(row) if row else None


def require_generation(db, expected):
    integer(expected, "expected_generation")
    current = active(db)
    observed = current["generation"] if current else 0
    if observed != expected:
        raise Conflict("Publication changed", details={"generation": observed})
    return current


def get_release(db, generation):
    integer(generation, "generation", 1)
    row = db.execute("SELECT * FROM releases WHERE generation=?", (generation,)).fetchone()
    if row is None:
        raise Missing("Release does not exist")
    return dict(row)


def all_releases(db):
    return [dict(row) for row in db.execute("SELECT * FROM releases ORDER BY generation DESC LIMIT 100")]


def materialized(db, generation):
    return [(row["document_id"], row["sequence"], row["body"]) for row in db.execute(
        "SELECT * FROM release_documents WHERE generation=? ORDER BY document_id", (generation,))]


def _parsed_rows(checksum, rows):
    with _PARSED_SNAPSHOTS_LOCK:
        cached = _PARSED_SNAPSHOTS.get(checksum)
        if cached is not None:
            _PARSED_SNAPSHOTS.move_to_end(checksum)
            return cached
    parsed = [(key, sequence, load(body)) for key, sequence, body in rows]
    with _PARSED_SNAPSHOTS_LOCK:
        _PARSED_SNAPSHOTS[checksum] = parsed
        _PARSED_SNAPSHOTS.move_to_end(checksum)
        while len(_PARSED_SNAPSHOTS) > _PARSED_SNAPSHOT_LIMIT:
            _PARSED_SNAPSHOTS.popitem(last=False)
    return parsed


def checked_snapshot(db, release):
    rows = materialized(db, release["generation"])
    if snapshot_digest(rows) != release["checksum"]:
        raise Conflict("Published snapshot does not match its checksum")
    return _parsed_rows(release["checksum"], rows)


def publish(db, revision, expected, actor, reason="publish", target=None):
    previous = require_generation(db, expected)
    get(db, revision)
    if target is None:
        records = rows_at_head_raw(db)
    else:
        template = checked_snapshot(db, get_release(db, target))
        current_by_id = {key: (seq, body) for key, seq, body in rows_at_head_raw(db)}
        # A new value, ACL or withdrawal supersedes the historical value even during rollback.
        records = [(key, *current_by_id[key]) for key, _, _ in template if key in current_by_id]
    signature = snapshot_digest(records)
    high_water = change_number(db)
    if previous and reason == "publish" and all(
        previous[key] == value for key, value in
        (("checksum", signature), ("revision", revision), ("high_water", high_water))
    ):
        return previous
    generation = db.execute(
        "INSERT INTO releases(revision,parent,high_water,checksum,reason,actor) VALUES (?,?,?,?,?,?)",
        (revision, previous["generation"] if previous else None, high_water, signature, reason, actor)
    ).lastrowid
    db.executemany("INSERT INTO release_documents VALUES (?,?,?,?)",
                   [(generation, key, sequence, body) for key, sequence, body in records])
    build(db, generation, previous["generation"] if previous else None,
          [(key, sequence, load(body)) for key, sequence, body in records])
    db.execute("INSERT INTO live VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET generation=excluded.generation",
               (generation,))
    return get_release(db, generation)
