"""Retain the signed account terms and final provider evidence for zero-cap work."""

MIGRATIONS = [
    (
        "epic_subscription_account_2462",
        "ALTER TABLE epic_plan_work ADD COLUMN subscription_account_fingerprint TEXT",
    ),
    (
        "epic_subscription_terms_2462",
        "ALTER TABLE epic_plan_work ADD COLUMN subscription_terms_fingerprint TEXT",
    ),
    (
        "epic_subscription_receipt_2462",
        "ALTER TABLE epic_plan_work ADD COLUMN subscription_receipt TEXT",
    ),
]
