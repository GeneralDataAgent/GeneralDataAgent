"""Bounded composition of explicitly supplied, admitted Skill instructions."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from generaldataagent.business.extensions import ExtensionAdmission, SkillDefinition
from generaldataagent.contracts import ActorContext

MAX_DEFINITIONS = 64
MAX_SKILLS = 32
MAX_DEPTH = 8
MAX_RENDERED_CHARS = 16000

SkillReference = tuple[str, str, str, str]


@dataclass(frozen=True)
class SkillLoadStep:
    """Admitted metadata for one Skill; the prompt body stays outside the plan."""

    name: str
    version: str
    digest: str
    inputs: tuple[str, ...]
    required_data_domains: tuple[str, ...]
    max_tool_calls: int
    max_tokens: int
    max_seconds: int

    @property
    def reference(self) -> SkillReference:
        return ("skill", self.name, self.version, self.digest)

    @property
    def key(self) -> str:
        return f"{self.name}@{self.version}"


@dataclass(frozen=True)
class SkillLoadPlan:
    """Pinned metadata for an entire closure, before any prompt body is rendered."""

    actor: ActorContext
    context: Mapping[str, str]
    task_budget: Any | None
    steps: tuple[SkillLoadStep, ...]

    @property
    def references(self) -> tuple[SkillReference, ...]:
        return tuple(step.reference for step in self.steps)


def plan_skill_bundle(
    admission: ExtensionAdmission,
    root: SkillDefinition,
    actor: ActorContext,
    context: Mapping[str, str],
    *,
    dependencies: Mapping[str, SkillDefinition] | None = None,
    task_budget=None,
) -> SkillLoadPlan:
    """Admit every Skill, input, domain and budget before reading any prompt body.

    "Metadata first" is an ordering guarantee, not a second content source: the
    caller still supplies the reviewed definitions, but release is refused when
    a body no longer matches the digest pinned here. A later revocation or scope
    change is rechecked at release and again after every body has rendered.
    """
    literal_context = dict(context)
    definitions = _definitions(root, dependencies)
    ordered = _dependency_order(root, definitions)
    steps = []
    for skill in ordered:
        reference = admission._check_skill_metadata(
            skill, actor, literal_context, task_budget=task_budget
        )
        steps.append(
            SkillLoadStep(
                name=skill.name,
                version=skill.version,
                digest=reference[3],
                inputs=tuple(skill.inputs),
                required_data_domains=tuple(skill.required_data_domains),
                max_tool_calls=skill.budget.max_tool_calls,
                max_tokens=skill.budget.max_tokens,
                max_seconds=skill.budget.max_seconds,
            )
        )
    return SkillLoadPlan(
        actor=actor,
        context=MappingProxyType(literal_context),
        task_budget=task_budget,
        steps=tuple(steps),
    )


def release_skill_bundle(
    admission: ExtensionAdmission,
    plan: SkillLoadPlan,
    *,
    root: SkillDefinition,
    dependencies: Mapping[str, SkillDefinition] | None = None,
) -> tuple[str, tuple[SkillReference, ...]]:
    """Release prompt bodies only after the whole plan was admitted."""
    if not isinstance(plan, SkillLoadPlan):
        raise TypeError("skill_load_plan_required")
    definitions = _definitions(root, dependencies)
    expected = {step.key for step in plan.steps}
    if set(definitions) != expected:
        raise ValueError("skill_release_definitions_mismatch")
    sections = []
    for step in plan.steps:
        skill = definitions[step.key]
        if admission.skill_hash(skill) != step.digest:
            raise PermissionError("skill_content_changed_after_plan")
        reference = admission._check_skill_metadata(
            skill, plan.actor, plan.context, task_budget=plan.task_budget
        )
        if reference != step.reference:
            raise PermissionError("skill_metadata_changed_after_plan")
        sections.append((skill, admission._render_skill_content(skill, plan.context)))
    # A revocation during rendering must refuse the assembled bundle too.
    for step in plan.steps:
        admission.require(*step.reference, plan.actor)
    rendered = (
        sections[0][1]
        if len(sections) == 1
        else "\n\n".join(f"Skill {skill.name}@{skill.version}\n{text}" for skill, text in sections)
    )
    if len(rendered) > MAX_RENDERED_CHARS:
        raise ValueError("rendered_skill_bundle_too_large")
    return rendered, plan.references


def render_skill_bundle(
    admission: ExtensionAdmission,
    root: SkillDefinition,
    actor: ActorContext,
    context: Mapping[str, str],
    *,
    dependencies: Mapping[str, SkillDefinition] | None = None,
    task_budget=None,
) -> tuple[str, tuple[SkillReference, ...]]:
    """Resolve supplied name@version definitions without loading code or granting tools.

    Instructions share one literal context and one caller-owned task budget.
    Dependency ceilings are compatibility declarations, not additive execution
    allocations. The existing gateway/model controls still meter actual work.
    """
    plan = plan_skill_bundle(
        admission,
        root,
        actor,
        context,
        dependencies=dependencies,
        task_budget=task_budget,
    )
    return release_skill_bundle(admission, plan, root=root, dependencies=dependencies)


def ordered_skill_definitions(
    root: SkillDefinition, dependencies: Mapping[str, SkillDefinition] | None = None
) -> tuple[SkillDefinition, ...]:
    """Pure declaration checks and dependency order; never admission or rendering."""
    return _dependency_order(root, _definitions(root, dependencies))


def _definitions(root, dependencies):
    if dependencies is not None and not isinstance(dependencies, Mapping):
        raise ValueError("skill_dependency_definitions_invalid")
    definitions = dict(dependencies or {})
    if len(definitions) > MAX_DEFINITIONS:
        raise ValueError("skill_dependency_definitions_limit")
    for key, value in definitions.items():
        if not isinstance(value, SkillDefinition) or key != f"{value.name}@{value.version}":
            raise ValueError("skill_dependency_definition_mismatch")
    root_key = f"{root.name}@{root.version}"
    if root_key in definitions and definitions[root_key] != root:
        raise ValueError("skill_dependency_root_definition_mismatch")
    definitions[root_key] = root
    return definitions


def _dependency_order(root, definitions):
    ordered = []
    visiting, complete = set(), set()
    versions = {}

    def visit(skill, depth):
        key = f"{skill.name}@{skill.version}"
        if key in visiting:
            raise ValueError("skill_dependency_cycle")
        if versions.setdefault(skill.name, skill.version) != skill.version:
            raise ValueError("skill_dependency_version_conflict")
        if depth > MAX_DEPTH:
            raise ValueError("skill_dependency_depth_limit")
        if key in complete:
            return
        visiting.add(key)
        if len(visiting) + len(complete) > MAX_SKILLS:
            raise ValueError("skill_dependency_count_limit")
        for reference in skill.dependencies:
            dependency = definitions.get(reference)
            if dependency is None:
                raise ValueError("skill_dependency_definition_missing")
            if not set(dependency.allowed_tools) <= set(skill.allowed_tools):
                raise PermissionError("skill_dependency_tools_exceed_parent")
            if not set(dependency.required_data_domains) <= set(skill.required_data_domains):
                raise PermissionError("skill_dependency_domains_exceed_parent")
            if any(
                getattr(dependency.budget, field) > getattr(skill.budget, field)
                for field in ("max_tool_calls", "max_tokens", "max_seconds")
            ):
                raise PermissionError("skill_dependency_budget_exceeds_parent")
            visit(dependency, depth + 1)
        visiting.remove(key)
        complete.add(key)
        ordered.append(skill)

    visit(root, 1)
    return tuple(ordered)
