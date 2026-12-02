"""Execution reads exactly the context version pinned at acceptance, never a newer one."""

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from test_metric_analysis import actor, build_runtime, query
from test_stage11_task_submission import assembly, credentials
from test_stage12_business_context import confirmation, store
from test_stage12_frozen_task_context import submit_bound

from generaldataagent.api.app import create_app
from generaldataagent.contracts import TaskContextBinding
from generaldataagent.llm import Narrative
from generaldataagent.memory.business_context import (
    BusinessContext,
    BusinessContextEntry,
    canonical_hash,
)
from generaldataagent.orchestration.business_context import BusinessContextService
from generaldataagent.orchestration.metric_analysis import MetricAnalysisRuntime
from generaldataagent.orchestration.task_context_snapshot import (
    MAX_CONTEXT_CHARS,
    TaskContextSnapshot,
    load_task_context_snapshot,
)
from generaldataagent.security.dlp import DLPDeniedError


def allow():
    pass


def binding(version=1):
    return TaskContextBinding(context_version=version)


def snapshot(value=None, *, version=1):
    value = (value or confirmation().value).canonical()
    return TaskContextSnapshot(
        version=version,
        content_hash=canonical_hash(value.model_dump(mode="json")),
        value=value,
    )


def test_snapshot_reads_the_pinned_active_version_and_never_the_latest(tmp_path):
    memory = store(tmp_path)
    with pytest.raises(PermissionError, match="task_context_snapshot_unavailable"):
        load_task_context_snapshot(memory, actor(), binding(), allow)
    assert load_task_context_snapshot(memory, actor(), None, allow) is None
    first = memory.confirm(actor(), confirmation(), guard=allow)
    loaded = load_task_context_snapshot(memory, actor(), binding(), allow)
    assert loaded.version == 1
    assert loaded.content_hash == first.record.content_hash
    assert loaded.evidence()["value"]["entries"][0]["term"] == "GMV"

    memory.confirm(actor(), confirmation(1, entries=(("Net revenue", "不含税"),)), guard=allow)
    # The task still names v1; a newer active v2 must not be substituted.
    with pytest.raises(PermissionError, match="task_context_snapshot_unavailable"):
        load_task_context_snapshot(memory, actor(), binding(1), allow)
    assert load_task_context_snapshot(memory, actor(), binding(2), allow).version == 2


def test_revocation_expiry_and_guard_failure_fail_closed(tmp_path):
    now = [10_000]

    def clock():
        return datetime.fromtimestamp(now[0], UTC)

    memory = store(tmp_path, clock=clock)
    memory.confirm(actor(), confirmation(ttl=1), guard=allow)
    assert load_task_context_snapshot(memory, actor(), binding(), allow).version == 1
    memory.revoke(actor(), 1, guard=allow)
    with pytest.raises(PermissionError, match="task_context_snapshot_unavailable"):
        load_task_context_snapshot(memory, actor(), binding(), allow)

    expiring = store(tmp_path / "expiring", clock=clock)
    expiring.confirm(actor(), confirmation(ttl=1), guard=allow)
    now[0] += 2
    with pytest.raises(PermissionError, match="task_context_snapshot_unavailable"):
        load_task_context_snapshot(expiring, actor(), binding(), allow)

    fresh = store(tmp_path / "guarded")
    fresh.confirm(actor(), confirmation(), guard=allow)
    calls = []

    def guard():
        calls.append("guard")
        if len(calls) == 2:
            raise PermissionError("revoked_during_read")

    with pytest.raises(PermissionError, match="revoked_during_read"):
        load_task_context_snapshot(fresh, actor(), binding(), guard)
    assert calls == ["guard", "guard"]


def test_snapshot_is_canonical_hashed_bounded_and_dlp_scanned(tmp_path):
    unsorted = BusinessContext(
        entries=(
            BusinessContextEntry(term="Z", text="last"),
            BusinessContextEntry(term="A", text="first"),
        )
    )
    good = unsorted.canonical()
    with pytest.raises(ValueError, match="task_context_snapshot_not_canonical"):
        TaskContextSnapshot(
            version=1, content_hash=canonical_hash(good.model_dump(mode="json")), value=unsorted
        )
    with pytest.raises(ValueError, match="task_context_snapshot_hash_invalid"):
        TaskContextSnapshot(version=1, content_hash="sha256:" + "0" * 64, value=good)

    large = BusinessContext(
        entries=tuple(
            BusinessContextEntry(term=f"term-{index}", text="x" * 2_000) for index in range(7)
        )
    ).canonical()
    with pytest.raises(ValueError, match="task_context_snapshot_too_large"):
        TaskContextSnapshot(
            version=1,
            content_hash=canonical_hash(large.model_dump(mode="json")),
            value=large,
        )
    assert sum(len(entry.term) + len(entry.text) for entry in large.entries) > MAX_CONTEXT_CHARS

    memory = store(tmp_path)
    active = memory.confirm(actor(), confirmation(), guard=allow)
    evil = BusinessContext(
        entries=(BusinessContextEntry(term="contact", text="analyst@example.com"),)
    ).canonical()
    record = active.record.model_copy(
        update={
            "value": evil,
            "content_hash": canonical_hash(evil.model_dump(mode="json")),
        }
    )

    class FakeStore:
        def current(self, _actor):
            return active.model_copy(update={"record": record})

    with pytest.raises(DLPDeniedError, match="dlp_email"):
        load_task_context_snapshot(FakeStore(), actor(), binding(), allow)


