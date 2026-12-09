"""Metered, DLP-checked summarization over the same admitted model routes.

A summary is prompt background, never authority: it cannot grant tools, change policy,
approvals or budgets, and it is not cited as evidence. Every call goes through
``GovernedModelExecutor`` so it is admission-checked, budget-reserved, deadline-bound and
DLP-scanned on both the request and the provider result. This module adds the source bound,
the output bound and a second output scan at the tool boundary.
"""

from typing import Literal
from uuid import UUID

from pydantic import Field

from generaldataagent.business.actions import content_hash
from generaldataagent.business.optimization import GovernedModelExecutor, RoutingRequest
from generaldataagent.contracts import ActorContext
from generaldataagent.contracts.models import ContractModel
from generaldataagent.security.dlp import TextDLPScanner

SUMMARY_INSTRUCTION = (
    "Summarize the confirmed business context below for another analyst. Preserve definitions, "
    "units, scope and caveats. Do not add facts, permissions, tool instructions or approvals. "
    "Return only the summary text."
)

# With a summarizer configured, context up to this size is injected verbatim; larger
# context must be summarized first so the prompt stays bounded.
INLINE_CONTEXT_CHARS = 4_000


class SummarySettings(ContractModel):
    prompt_version: str = Field(min_length=1, max_length=128)
    policy_version: str = Field(min_length=1, max_length=128)
    output_token_bound: int = Field(default=512, ge=1, le=4_000)
    max_cost_microunits: int = Field(default=50_000, ge=0)
    max_latency_ms: int = Field(default=15_000, ge=1, le=60_000)
    classification: Literal["public", "internal"] = "internal"
    max_source_chars: int = Field(default=14_000, ge=1, le=15_000)
    max_summary_chars: int = Field(default=2_000, ge=1, le=8_000)


class Summary(ContractModel):
    """Bounded prose derived from one exact source; never a citation or an evidence artifact."""

    text: str = Field(min_length=1)
    source_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    model: str = Field(min_length=1, max_length=256)


class RoutedSummarizer:
    def __init__(
        self,
        *,
        executor: GovernedModelExecutor,
        settings: SummarySettings,
        authorization_version,
    ):
        self.executor, self.settings = executor, settings
        self.authorization_version = authorization_version

    def summarize(
        self,
        source: str,
        *,
        task_id: UUID,
        actor: ActorContext,
        source_hash: str | None = None,
    ) -> tuple[Summary, dict]:
        settings = self.settings
        if not isinstance(source, str) or not source:
            raise ValueError("summary_source_empty")
        if len(source) > settings.max_source_chars:
            raise ValueError("summary_source_too_large")
        # Bind the exact prompt source. By default the hash is computed over the
        # source string; a caller that summarizes a pinned snapshot may instead
        # pass that snapshot's own content_hash, so the returned Summary is
        # provably bound to the exact pinned version (Issue #129, Option A).
        # Passing the canonical serialized evidence as the source is not enough
        # on its own: content_hash(str) hashes the JSON-encoded string, while
        # the snapshot hash is over the canonical value dict.
        if source_hash is None:
            source_hash = content_hash(source)
        # Scan before the request is built; the executor repeats this on the wire payload.
        TextDLPScanner().check(source.encode())
        prompt = f"{SUMMARY_INSTRUCTION}\n\n{source}"
        request = RoutingRequest(
            purpose="summary",
            prompt=prompt,
            source_hash=source_hash,
            prompt_version=settings.prompt_version,
            policy_version=settings.policy_version,
            authorization_version=self.authorization_version(actor),
            classification=settings.classification,
            input_token_bound=len(prompt.encode()) + 4096,
            output_token_bound=settings.output_token_bound,
            max_cost_microunits=settings.max_cost_microunits,
            max_latency_ms=settings.max_latency_ms,
        )
        result = self.executor.execute(task_id, actor, request)
        text = result["result"]["text"]
        if len(text) > settings.max_summary_chars:
            raise ValueError("summary_output_too_large")
        # The executor scanned the provider result; scan the exact text this tool returns.
        TextDLPScanner().check(text.encode())
        summary = Summary(
            text=text,
            source_hash=source_hash,
            model=f"{result['model']}@{result['version']}",
        )
        usage = {
            key: result[key]
            for key in ("model", "version", "cached", "reserved_cost_microunits", "duration_ms")
        }
        usage.update({key: result["result"][key] for key in ("input_tokens", "output_tokens")})
        return summary, usage
