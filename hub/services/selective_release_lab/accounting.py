"""Apply only independently witnessed facts to the lab's synthetic P projection."""

import sqlite3
from contextlib import closing
from .protocol import Doc, need, same
from .schema import validate
from .storage import Ledger, inventory


def credit(db: sqlite3.Connection, pin: Doc, s: str) -> None:
    rows = db.execute(
        "SELECT id,project_id,pr_number,merge_sha,released_pr,released_sha,reconciliation "
        "FROM pipeline_merges WHERE task_id=3664"
    ).fetchall()
    need(len(rows) == 1, "ambiguous")
    row_id, project, pr, sha, old_pr, old_sha, reconciliation = rows[0]
    same([project, pr, sha, reconciliation], [1, 1588, pin["G"], ""], "source")
    conflict = db.execute(
        "SELECT 1 FROM pipeline_merges WHERE id<>? AND (project_id=1 OR project_id IS NULL) "
        "AND (pr_number=1588 OR merge_sha=? OR released_pr=? OR released_sha=?)",
        (row_id, pin["G"], pin["pr"], s),
    ).fetchone()
    need(not conflict, "conflict")
    need(
        not db.execute(
            "SELECT 1 FROM release_merges WHERE project_id=1 AND release_sha=? AND release_pr<>?",
            (s, pin["pr"]),
        ).fetchone(),
        "conflict",
    )
    watched = db.execute(
        "SELECT release_sha FROM release_merges WHERE project_id=1 AND release_pr=?",
        (pin["pr"],),
    ).fetchall()
    if old_pr == pin["pr"] and old_sha == s:
        need(watched == [(s,)], "conflict")
        return
    need(old_pr is None and old_sha in (None, "") and not watched, "conflict")
    db.execute(
        "INSERT INTO release_merges(project_id,release_pr,release_sha) VALUES(1,?,?)",
        (pin["pr"], s),
    )
    cursor = db.execute(
        "UPDATE pipeline_merges SET released_pr=?,released_sha=? "
        "WHERE id=? AND project_id=1 AND task_id=3664 AND pr_number=1588 AND merge_sha=? "
        "AND released_pr IS NULL AND COALESCE(released_sha,'')=''",
        (pin["pr"], s, row_id, pin["G"]),
    )
    need(cursor.rowcount == 1, "conflict")


def deployment(db: sqlite3.Connection, s: str) -> None:
    if db.execute(
        "SELECT 1 FROM releases WHERE project_id=1 AND deployed_sha=?", (s,)
    ).fetchone():
        return
    db.execute(
        "INSERT INTO releases(project_id,deployed_sha,ref,source) VALUES(1,?,'main','LAB/1')",
        (s,),
    )


def record(book: Ledger, proof: Doc, installed: bool) -> str:
    same(inventory(), book.boot["files"], "storage")
    with closing(sqlite3.connect("file:account.db?mode=rw", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        with db:
            db.execute("BEGIN IMMEDIATE")
            validate(db, book.boot["site"], proof["pin"], proof["S"])
            credit(db, proof["pin"], proof["S"])
            if installed:
                deployment(db, proof["S"])
    return "observed" if installed else "recorded"