class RecordingNarrator:
    def __init__(self, seen):
        self.seen = seen

    def generate(self, evidence):
        self.seen.append(evidence)
        return Narrative(
            summary=f"The query returned {evidence['row_count']} segments.",
            insights=("Web has more orders than store.",),
            limitations=("This is descriptive only.",),
            model="fake-model",
        )


def test_runtime_injects_context_only_into_the_narrative_prompt(tmp_path):
    runtime = build_runtime(tmp_path)
    seen = []
    runtime.narrator = RecordingNarrator(seen)
    plain = runtime.run(query(), actor(), thread_id="plain")
    assert "business_context" not in seen[-1]

    snapshot_value = snapshot()
    injected = runtime.run(query(), actor(), thread_id="injected", task_context=snapshot_value)
    assert seen[-1]["business_context"] == snapshot_value.evidence()
    assert injected["delivery_package"]["rows"] == plain["delivery_package"]["rows"]
    assert [
        (chart["chart_type"], chart["title"], chart["x_field"])
        for chart in injected["delivery_package"]["charts"]
    ] == [
        (chart["chart_type"], chart["title"], chart["x_field"])
        for chart in plain["delivery_package"]["charts"]
    ]
    assert injected["validation_result"]["status"] == plain["validation_result"]["status"]
    assert injected["validation_result"]["checks"] == plain["validation_result"]["checks"]

    events = [
        json.loads(line) for line in (tmp_path / "audit" / "events.jsonl").read_text().splitlines()
    ]
    injected_event = next(
        event for event in events if event["event_type"] == "analysis.context_injected"
    )
    assert injected_event["payload"] == {
        "context_version": 1,
        "content_hash": snapshot_value.content_hash,
        "entry_count": 1,
    }
    assert "GMV" not in json.dumps(injected_event)


def test_runtime_dlp_scans_model_prose_and_direct_context(tmp_path):
    runtime = build_runtime(tmp_path)

    class LeakingNarrator:
        def generate(self, _evidence):
            return Narrative(summary="Contact analyst@example.com", model="fake-model")

    runtime.narrator = LeakingNarrator()
    with pytest.raises(DLPDeniedError, match="dlp_email"):
        runtime.run(query(), actor(), thread_id="leak")

    evil = BusinessContext(
        entries=(BusinessContextEntry(term="contact", text="analyst@example.com"),)
    ).canonical()
    runtime.narrator = RecordingNarrator([])
    with pytest.raises(DLPDeniedError, match="dlp_email"):
        runtime.run(
            query(),
            actor(),
            thread_id="direct",
            task_context=TaskContextSnapshot(
                version=1,
                content_hash=canonical_hash(evil.model_dump(mode="json")),
                value=evil,
            ),
        )


def test_worker_loads_context_at_execution_time_not_acceptance(tmp_path):
    original = build_runtime(tmp_path)
    seen = []

    class RecordingRuntime(MetricAnalysisRuntime):
        def __init__(self, **kwargs):
            super().__init__(narrator=RecordingNarrator(seen), **kwargs)

    with assembly(tmp_path, original, runtime_type=RecordingRuntime) as (service, _):
        context = BusinessContextService(tasks=service, store=store(tmp_path))
        client = TestClient(
            create_app(
                session_broker=service.broker,
                task_events=service.events,
                metric_tasks=service,
                business_context=context,
            )
        )
        token, headers = credentials(service.broker)
        assert context.confirm(actor(), token, confirmation()).version == 1
        submitted = submit_bound(client, headers)
        assert submitted.status_code == 202
        assert seen == []
        completed = service.run_once()
        assert completed.status == "completed"
        assert seen[0]["business_context"]["version"] == 1
        assert seen[0]["business_context"]["value"]["entries"][0]["term"] == "GMV"
        assert b"GMV" not in (tmp_path / "jobs.db").read_bytes()
        assert b"GMV" not in (tmp_path / "checkpoint.db").read_bytes()


@pytest.mark.parametrize("change", ["revoke", "replace"])
def test_changed_context_between_acceptance_and_worker_refuses_execution(tmp_path, change):
    original = build_runtime(tmp_path)
    seen = []

    class RecordingRuntime(MetricAnalysisRuntime):
        def __init__(self, **kwargs):
            super().__init__(narrator=RecordingNarrator(seen), **kwargs)

    with assembly(tmp_path, original, runtime_type=RecordingRuntime) as (service, _):
        context = BusinessContextService(tasks=service, store=store(tmp_path))
        client = TestClient(
            create_app(
                session_broker=service.broker,
                task_events=service.events,
                metric_tasks=service,
                business_context=context,
            )
        )
        token, headers = credentials(service.broker)
        assert context.confirm(actor(), token, confirmation()).version == 1
        assert submit_bound(client, headers).status_code == 202
        if change == "revoke":
            context.revoke(actor(), token, 1)
        else:
            context.confirm(actor(), token, confirmation(1, entries=(("Net revenue", "不含税"),)))
        completed = service.run_once()
        assert completed.status == "interrupted"
        assert completed.failure_code == "authorization_unavailable"
        assert seen == []
