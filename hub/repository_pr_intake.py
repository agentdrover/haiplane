"""Audit records for owner-confirmed external pull requests."""

from typing import Any

PENDING_REVIEW = "Внешний merge зарегистрирован. Ожидается штатное завершение по независимому вердикту."


async def registered(db: Any, task_id: int) -> Any:
    """The first external intake remains the delivery authority after a generation moves."""
    async with db.execute(
        "SELECT * FROM external_pr_intakes WHERE task_id=?",
        (task_id,),
    ) as cursor:
        return await cursor.fetchone()


async def insert(
    db: Any,
    task_id: int,
    generation: int,
    fingerprint: str,
    snapshot: str,
    principal_id: int,
) -> None:
    await db.execute(
        "INSERT INTO external_pr_intakes "
        "(task_id, generation, fingerprint, snapshot, confirmed_by) VALUES (?,?,?,?,?)",
        (task_id, generation, fingerprint, snapshot, principal_id),
    )
