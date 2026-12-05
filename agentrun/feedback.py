"""Private inbox for comments anchored to previously published workspace snapshots."""

import hashlib
import json
import re
import time

from . import project

SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")


def init_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_publications (
        slug TEXT NOT NULL, version TEXT NOT NULL, hash TEXT NOT NULL, anchors TEXT NOT NULL,
        PRIMARY KEY (slug, version)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS feedback (
        id TEXT PRIMARY KEY, slug TEXT NOT NULL, version TEXT NOT NULL, thread TEXT NOT NULL,
        comment TEXT NOT NULL, anchor TEXT NOT NULL, body TEXT NOT NULL, received REAL NOT NULL,
        resolved REAL, resolution TEXT
    )""")


def record_publication(db, slug, version, sha256, anchors):
    init_schema(db)
    existing = db.execute("SELECT hash FROM workspace_publications WHERE slug=? AND version=?",
                          (slug, version)).fetchone()
    if existing and existing["hash"] != sha256:
        raise ValueError("This artifact version is already recorded with a different content hash")
    db.execute("INSERT OR IGNORE INTO workspace_publications VALUES (?, ?, ?, ?)",
               (slug, version, sha256, project.json_text(sorted(set(anchors)))))


def load_export(path):
    with path.open("rb") as file:
        data = file.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("Feedback export must be at most 2 MiB")
    doc = json.loads(data)
    if not isinstance(doc, dict) or not isinstance(doc.get("comments"), list):
        raise ValueError("Feedback export must contain artifact_slug, artifact_version and comments")
    if len(doc["comments"]) > 500:
        raise ValueError("Feedback export is limited to 500 comments per import")
    for key in ("artifact_slug", "artifact_version"):
        if not isinstance(doc.get(key), str) or not doc[key].strip() or len(doc[key]) > 160:
            raise ValueError(f"Feedback export must supply {key}")
    return doc


def ingest(db, doc):
    slug, version = doc["artifact_slug"], doc["artifact_version"]
    init_schema(db)
    with db:
        db.execute("BEGIN IMMEDIATE")
        publication = db.execute("SELECT anchors FROM workspace_publications WHERE slug=? AND version=?",
                                 (slug, version)).fetchone()
        if not publication:
            raise ValueError("Artifact version is not recorded. Record its private publication first.")
        anchors = set(json.loads(publication["anchors"]))
        imported = duplicate = 0
        for item in doc["comments"]:
            if not isinstance(item, dict):
                raise ValueError("Feedback comments must be objects")
            thread, comment, anchor, body = (item.get(key) for key in ("thread_id", "comment_id", "anchor", "body"))
            if any(not isinstance(key, str) or not SOURCE_ID.fullmatch(key) for key in (thread, comment)):
                raise ValueError("Each feedback comment requires valid thread_id and comment_id")
            if not isinstance(anchor, str) or anchor not in anchors:
                raise ValueError("A feedback anchor was absent from this publication")
            if not isinstance(body, str) or not body.strip() or len(body) > 16000 or "\0" in body:
                raise ValueError("Each feedback body must contain 1–16000 characters")
            key = hashlib.sha256(f"{slug}\0{thread}\0{comment}".encode()).hexdigest()[:24]
            existing = db.execute("SELECT anchor, body FROM feedback WHERE id=?", (key,)).fetchone()
            if existing:
                if existing["anchor"] != anchor or existing["body"] != body:
                    raise ValueError("A previously imported comment changed. Export it as a new revision ID.")
                duplicate += 1
                continue
            db.execute("INSERT INTO feedback VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                       (key, slug, version, thread, comment, anchor, body, time.time()))
            imported += 1
    return {"imported": imported, "duplicates": duplicate}


def items(db, *, all_items=False):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feedback'").fetchone():
        return []
    clause = "" if all_items else " WHERE resolved IS NULL"
    return [dict(row) for row in db.execute("SELECT * FROM feedback" + clause + " ORDER BY received, id")]


def resolve(db, key, note):
    if not note.strip() or len(note) > 8000 or "\0" in note:
        raise ValueError("Resolution must contain 1–8000 characters")
    init_schema(db)
    with db:
        row = db.execute("SELECT * FROM feedback WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("Unknown feedback ID")
        if row["resolved"] is not None and row["resolution"] != note:
            raise ValueError("This comment already has a recorded resolution")
        db.execute("UPDATE feedback SET resolved=?, resolution=? WHERE id=? AND resolved IS NULL",
                   (time.time(), note, key))
    return {"id": key, "state": "resolved"}
