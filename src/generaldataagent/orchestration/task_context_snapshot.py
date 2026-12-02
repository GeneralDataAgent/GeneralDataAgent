"""Exact, bounded, DL-P-checked snapshot of one task's frozen business context."""

import json
from collections.abc import Callable
from typing import Literal

from pydantic import Field, model_validator

from generaldataagent.contracts import ActorContext, TaskContextBinding
from generaldataagent.contracts.models import ContractModel
from generaldataagent.memory.business_context import (
    BusinessContext,
    ConfirmedBusinessContextStore,
    canonical_hash,
)
from generaldataagent.security.dlp import TextDLPScanner

MAX_CONTEXT_CHARS = 12_000


class TaskContextSnapshot(ContractModel):
    """The active context version a task pinned at acceptance, ready for injection.

    The snapshot carries no authority: it cannot grant tools, change policy, approvals, budgets
    or the certified metric calculation. It is a citation-bearing background for the metered
    narrative step only, and its hash lets a later reader prove which version was used.
    """

    schema_version: Literal["1.0"] = "1.0"
    version: int = Field(ge=1, le=2**31 - 1, strict=True)
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    value: BusinessContext

    @model_validator(mode="after")
    def bind_content(self) -> "TaskContextSnapshot":
        canonical = self.value.canonical()
        if self.value != canonical:
            raise ValueError("task_context_snapshot_not_canonical")
        if self.content_hash != canonical_hash(canonical.model_dump(mode="json")):
            raise ValueError("task_context_snapshot_hash_invalid")
        if (
            sum(len(entry.term) + len(entry.text) for entry in self.value.entries)
            > MAX_CONTEXT_CHARS
        ):
            raise ValueError("task_context_snapshot_too_large")
        return self

    def evidence(self) -> dict:
        """Return the exact prompt payload; the caller still owns the model budget."""
        return {
            "schema_version": "1.0",
            "version": self.version,
            "content_hash": self.content_hash,
            "value": self.value.model_dump(mode="json"),
        }


def load_task_context_snapshot(
    store: ConfirmedBusinessContextStore,
    actor: ActorContext,
    binding: TaskContextBinding | None,
    guard: Callable[[], None],
) -> TaskContextSnapshot | None:
    """Load only the active version the task pinned; never fall back to a newer version."""
    if binding is None:
        return None
    state = store.current(actor)
    guard()
    if (
        state.status != "active"
        or state.record is None
        or state.record.version != binding.context_version
        or state.record.value is None
    ):
        raise PermissionError("task_context_snapshot_unavailable")
    snapshot = TaskContextSnapshot(
        version=state.record.version,
        content_hash=state.record.content_hash,
        value=state.record.value,
    )
    payload = json.dumps(snapshot.evidence(), ensure_ascii=False, sort_keys=True).encode()
    TextDLPScanner().check(payload)
    guard()  # Revocation during the read must not release a snapshot.
    return snapshot
