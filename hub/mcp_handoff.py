"""The published write schema for the handoff tool."""

from typing import Annotated, Any

from pydantic import Field

HandoffInput = Annotated[
    dict[str, Any] | None,
    Field(
        description="Omit to read. Write goal, current_state, first_next_step and idempotency_key. Optional title, provenance, verified, risks, after_that."
    ),
]
