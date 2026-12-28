"""Apply only independently witnessed facts to the lab's synthetic P projection."""

import sqlite3
from contextlib import closing, contextmanager
from typing import Iterator
from .protocol import Doc, need, same, verify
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
    # P can infer delivery from a merge even if released_sha is empty. Close the
    # complete synthetic membership, including NULL projects and the prior fact.
    others = db.execute(
        """SELECT project_id,task_id,pr_number,merge_sha,released_pr,released_sha,reconciliation
       FROM pipeline_merges WHERE id<>? AND (project_id=1 OR project_id IS NULL
       OR task_id IN (1505,1506)) ORDER BY task_id""",
        (row_id,),
    ).fetchall()
    same(
        others,
        [
            (1, 1505, 1580, pin["prior"], 1581, pin["prior"], ""),
            (1, 1506, 1585, pin["excluded"], None, None, ""),
        ],
        "conflict",
    )
    need(
        not db.execute(
            "SELECT 1 FROM release_merges WHERE project_id=1 AND release_pr<>?",
            (pin["pr"],),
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


@contextmanager
def transaction(book: Ledger) -> Iterator[sqlite3.Connection]:
    same(inventory(), book.boot["files"], "storage")
    with closing(sqlite3.connect("file:account.db?mode=rw", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        with db:
            db.execute("BEGIN IMMEDIATE")
            same(inventory(), book.boot["files"], "storage")
            yield db


def checked_history(book: Ledger, s: str) -> bool:
    packet = book.current.get("observed")
    if packet is None:
        return False
    installed = book.current.get("installed")
    need(installed is not None, "database")
    evidence = verify(book.boot, "observer", packet)
    same(evidence["installation"], installed, "database")
    same(evidence["deployed"], s, "database")
    return True


def record(
    db: sqlite3.Connection, book: Ledger, proof: Doc, observation: Doc | None
) -> str:
    s = proof["S"]
    witnessed = checked_history(book, s)
    validate(db, book.boot["site"], proof["pin"], s, witnessed)
    credit(db, proof["pin"], s)
    if observation is None:
        return "recorded"
    # Persist the signed evidence before making any deployment visible to P.
    # A failed commit can be retried with this witness but never creates a second send.
    if not witnessed:
        book.write("observed", observation)
    deployment(db, s)
    return "observed"
