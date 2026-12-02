"""Authenticated local task acceptance and one-task-at-a-time durable worker port."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from generaldataagent.catalog import InMemoryMetricCatalog
from generaldataagent.contracts import (
    ActorContext,
    ArtifactRef,
    AuditEvent,
    Budget,
    MetricQuery,
    NaturalLanguageMetricQuery,
    TaskContextBinding,
)
from generaldataagent.orchestration.checkpoints import ProtectedSqliteSaver
from generaldataagent.orchestration.metric_analysis import MetricAnalysisRuntime
from generaldataagent.orchestration.questions import certified_query, resolve_question
from generaldataagent.orchestration.task_context_snapshot import load_task_context_snapshot
from generaldataagent.orchestration.task_events import TaskEventJournal
from generaldataagent.orchestration.task_questions import (
    MetricQuestionTask,
    QuestionAcceptanceUnavailable,
    QuestionNotResolved,
)
from generaldataagent.orchestration.task_queue import (
    MetricTaskContext,
    MetricTaskPage,
    MetricTaskQueue,
    MetricTaskRecord,
    TaskCancellationRequested,
    TaskLeaseLost,
    TaskQueueConflict,
    canonical_actor,
)
from generaldataagent.orchestration.task_results import (
    MetricTaskResult,
    read_metric_artifact,
    read_metric_result,
)
from generaldataagent.policy.budgets import BudgetExceededError, TaskBudgetLedger
from generaldataagent.security.identity import SessionBroker


@dataclass(frozen=True)
class MetricTaskExecution:
    claim: MetricTaskContext
    guard: Callable[[], None]


class MetricTaskService:
    """Local opt-in service. No web request starts a background thread for analysis.

    Operators explicitly call run_once from a supervised worker. Reopening the queue,
    session broker, budgets and checkpointer recovers accepted work after process restart.
    """

    def __init__(
        self,
        *,
        queue: MetricTaskQueue,
        broker: SessionBroker,
        events: TaskEventJournal,
        budgets: TaskBudgetLedger,
        runtime_factory: Callable[[MetricTaskExecution], MetricAnalysisRuntime],
        feedback=None,
        question_catalog: InMemoryMetricCatalog | None = None,
        business_context=None,
    ):
        if feedback is not None:
            from generaldataagent.business.governance import FeedbackRegistry

            if not isinstance(feedback, FeedbackRegistry):
                raise ValueError("task_feedback_registry_required")
        if question_catalog is not None and not isinstance(question_catalog, InMemoryMetricCatalog):
            raise ValueError("task_question_catalog_required")
        self.queue, self.broker, self.events = queue, broker, events
        self.budgets, self.runtime_factory, self.feedback = budgets, runtime_factory, feedback
        self.question_catalog = question_catalog
        self.business_context = business_context

    def _verify_binding(self, actor: ActorContext, binding: TaskContextBinding, guard) -> None:
        if self.business_context is None:
            raise PermissionError("task_context_binding_unavailable")
        actor = canonical_actor(actor)
        state = self.business_context.store.current(actor)
        guard()
        if (
            state.status != "active"
            or state.version != binding.context_version
            or state.record is None
            or state.record.version != binding.context_version
            or state.record.actor != actor
        ):
            raise PermissionError("task_context_binding_invalid")

    def _authorize_reference(self, reference: str, actor: ActorContext) -> None:
        identity = self.broker.authenticate_reference(reference)
        if (
            identity.business_constraint is not None
            or "analysis:run" not in identity.permissions
            or (identity.user_id, identity.tenant_id, identity.project_id)
            != (actor.user_id, actor.tenant_id, actor.project_id)
            or not set(actor.data_domains) <= identity.data_domains
        ):
            raise PermissionError("task_authorization_unavailable")

    def _reference(self, token: str, actor: ActorContext) -> str:
        reference = self.broker.session_reference(token)
        self._authorize_reference(reference, actor)
        return reference

    def submit(
        self,
        query: MetricQuery,
        actor: ActorContext,
        token: str,
        idempotency_key: str,
        context_binding: TaskContextBinding | None = None,
    ) -> MetricTaskRecord:
        actor = canonical_actor(actor)
        reference = self._reference(token, actor)
        if context_binding is not None:
            self._verify_binding(
                actor, context_binding, lambda: self._authorize_reference(reference, actor)
            )
        record = self.queue.submit(query, actor, reference, idempotency_key, context_binding)
        # Two durable databases are intentionally not advertised as one transaction.
        # A retry or the worker repairs a missing event registration after acceptance.
        self.events.ensure_started(record.task_id, actor)
        return record

    def submit_question(
        self,
        request: NaturalLanguageMetricQuery,
        actor: ActorContext,
        token: str,
        idempotency_key: str,
        context_binding: TaskContextBinding | None = None,
    ) -> MetricQuestionTask:
        """Accept only an unambiguous, authorized certified query derived from the question.
        Authorization is checked before resolution so an unauthenticated caller learns nothing
        about the catalog. The question itself is never persisted: the durable payload is the
        resolved MetricQuery, and the idempotency request hash covers that query.

        """
        if self.question_catalog is None:
            raise QuestionAcceptanceUnavailable("question_acceptance_not_configured")
        actor = canonical_actor(actor)
        reference = self._reference(token, actor)
        if context_binding is not None:
            self._verify_binding(
                actor, context_binding, lambda: self._authorize_reference(reference, actor)
            )
        resolution = resolve_question(self.question_catalog, request, actor)
        if resolution.status != "resolved":
            raise QuestionNotResolved(resolution.status, resolution.candidates)
        query, metric = certified_query(self.question_catalog, resolution, request)
        record = self.queue.submit(query, actor, reference, idempotency_key, context_binding)
        self.events.ensure_started(record.task_id, actor)
        return MetricQuestionTask(task=record, metric=metric)

    def read(self, task_id: UUID, actor: ActorContext, token: str) -> MetricTaskRecord:
        self._reference(token, actor)
        return self.queue.read(task_id, actor)

    def cancel(self, task_id: UUID, actor: ActorContext, token: str) -> MetricTaskRecord:
        self._reference(token, actor)
        return self.queue.cancel(task_id, actor)

    def retry(self, task_id: UUID, actor: ActorContext, token: str) -> MetricTaskRecord:
        reference = self._reference(token, actor)
        return self.queue.retry(task_id, actor, reference)

    def list_tasks(
        self, actor: ActorContext, token: str, *, limit: int = 50, cursor: str | None = None
    ) -> MetricTaskPage:
        reference = self._reference(token, actor)
        page = self.queue.list_tasks(actor, limit=limit, cursor=cursor)
        self._authorize_reference(reference, actor)
        return page

    def result(self, task_id: UUID, actor: ActorContext, token: str) -> MetricTaskResult:
        reference = self._reference(token, actor)
        context = self.queue.result_context(task_id, actor)

        def guard():
            self._authorize_reference(reference, actor)
            if context.context_binding is not None:
                self._verify_binding(
                    actor,
                    context.context_binding,
                    lambda: self._authorize_reference(reference, actor),
                )
            if self.queue.result_context(task_id, actor) != context:
                raise PermissionError("task_result_context_changed")

        try:
            runtime = self._runtime(MetricTaskExecution(context, guard))
            result = read_metric_result(runtime, context, guard)
        except PermissionError:
            raise
        except Exception as exc:
            raise TaskQueueConflict("task_result_unavailable") from exc
        guard()
        if self.feedback is not None:
            from generaldataagent.business.actions import content_hash

            self.feedback.register_task(
                task_id, actor, content_hash(result.delivery.model_dump(mode="json"))
            )
        return result

    def artifact(
        self, task_id: UUID, artifact_id: UUID, actor: ActorContext, token: str
    ) -> tuple[ArtifactRef, bytes]:
        """Read one same-task evidence artifact; never an arbitrary stored object.

        The full result check runs first, so an incomplete, tampered or revoked task
        cannot expose bytes. Downloads require a working audit sink and record a
        bounded event after the content check but before the response is returned.
        """
        reference = self._reference(token, actor)
        context = self.queue.result_context(task_id, actor)

        def guard():
            self._authorize_reference(reference, actor)
            if context.context_binding is not None:
                self._verify_binding(
                    actor,
                    context.context_binding,
                    lambda: self._authorize_reference(reference, actor),
                )
            if self.queue.result_context(task_id, actor) != context:
                raise PermissionError("task_artifact_context_changed")

        try:
            runtime = self._runtime(MetricTaskExecution(context, guard))
            ref, content = read_metric_artifact(runtime, context, guard, artifact_id)
            if runtime.audit is None:
                raise ValueError("task_artifact_audit_unavailable")
            runtime.audit.emit(
                AuditEvent(
                    event_type="artifact.downloaded",
                    task_id=task_id,
                    actor_id=actor.user_id,
                    tenant_id=actor.tenant_id,
                    trace_id=str(task_id),
                    payload={
                        "artifact_type": ref.artifact_type,
                        "size_bytes": len(content),
                    },
                )
            )
        except PermissionError:
            raise
        except Exception as exc:
            raise TaskQueueConflict("task_artifact_unavailable") from exc
        guard()
        return ref, content

    def _runtime(self, execution: MetricTaskExecution) -> MetricAnalysisRuntime:
        runtime = self.runtime_factory(execution)
        claim = execution.claim
        if (
            not isinstance(runtime, MetricAnalysisRuntime)
            or runtime.production_mode
            or not isinstance(runtime.checkpointer, ProtectedSqliteSaver)
            or runtime.task_events is not self.events
            or runtime.budgets is not self.budgets
            or runtime.execution_guard is not execution.guard
            or runtime.composition is None
            or runtime.composition.actor != claim.actor
            or runtime.composition.task_id != claim.record.task_id
            or runtime.composition.trace_id != str(claim.record.task_id)
        ):
            raise ValueError("task_runtime_ports_disagree")
        return runtime

    def run_once(self) -> MetricTaskRecord | None:
        claim = self.queue.claim()
        if claim is None:
            return None
        status, failure, result = "interrupted", "execution_interrupted", None
        try:
            with self.queue.execution(claim) as check_lease:

                def guard():
                    check_lease()
                    self._authorize_reference(claim.session_reference, claim.actor)
                    if claim.context_binding is not None:
                        self._verify_binding(
                            claim.actor,
                            claim.context_binding,
                            lambda: self._authorize_reference(claim.session_reference, claim.actor),
                        )

                guard()
                self.events.ensure_started(claim.record.task_id, claim.actor)
                task_context = None
                if claim.context_binding is not None:
                    if self.business_context is None:
                        raise PermissionError("task_context_binding_unavailable")
                    task_context = load_task_context_snapshot(
                        self.business_context.store,
                        claim.actor,
                        claim.context_binding,
                        guard,
                    )
                # The ledger's existing idempotent registration never resets spent usage
                # or the deadline. Queue wait time does not start the execution budget.
                self.budgets.register(claim.record.task_id, claim.actor, Budget())
                self.budgets.ensure_active(claim.record.task_id, claim.actor)
                runtime = self._runtime(MetricTaskExecution(claim.context, guard))
                result = runtime.run(
                    claim.query,
                    claim.actor,
                    thread_id=str(claim.record.thread_id),
                    recover_registered=True,
                    task_context=task_context,
                )
                guard()
                if result.get("task_id") != str(claim.record.task_id):
                    raise ValueError("task_runtime_result_mismatch")
                status, failure = result["status"], None
        except TaskLeaseLost:
            # An expired worker must not settle another worker's claim.
            raise
        except TaskCancellationRequested:
            # Execution has unwound; settlement atomically checks the request and lease.
            status, failure = "interrupted", None
        except BudgetExceededError:
            status, failure = "failed", "budget_exhausted"
        except PermissionError:
            status, failure = "interrupted", "authorization_unavailable"
        except ValueError:
            status, failure = "failed", "invalid_task"
        except Exception:
            status, failure = "interrupted", "execution_interrupted"
        record = self.queue.settle(claim, status, failure)
        if (
            record.status == "completed"
            and self.feedback is not None
            and result is not None
            and result.get("delivery_package")
        ):
            from generaldataagent.business.actions import content_hash

            self.feedback.register_task(
                record.task_id, claim.actor, content_hash(result["delivery_package"])
            )
        return record
