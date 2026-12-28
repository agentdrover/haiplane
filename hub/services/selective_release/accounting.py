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
    key = (SITE, 3664, 1588, permit.pin.anchors.gate)
    result = (permit.pin.pr, verified_deployed_sha)
    try:
        if db.execute("SELECT 1 FROM suspension").fetchone():
            return False
        current = db.execute("SELECT attested FROM authority").fetchall()
        proof = db.execute("SELECT verified_sha FROM observation").fetchall()
        deployment = db.execute(
            "SELECT deployed_sha FROM deployment WHERE site=? AND project=?",
            ("SIM-A11", SITE),
        ).fetchall()
        credit = db.execute(
            "SELECT release_pr,released_sha FROM selection WHERE "
            "project=? AND task=? AND source_pr=? AND source_sha=?",
            key,
        ).fetchall()
        watched = db.execute(
            "SELECT project,task,source_pr,source_sha,release_pr,released_sha "
            "FROM release_watch WHERE slot=?",
            (SLOT,),
        ).fetchall()
    except sqlite3.Error:
        return False
    return (
        current == [(1,)]
        and proof == deployment == [(verified_deployed_sha,)]
        and credit == [result]
        and watched == [(*key, *result)]
    )
