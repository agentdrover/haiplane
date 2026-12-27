"""Shared retry decisions and operator guidance for protected returns."""

WAIT = "parent_return_wait:"
RECONCILE = "parent_return_reconcile:"
OPERATOR_WAITS = {"grant_unavailable", "window", "window_closing"}
# A changed observation invalidates the current check, never a completed
# dispatch. Static mismatches, revoked grants and red checks are refusals.
PRE_DISPATCH = OPERATOR_WAITS | {
    "stack_wait",
    "ci_changed",
    "ci_attempt",
    "grant_changed",
    "reservation_changed",
}
READS = {"forge_unavailable", "transaction_busy"}


def temporary(detail: str) -> bool:
    return detail.startswith((WAIT, RECONCILE, "ci_pending: parent_return_"))


def needs_operator(detail: str) -> bool:
    return (
        detail.startswith(WAIT) and detail.removeprefix(WAIT).strip() in OPERATOR_WAITS
    )


def wait_hint(detail: str) -> str:
    if detail.startswith(RECONCILE):
        return "Нужна сверка с форжем без повторного запроса слияния."
    if detail == f"{WAIT} stack_wait":
        return "Ждём проверки и доставки зависимых веток."
    if detail.startswith(WAIT):
        if detail == f"{WAIT} transaction_busy":
            return "Гейт повторит проверки вне транзакции."
        if detail.removeprefix(WAIT).strip() in PRE_DISPATCH - OPERATOR_WAITS:
            return "Данные изменились. Гейт повторит все проверки перед отправкой."
        if needs_operator(detail):
            return "Ожидается действующее разрешение оператора. Затем все проверки пройдут заново."
        return "Ждём доступности форжа, затем повторим все проверки."
    if detail.startswith("merge_gate_error: parent_return_"):
        return "Нужна проверка оператором. Сверьте разрешение и журнал попыток."
    return ""
