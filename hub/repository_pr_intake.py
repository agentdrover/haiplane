"""Audit records for owner-confirmed external pull requests."""

from typing import Any

PENDING_REVIEW = "Внешний merge зарегистрирован. Ожидается штатное завершение по независимому вердикту."


async def current(db: Any, task_id: int) -> Any:
    async with db.execute(
        "SELECT i.* FROM external_pr_intakes i "
        "JOIN tasks t ON t.id=i.task_id AND t.submission_generation=i.generation "
        "WHERE i.task_id=?",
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
