"""Transactional selective accounting contract for the isolated receiver.

These are dedicated tables, NOT the Hub database. Its normal bulk stamp is
never used for a selection. Only the trusted receiver holds a connection.
"""

from __future__ import annotations

import sqlite3

from .engine import Receipt, validate_result
from .manifest import require
from .policy import Permit, SITE, SLOT, SIM_REFERENCE


def record(db: sqlite3.Connection, permit: Permit, receipt: Receipt) -> None:
    """Run inside the same fenced transaction as the fresh receipt read."""
    require(db.in_transaction, "account_unfenced")
    validate_result(permit, receipt)
    gate = permit.pin.anchors.gate
    key = (SITE, 3664, 1588, gate)
    result = (receipt.pr, receipt.result)
    args = (*key, *result)
    rows = db.execute(
        "SELECT release_pr,released_sha FROM selection WHERE "
        "project=? AND task=? AND source_pr=? AND source_sha=?",
        key,
    ).fetchall()
    if rows == [(None, None)]:
        n = db.execute(
            "UPDATE selection SET release_pr=?,released_sha=? WHERE "
            "project=? AND task=? AND source_pr=? AND source_sha=?"
            " AND release_pr IS NULL AND released_sha IS NULL",
            (*result, *key),
        )
        require(n.rowcount == 1, "credit_race")
    else:
        require(rows == [result], "unknown_or_conflicting_credit")
    db.execute(
        "INSERT INTO release_watch(slot,project,task,source_pr,source_sha,release_pr,released_sha) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(slot) DO NOTHING",
        (SLOT, *args),
    )
    watched = db.execute(
        "SELECT project,task,source_pr,source_sha,release_pr,released_sha "
        "FROM release_watch WHERE slot=?",
        (SLOT,),
    ).fetchall()
    require(watched == [args], "watch_conflict")


def installed(
    db: sqlite3.Connection, verified_deployed_sha: str | None, permit: Permit
) -> bool:
    """Exact, separately attested deployment only. This does not run probes."""
    if (
        not verified_deployed_sha
        or permit.pin.scope != SITE
        or permit.pin.anchors != SIM_REFERENCE
    ):
        return False
    try:
        observation = db.execute(
            "SELECT deployed_sha FROM deployment WHERE site=? AND project=?",
            ("SIM-A11", SITE),
        ).fetchall()
    except sqlite3.Error:
        return False
    if observation != [(verified_deployed_sha,)]:
        return False
    return db.execute(
        """SELECT 1 FROM release_watch w JOIN selection s
      USING(project,task,source_pr,source_sha,release_pr,released_sha)
      WHERE w.slot=? AND w.project=? AND w.task=3664 AND w.source_pr=1588
      AND w.released_sha=? AND w.source_sha=? AND w.release_pr=?""",
        (SLOT, SITE, verified_deployed_sha, permit.pin.anchors.gate, permit.pin.pr),
    ).fetchall() == [(1,)]
