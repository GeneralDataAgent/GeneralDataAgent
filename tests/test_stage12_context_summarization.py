"""Larger background is summarized through the same metered, DLP-checked model routes."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from test_metric_analysis import actor, build_runtime, query

from generaldataagent.business.governance import Capability, CapabilityRegistry
from generaldataagent.business.optimization import (
    GovernedModelExecutor,
    ModelRoute,
    ProviderResult,
    ScopedResponseCache,
)
from generaldataagent.llm.cc_switch import Narrative
from generaldataagent.llm.routed import NarrationSettings, RoutedNarrator
from generaldataagent.llm.summarization import (
    INLINE_CONTEXT_CHARS,
    RoutedSummarizer,
    SummarySettings,
)
from generaldataagent.memory.business_context import (
    BusinessContext,
    BusinessContextEntry,
    canonical_hash,
)
from generaldataagent.orchestration.metric_analysis import MetricAnalysisRuntime
from generaldataagent.orchestration.task_context_snapshot import TaskContextSnapshot
from generaldataagent.policy.budgets import TaskBudgetLedger
from generaldataagent.security.dlp import DLPDeniedError

HASH = "sha256:" + "b" * 64
SUMMARY_TEXT = "GMV means gross merchandise value."


def snapshot(entries=None, *, version=1):
    value = BusinessContext(
        entries=entries or (BusinessContextEntry(term="GMV", text="gross merchandise value"),)
    ).canonical()
    return TaskContextSnapshot(
        version=version,
        content_hash=canonical_hash(value.model_dump(mode="json")),
        value=value,
    )


def large_snapshot():
    entries = tuple(
        BusinessContextEntry(
            term=f"term-{index}",
            text="scope " + " ".join(f"line-{index}-{chunk};" for chunk in range(120)),
        )
        for index in range(4)
    )
    return snapshot(entries)


def admit(registry, name):
    identity = actor()
    spec = Capability(
        name=name,
        version="v1",
        kind="model",
        content_hash=HASH,
        owner="operator",
        tenant_id=identity.tenant_id,
        project_id=identity.project_id,
        data_domains=identity.data_domains,
        regression_evidence_hash=HASH,
        security_evidence_hash=HASH,
        rollback_version="disabled",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    registry.propose(spec)
    for reviewer, discipline in (("q", "quality"), ("s", "security")):
        registry.review(spec.name, spec.version, reviewer_id=reviewer, discipline=discipline)
    registry.activate(spec.name, spec.version)


def routed_runtime(tmp_path, *, summary_text=SUMMARY_TEXT, settings=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = build_runtime(tmp_path)
    identity = actor()
    registry = CapabilityRegistry(tmp_path / "admissions", clock=lambda: datetime.now(UTC))
    admit(registry, "narrator")
    admit(registry, "summarizer")
    budgets = TaskBudgetLedger(tmp_path / "budget")
    seen = {"narrative": [], "summary": []}

    async def narrative_provider(request):
        evidence = json.loads(request.prompt)
        seen["narrative"].append(evidence)
        return ProviderResult(
            text=Narrative(summary=f"Returned {evidence['row_count']} segments.").model_dump_json(),
            input_tokens=10,
            output_tokens=5,
        )

    async def summary_provider(request):
        seen["summary"].append(request.prompt)
        return ProviderResult(text=summary_text, input_tokens=10, output_tokens=5)

    routes = (
        ModelRoute(
            "narrator",
            "v1",
            HASH,
            frozenset({"narrative"}),
            frozenset({"internal"}),
            1,
            1,
            10,
            enabled=True,
        ),
        ModelRoute(
            "summarizer",
            "v1",
            HASH,
            frozenset({"summary"}),
            frozenset({"internal"}),
            1,
            1,
            10,
            enabled=True,
        ),
    )
    executor = GovernedModelExecutor(
        routes=routes,
        registry=registry,
        budgets=budgets,
        providers={
            ("narrator", "v1"): narrative_provider,
            ("summarizer", "v1"): summary_provider,
        },
        authorized=lambda a, r: a == identity,
        cache=ScopedResponseCache(
            tmp_path / "cache", key=Fernet.generate_key(), clock=lambda: datetime.now(UTC)
        ),
    )
    narrator = RoutedNarrator(
        executor=executor,
        settings=NarrationSettings(prompt_version="v1", policy_version="v1"),
        authorization_version=lambda a: "acl-v1",
    )
    summarizer = RoutedSummarizer(
        executor=executor,
        settings=settings or SummarySettings(prompt_version="v1", policy_version="v1"),
        authorization_version=lambda a: "acl-v1",
    )
    runtime = MetricAnalysisRuntime(
        catalog=base.catalog,
        executor=base.executor,
        artifacts=base.artifacts,
        audit=base.audit,
        budgets=budgets,
        routed_narrator=narrator,
        context_summarizer=summarizer,
    )
    return runtime, seen, registry, budgets


def events(runtime):
    return [json.loads(line) for line in runtime.audit.path.read_text().splitlines()]


def source_of(pinned):
    return "\n".join(
        f"{entry.kind} | {entry.term} | {entry.text}" for entry in pinned.value.entries
    )


def test_small_context_is_injected_verbatim_without_a_summary_call(tmp_path):
    runtime, seen, _, _ = routed_runtime(tmp_path)
    pinned = snapshot()
    runtime.run(query(), actor(), task_context=pinned)

    assert seen["summary"] == []
    assert seen["narrative"][-1]["business_context"] == pinned.evidence()
    assert "analysis.context_summarized" not in {event["event_type"] for event in events(runtime)}


def test_large_context_is_summarized_and_only_version_hash_and_summary_are_injected(tmp_path):
    runtime, seen, _, _ = routed_runtime(tmp_path)
    pinned = large_snapshot()
    serialized = json.dumps(pinned.evidence(), ensure_ascii=False, sort_keys=True)
    assert len(serialized) > INLINE_CONTEXT_CHARS

    result = runtime.run(query(), actor(), task_context=pinned)
    assert result["status"] == "completed"
    assert len(seen["summary"]) == 1
    # The model now sees the canonical serialized evidence (JSON), not the
    # pipe-joined prose rebuild, so the pipe-joined form must not appear.
    assert serialized in seen["summary"][0]
    assert source_of(pinned) not in seen["summary"][0]

    injected = seen["narrative"][-1]["business_context"]
    assert injected == {
        "schema_version": "1.0",
        "version": 1,
        "content_hash": pinned.content_hash,
        "summarized": True,
        "summary": SUMMARY_TEXT,
    }
    assert "entries" not in injected
    assert source_of(pinned) not in json.dumps(seen["narrative"][-1])

    summarized = next(
        event for event in events(runtime) if event["event_type"] == "analysis.context_summarized"
    )
    assert summarized["payload"] == {
        "context_version": 1,
        "content_hash": pinned.content_hash,
        "entry_count": 4,
        "summary_chars": len(SUMMARY_TEXT),
        "model": "summarizer",
        "model_version": "v1",
        "cached": False,
    }
    assert "line-0" not in json.dumps(summarized)

    with sqlite3.connect(runtime.budgets.path) as db:
        calls, cost = db.execute(
            "SELECT calls, cost FROM task_budgets WHERE task_id=?",
            (result["validation_result"]["task_id"],),
        ).fetchone()
    assert calls >= 2 and cost > 0


def test_summary_source_hash_binds_pinned_snapshot(tmp_path):
    """Issue #129, Option A: the summary hash is the pinned snapshot hash.

    Entries containing "|" and newlines are exactly the case the old
    pipe-joined rebuild could not distinguish; canonical JSON can.
    """
    runtime, seen, _, _ = routed_runtime(tmp_path)
    entries = tuple(
        BusinessContextEntry(
            term=f"term-{index}",
            text="scope " + " ".join(f"line-{index}-{chunk};" for chunk in range(120)),
        )
        for index in range(4)
    )
    entries = (
        entries[0].model_copy(update={"text": "a | b\nc | d\n" + entries[0].text}),
    ) + entries[1:]
    pinned = snapshot(entries)
    serialized = json.dumps(pinned.evidence(), ensure_ascii=False, sort_keys=True)
    assert len(serialized) > INLINE_CONTEXT_CHARS

    captured = {}
    original = runtime.context_summarizer.summarize

    def spy(source, *, task_id, actor, source_hash=None):
        captured["source"] = source
        captured["source_hash"] = source_hash
        return original(source, task_id=task_id, actor=actor, source_hash=source_hash)

    runtime.context_summarizer.summarize = spy
    result = runtime.run(query(), actor(), task_context=pinned)
    assert result["status"] == "completed"
    assert captured["source"] == serialized
    assert captured["source_hash"] == pinned.content_hash
    assert serialized in seen["summary"][0]
    assert source_of(pinned) not in captured["source"]
    assert source_of(pinned) not in seen["summary"][0]


def test_summarizer_source_hash_defaults_to_hash_of_source(tmp_path):
    from generaldataagent.business.actions import content_hash

    runtime, _, _, _ = routed_runtime(tmp_path)
    summarizer = runtime.context_summarizer
    task_id = runtime.run(query(), actor(), task_context=snapshot())["validation_result"]["task_id"]

    pinned = large_snapshot()
    serialized = json.dumps(pinned.evidence(), ensure_ascii=False, sort_keys=True)
    summary, _ = summarizer.summarize(
        serialized, task_id=task_id, actor=actor(), source_hash=pinned.content_hash
    )
    assert summary.source_hash == pinned.content_hash

    default_summary, _ = summarizer.summarize("plain source", task_id=task_id, actor=actor())
    assert default_summary.source_hash == content_hash("plain source")


def test_max_size_snapshot_serializes_within_summary_bounds(tmp_path):
    """Pin the size-budget chain: 12,000-char snapshot < 14,000 source bound < 16,000 prompt."""
    from generaldataagent.business.optimization import RoutingRequest
    from generaldataagent.llm.summarization import SUMMARY_INSTRUCTION, SummarySettings

    entries = tuple(
        BusinessContextEntry(term=chr(ord("a") + index), text="a" * 1999) for index in range(6)
    )
    pinned = snapshot(entries)
    assert sum(len(entry.term) + len(entry.text) for entry in pinned.value.entries) == 12_000
    serialized = json.dumps(pinned.evidence(), ensure_ascii=False, sort_keys=True)
    max_source = SummarySettings(prompt_version="v1", policy_version="v1").max_source_chars
    assert len(serialized) < max_source
    prompt = f"{SUMMARY_INSTRUCTION}\n\n{serialized}"
    prompt_max = next(
        item.max_length
        for item in RoutingRequest.model_fields["prompt"].metadata
        if hasattr(item, "max_length")
    )
    assert len(prompt) < prompt_max

    runtime, seen, _, _ = routed_runtime(tmp_path)
    result = runtime.run(query(), actor(), task_context=pinned)
    assert result["status"] == "completed"
    assert len(seen["summary"]) == 1
    assert seen["narrative"][-1]["business_context"]["summarized"] is True


def test_summary_cannot_bypass_budget_admission_or_dlp(tmp_path):
    budgeted = SummarySettings(prompt_version="v1", policy_version="v1", max_cost_microunits=0)
    runtime, seen, _, _ = routed_runtime(tmp_path / "budget", settings=budgeted)
    with pytest.raises(PermissionError):
        runtime.run(query(), actor(), task_context=large_snapshot())
    assert seen["summary"] == [] and seen["narrative"] == []

    runtime, seen, registry, _ = routed_runtime(tmp_path / "revoked")
    registry.revoke("summarizer", "v1")
    with pytest.raises(PermissionError):
        runtime.run(query(), actor(), task_context=large_snapshot())
    assert seen["summary"] == [] and seen["narrative"] == []

    runtime, seen, _, _ = routed_runtime(
        tmp_path / "leak", summary_text="Contact analyst@example.com"
    )
    with pytest.raises(DLPDeniedError, match="dlp_email"):
        runtime.run(query(), actor(), task_context=large_snapshot())
    assert seen["narrative"] == []


def test_summarizer_enforces_bounds_and_dlp_directly(tmp_path):
    runtime, _, _, _ = routed_runtime(tmp_path)
    summarizer = runtime.context_summarizer
    task_id = runtime.run(query(), actor(), task_context=snapshot())["validation_result"]["task_id"]

    with pytest.raises(ValueError, match="summary_source_empty"):
        summarizer.summarize("", task_id=task_id, actor=actor())
    with pytest.raises(ValueError, match="summary_source_too_large"):
        summarizer.summarize("x" * 20_000, task_id=task_id, actor=actor())
    with pytest.raises(DLPDeniedError, match="dlp_email"):
        summarizer.summarize("contact analyst@example.com", task_id=task_id, actor=actor())


def test_summarizer_must_share_the_budget_ledger_and_require_narration(tmp_path):
    runtime, _, _, budgets = routed_runtime(tmp_path)
    other = TaskBudgetLedger(tmp_path / "other")
    other_executor = GovernedModelExecutor(
        routes=runtime.context_summarizer.executor.routes,
        registry=runtime.context_summarizer.executor.registry,
        budgets=other,
        providers=runtime.context_summarizer.executor.providers,
        authorized=lambda a, r: True,
    )
    other_summarizer = RoutedSummarizer(
        executor=other_executor,
        settings=SummarySettings(prompt_version="v1", policy_version="v1"),
        authorization_version=lambda a: "acl-v1",
    )
    with pytest.raises(ValueError, match="share"):
        MetricAnalysisRuntime(
            catalog=runtime.catalog,
            executor=runtime.executor,
            artifacts=runtime.artifacts,
            budgets=budgets,
            routed_narrator=runtime.routed_narrator,
            context_summarizer=other_summarizer,
        )
    with pytest.raises(ValueError, match="requires_narration"):
        MetricAnalysisRuntime(
            catalog=runtime.catalog,
            executor=runtime.executor,
            artifacts=runtime.artifacts,
            budgets=budgets,
            context_summarizer=runtime.context_summarizer,
        )
