"""LLM wrapper for autocedar.

See ``docs/HITL_STEP_C_PLAN.md`` for the implementation contract.
Per §2 of that plan:

- Default provider is the local Codex OAuth bridge. Claude CLI, Anthropic API,
  OpenAI API, and local OpenAI-compatible servers are explicit alternatives.
- Adaptive thinking is on; ``effort`` defaults to ``"high"``.
- The system prompt + the spec text are sent as cache-controlled
  blocks so repeated calls in one session amortize the input-token
  cost. Per-turn user content stays uncached.
- The constructor accepts a provider-neutral ``backend``. The older ``client``
  injection remains a compatibility seam and is wrapped at the Anthropic
  adapter boundary so provider-specific SDK calls never leak into this module.

Structured output is provided via Pydantic schemas at this layer; the
schemas are then translated into the existing dataclasses in
``autocedar.atoms`` so the rest of the pipeline (sugar compile-down,
grounding, etc.) stays unchanged.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Callable, Literal, Optional, Union

from pydantic import BaseModel, Field

from autocedar.atoms import (
    ActionAtom,
    AlternativeEncoding,
    AttributeAtom,
    EntityAtom,
    Example,
    PropertyAtom,
    RequiredSchemaSupport,
    SchemaSupportKind,
    TypeAliasAtom,
)
from autocedar.codex_auth import DEFAULT_CODEX_MODEL
from autocedar.intent_map import (
    IntentMap,
    MapScope,
    MapSentence,
    MapObjectionQuestion,
    MapSlice,
    PermissionsQuestion,
    SliceQuestion,
    is_condition_packet,
)
from autocedar.providers import (
    ChatMessage,
    InstructionPart,
    ModelBackend,
    ResolvedProviderConfig,
    SessionOverrides,
    canonical_provider_id,
    create_backend,
    resolve_api_key,
    resolve_provider_config,
)
from autocedar.providers.anthropic_api import AnthropicAPIBackend


# ---------------------------------------------------------------------------
# Module defaults.
# ---------------------------------------------------------------------------

DEFAULT_ANTHROPIC_MODEL = "claude-opus-4-7"
# API-key validation must never inherit a stale Codex/local runtime model.
ANTHROPIC_API_KEY_VALIDATION_MODEL = DEFAULT_ANTHROPIC_MODEL
DEFAULT_MODEL = DEFAULT_CODEX_MODEL
DEFAULT_MAX_TOKENS = 16000
DEFAULT_EFFORT = "high"
DEFAULT_PROVIDER = "codex"


def default_provider() -> str:
    return resolve_provider_config().provider


def default_model_for_provider(provider: str | None = None) -> str:
    session = SessionOverrides(provider=provider) if provider is not None else None
    return resolve_provider_config(session=session).model


def create_runtime_backend(
    config: ResolvedProviderConfig | None = None,
    *,
    session_api_key: str | None = None,
) -> ModelBackend:
    """Construct the effective backend from resolved settings and credentials."""

    resolved = config or resolve_provider_config()
    kwargs: dict[str, Any] = {}
    if resolved.provider in {"anthropic", "openai", "local"}:
        credential = resolve_api_key(
            resolved.provider,
            session_api_key=session_api_key,
        )
        if credential.api_key:
            kwargs["api_key"] = credential.api_key
    if resolved.provider == "local":
        if resolved.base_url:
            kwargs["base_url"] = resolved.base_url
    return create_backend(resolved.provider, **kwargs)


def _coerce_backend(
    *,
    backend: ModelBackend | None,
    client: Any | None,
    config: ResolvedProviderConfig,
) -> ModelBackend:
    if backend is not None and client is not None:
        raise ValueError("Pass either backend or client, not both.")
    if backend is not None:
        return backend
    if client is None:
        return create_runtime_backend(config)
    if callable(getattr(client, "generate_text", None)) and callable(
        getattr(client, "generate_structured", None),
    ):
        return client
    # Backward compatibility for older tests and embedders. The only code that
    # touches the vendor-specific Messages API remains inside this adapter.
    return AnthropicAPIBackend(client=client)


def _property_prompt_name(spec_text: str) -> str:
    """Condition packets from the intent map use the condition protocol."""
    return "condition_atomization.md" if is_condition_packet(spec_text) else "property_atomization.md"


def _load_prompt(name: str) -> str:
    """Load a prompt template from ``autocedar/prompts/<name>``."""
    path = Path(__file__).resolve().parent / "prompts" / name
    return path.read_text()


MALFORMED_OUTPUT_ATTEMPTS = 3
_MALFORMED_OUTPUT = re.compile(r"returned (invalid|no structured) ")


def _is_malformed_output(exc: Exception) -> bool:
    """Whether a provider error says the model's answer did not parse."""
    return bool(_MALFORMED_OUTPUT.search(str(exc)))


# ---------------------------------------------------------------------------
# Pydantic schemas for LLM-side structured output.
#
# These are deliberately a separate layer from ``autocedar.atoms``: the
# LLM gets a clean, discriminator-tagged shape; the rest of the pipeline
# keeps the dataclasses with sugar-specific validation in __post_init__.
# Translation lives in ``_translate_*`` helpers further down.
# ---------------------------------------------------------------------------


class _LLMContextAttribute(BaseModel):
    """Context-attribute fragment owned by an ActionAtom."""

    field_name: str
    cedar_type: str
    optional: bool = False
    rationale: str = ""
    plain_english_summary: str = ""


class _LLMEntityAtom(BaseModel):
    kind: Literal["entity"]
    name: str
    rationale: str
    plain_english_summary: str
    source_excerpt: str
    members_of: list[str] = Field(default_factory=list)
    enum_values: Optional[list[str]] = None


class _LLMAttributeAtom(BaseModel):
    kind: Literal["attribute"]
    name: str
    rationale: str
    plain_english_summary: str
    source_excerpt: str
    on_entity: str
    field_name: str
    cedar_type: str
    optional: bool = False
    alternatives_considered: list[str] = Field(default_factory=list)


class _LLMActionAtom(BaseModel):
    kind: Literal["action"]
    name: str
    rationale: str
    plain_english_summary: str
    source_excerpt: str
    principal_types: list[str] = Field(default_factory=list)
    resource_types: list[str] = Field(default_factory=list)
    context_attributes: list[_LLMContextAttribute] = Field(default_factory=list)
    parent_groups: list[str] = Field(default_factory=list)


class _LLMTypeAliasAtom(BaseModel):
    kind: Literal["type_alias"]
    name: str
    rationale: str
    plain_english_summary: str
    source_excerpt: str
    cedar_type: str


_LLMStage1Atom = Annotated[
    Union[_LLMEntityAtom, _LLMAttributeAtom, _LLMActionAtom, _LLMTypeAliasAtom],
    Field(discriminator="kind"),
]


class SchemaAtomsResponse(BaseModel):
    """Top-level structured response for schema atomization."""

    atoms: list[_LLMStage1Atom]


class SchemaFixResponse(BaseModel):
    """Top-level structured response for schema-fix retries."""

    fixed_schema_text: str
    explanation: str


class _LLMExample(BaseModel):
    """Adversarial example attached to a Stage 2 property atom."""

    description: str
    request_dict: dict[str, Any]
    decision_under_chosen: Literal["permit", "deny"]
    decisions_under_alternatives: dict[str, Literal["permit", "deny"]] = Field(
        default_factory=dict,
    )
    diagnostic_for: list[str] = Field(default_factory=list)


class _LLMAlternativeEncoding(BaseModel):
    """Alternative property encoding considered by the model."""

    label: str
    interpretive_choice: str
    cedar_text: str


class _LLMRequiredSchemaSupport(BaseModel):
    """One schema hook required by a Stage 2 property atom."""

    kind: SchemaSupportKind
    name: str = ""
    entity: str = ""
    action: str = ""
    field_name: str = ""
    type_name: str = ""
    reason: str = ""


class _LLMPropertyAtom(BaseModel):
    """LLM-side Stage 2 property atom."""

    name: str
    rationale: str
    plain_english_summary: str
    source_excerpt: str
    constraint_type: Literal["ceiling", "floor", "liveness", "rate_limit", "disjointness", "condition"]
    action: str
    principal_types: list[str] = Field(default_factory=list)
    resource_types: list[str] = Field(default_factory=list)
    reference_cedar: str = ""
    required_schema_support: list[_LLMRequiredSchemaSupport] = Field(default_factory=list)
    examples_adversarial: list[_LLMExample] = Field(default_factory=list)
    alternatives_considered: list[_LLMAlternativeEncoding] = Field(default_factory=list)
    rate_limit_window: Optional[str] = None
    rate_limit_threshold: Optional[int] = None
    rate_limit_counter_attr: Optional[str] = None
    disjoint_with: Optional[str] = None
    disjoint_target_body: Optional[str] = None


class PropertyAtomsResponse(BaseModel):
    """Top-level structured response for Stage 2 property elicitation."""

    atoms: list[_LLMPropertyAtom]


class _LLMMapScope(BaseModel):
    id: str
    action: str
    principal_type: str
    resource_type: str
    exhaustive: bool | None
    summary: str = ""


class _LLMMapSlice(BaseModel):
    id: str
    scope_id: str
    summary: str = ""


class _LLMMapSentence(BaseModel):
    node_id: str
    kind: Literal["condition", "interpretation"]
    slice_ids: list[str] = Field(default_factory=list)
    restricts_scope_ids: list[str] = Field(default_factory=list)
    note: str = ""


class IntentMapResponse(BaseModel):
    """The model's intent map: scopes, slices, and classified sentences."""

    scopes: list[_LLMMapScope]
    slices: list[_LLMMapSlice]
    sentences: list[_LLMMapSentence]


class AtomReviewResponse(BaseModel):
    """A model reviewer's decision on one atom, judged against the requirements."""

    decision: Literal["approve", "reject"]
    reason: str


class _LLMNamedReview(BaseModel):
    atom_name: str
    decision: Literal["approve", "reject"]
    reason: str


class AtomBatchReviewResponse(BaseModel):
    """One decision per atom, when several atoms are reviewed in one call."""

    reviews: list[_LLMNamedReview]


class _LLMScopeAnswer(BaseModel):
    scope_id: str
    complete: bool
    reason: str


class PermissionsBatchResponse(BaseModel):
    """One yes/no answer per scope to the permissions question."""

    answers: list[_LLMScopeAnswer]


class _LLMWriterObjection(BaseModel):
    kind: Literal["move_condition", "drop_sentence", "make_interpretation", "reslice_scope"]
    detail: str
    slice_ids: list[str] = Field(default_factory=list)
    restricts_scope_ids: list[str] = Field(default_factory=list)
    scope_id: str = ""
    slice_groups: list[list[str]] = Field(default_factory=list)


class ConditionAtomsResponse(BaseModel):
    """Condition atoms for one requirement, or an objection to where the map puts it."""

    atoms: list[_LLMPropertyAtom]
    map_objection: Optional[_LLMWriterObjection] = None


class ConditionProposal(list):
    """The proposed condition atoms; ``map_objection`` is the writer's objection to the map, if any."""

    map_objection: dict[str, Any] | None = None


class _LLMMapObjection(BaseModel):
    kind: Literal[
        "move_condition",
        "add_condition",
        "make_interpretation",
        "drop_sentence",
        "unmark_scope",
        "other",
    ]
    detail: str
    node_id: str = ""
    scope_id: str = ""
    slice_ids: list[str] = Field(default_factory=list)
    restricts_scope_ids: list[str] = Field(default_factory=list)


class MapReviewResponse(BaseModel):
    """A model reviewer's decision on the intent map, with each problem named."""

    decision: Literal["approve", "reject"]
    reason: str
    objections: list[_LLMMapObjection] = Field(default_factory=list)


class PropertyRejectionPlanResponse(BaseModel):
    """Structured repair action for a rejected property atom."""

    action: Literal[
        "repair_current_property",
        "repair_prior_property",
        "repair_schema",
        "reject_current",
        "ask_user_clarification",
    ]
    target_atom: Optional[str] = None
    reason: str
    repair_instruction: str = ""
    schema_gap_summary: str = ""


# Translated atom types (returned by ``LLMClient.propose_schema_atoms``).
Stage1Atom = Union[EntityAtom, AttributeAtom, ActionAtom, TypeAliasAtom]


# ---------------------------------------------------------------------------
# Translation: Pydantic LLM atoms → autocedar.atoms dataclasses.
# ---------------------------------------------------------------------------


def _translate_entity(llm: _LLMEntityAtom) -> EntityAtom:
    return EntityAtom(
        name=llm.name,
        rationale=llm.rationale,
        plain_english_summary=llm.plain_english_summary,
        source_excerpt=llm.source_excerpt,
        members_of=list(llm.members_of),
        enum_values=list(llm.enum_values) if llm.enum_values is not None else None,
    )

def _translate_attribute(llm: _LLMAttributeAtom) -> AttributeAtom:
    return AttributeAtom(
        name=llm.name,
        rationale=llm.rationale,
        plain_english_summary=llm.plain_english_summary,
        source_excerpt=llm.source_excerpt,
        on_entity=llm.on_entity,
        field_name=llm.field_name,
        cedar_type=llm.cedar_type,
        optional=llm.optional,
        alternatives_considered=list(llm.alternatives_considered),
    )


def _translate_action(llm: _LLMActionAtom) -> ActionAtom:
    context_attrs: dict[str, AttributeAtom] = {}
    for ca in llm.context_attributes:
        # Context attributes are not owned by any entity; we still create an
        # AttributeAtom for them so the data model is uniform.
        context_attrs[ca.field_name] = AttributeAtom(
            name=f"{llm.name}__context__{ca.field_name}",
            rationale=ca.rationale or f"context attribute on action {llm.name}",
            plain_english_summary=ca.plain_english_summary,
            source_excerpt=llm.source_excerpt,
            on_entity="",
            field_name=ca.field_name,
            cedar_type=ca.cedar_type,
            optional=ca.optional,
        )
    return ActionAtom(
        name=llm.name,
        rationale=llm.rationale,
        plain_english_summary=llm.plain_english_summary,
        source_excerpt=llm.source_excerpt,
        principal_types=list(llm.principal_types),
        resource_types=list(llm.resource_types),
        context_attributes=context_attrs,
        parent_groups=list(llm.parent_groups),
    )


def _translate_type_alias(llm: _LLMTypeAliasAtom) -> TypeAliasAtom:
    return TypeAliasAtom(
        name=llm.name,
        rationale=llm.rationale,
        plain_english_summary=llm.plain_english_summary,
        source_excerpt=llm.source_excerpt,
        cedar_type=llm.cedar_type,
    )


def _translate_atom(llm_atom: Any) -> Stage1Atom:
    if isinstance(llm_atom, _LLMEntityAtom):
        return _translate_entity(llm_atom)
    if isinstance(llm_atom, _LLMAttributeAtom):
        return _translate_attribute(llm_atom)
    if isinstance(llm_atom, _LLMActionAtom):
        return _translate_action(llm_atom)
    if isinstance(llm_atom, _LLMTypeAliasAtom):
        return _translate_type_alias(llm_atom)
    raise TypeError(f"unknown LLM atom kind: {type(llm_atom).__name__}")


def _translate_property_atom(llm: _LLMPropertyAtom) -> PropertyAtom:
    reference_cedar = llm.reference_cedar
    disjoint_with = llm.disjoint_with
    if llm.constraint_type == "disjointness":
        reference_cedar = _normalize_disjointness_reference(llm)
        if not disjoint_with and llm.disjoint_target_body:
            disjoint_with = f"{llm.name}_target"
    return PropertyAtom(
        name=llm.name,
        rationale=llm.rationale,
        plain_english_summary=llm.plain_english_summary,
        source_excerpt=llm.source_excerpt,
        constraint_type=llm.constraint_type,
        action=llm.action,
        principal_types=list(llm.principal_types),
        resource_types=list(llm.resource_types),
        reference_cedar=reference_cedar,
        required_schema_support=[
            RequiredSchemaSupport(
                kind=s.kind,
                name=s.name,
                entity=s.entity,
                action=s.action,
                field_name=s.field_name,
                type_name=s.type_name,
                reason=s.reason,
            )
            for s in llm.required_schema_support
        ],
        examples_adversarial=[
            Example(
                description=e.description,
                request_dict=dict(e.request_dict),
                decision_under_chosen=e.decision_under_chosen,
                decisions_under_alternatives=dict(e.decisions_under_alternatives),
                diagnostic_for=list(e.diagnostic_for),
            )
            for e in llm.examples_adversarial
        ],
        alternatives_considered=[
            AlternativeEncoding(
                label=a.label,
                interpretive_choice=a.interpretive_choice,
                cedar_text=a.cedar_text,
            )
            for a in llm.alternatives_considered
        ],
        rate_limit_window=llm.rate_limit_window,
        rate_limit_threshold=llm.rate_limit_threshold,
        rate_limit_counter_attr=llm.rate_limit_counter_attr,
        disjoint_with=disjoint_with,
        disjoint_target_body=llm.disjoint_target_body,
    )


def _normalize_disjointness_reference(llm: _LLMPropertyAtom) -> str:
    """Render disjointness as the primitive ceiling form AutoCedar verifies.

    The reviewable disjointness signal is ``disjoint_target_body``: the Cedar
    boolean condition that must be excluded from otherwise-permitted floors.
    The harness represents that signal as an ``implies`` ceiling whose
    reference permits exactly the complement of the target body. Models often
    reach for literal ``forbid`` policies because the prose says "cannot"; that
    shape is semantically understandable but vacuous for the verifier's
    permit-based satisfiability check, so canonicalize it here.
    """
    target = (llm.disjoint_target_body or "").strip()
    reference = (llm.reference_cedar or "").strip()
    if not target:
        return reference
    if _reference_negates_disjoint_target(reference, target):
        return reference
    principal = llm.principal_types[0] if llm.principal_types else ""
    resource = llm.resource_types[0] if llm.resource_types else ""
    principal_fragment = f"principal is {principal}" if principal else "principal"
    resource_fragment = f"resource is {resource}" if resource else "resource"
    action = llm.action if llm.action.startswith("Action::") else f'Action::"{llm.action}"'
    return (
        f"permit ({principal_fragment}, action == {action}, {resource_fragment})\n"
        f"when {{ !({target}) }};"
    )


def _reference_negates_disjoint_target(reference: str, target: str) -> bool:
    compact_reference = " ".join(reference.split())
    compact_target = " ".join(target.split())
    return f"!({compact_target})" in compact_reference or f"!{compact_target}" in compact_reference


# ---------------------------------------------------------------------------
# LLMClient — the dependency-injection seam.
# ---------------------------------------------------------------------------


class LLMClient:
    """Thin wrapper around AutoCedar's configured LLM provider.

    Construction:
      - ``backend``: a provider-neutral :class:`ModelBackend`.
      - ``client``: deprecated compatibility injection for older tests and
        embedders; wrapped behind the Anthropic backend boundary.
      - ``provider``: one of ``codex``, ``claude-cli``, ``anthropic``,
        ``openai``, or ``local``. When omitted, uses resolved AutoCedar config.
      - ``model``: optional model identifier; when omitted, defaults to the selected provider's
        default model. For Codex this is ``AUTOCEDAR_CODEX_MODEL`` or
        ``gpt-5.5``; for Anthropic this is ``claude-opus-4-7`` unless
        overridden by ``AUTOCEDAR_MODEL`` / ``AUTOCEDAR_AUTHOR_MODEL``; for
        local servers it is ``AUTOCEDAR_LOCAL_MODEL`` or
        ``autocedar-local``.
      - ``max_tokens``: per-call ceiling; defaults to 16000.
      - ``effort``: ``"low" | "medium" | "high" | "max"``; defaults to
        ``"high"`` per the skill guidance for intelligence-sensitive
        workloads.

    Tests may pass a mock provider-neutral backend or a legacy SDK-shaped
    client. No network access is required.
    """

    def __init__(
        self,
        *,
        backend: ModelBackend | None = None,
        client: Optional[Any] = None,
        provider: str | None = None,
        model: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        effort: str | None = None,
        usage_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        session = SessionOverrides(
            provider=provider,
            model=model,
            reasoning_effort=effort,
        )
        config = resolve_provider_config(session=session)
        self._backend = _coerce_backend(backend=backend, client=client, config=config)
        # Retain the old attribute for embedders that introspect it, but runtime
        # generation exclusively uses ``_backend``.
        self._client = client if client is not None else self._backend
        self._provider = config.provider
        self._model = config.model
        self._max_tokens = max_tokens
        self._effort = config.reasoning_effort or DEFAULT_EFFORT
        self._usage_callback = usage_callback

    # ------------------------------------------------------------------
    # Stage 1: schema atom proposal.
    # ------------------------------------------------------------------

    def propose_schema_atoms(self, spec_text: str) -> list[Stage1Atom]:
        """Ask the LLM to propose Stage 1 atoms for a prose spec.

        The system prompt + spec block are marked ``cache_control``
        ``ephemeral`` so repeated calls in the same session amortize
        the input-token cost (per skill §Prompt Caching). The minimum
        cacheable prefix on Opus 4.7 is 4096 tokens — short specs will
        silently bypass the cache, which is harmless.
        """
        system_prompt = _load_prompt("schema_atomization.md")
        response = self._call_parse(
            system_prompt=system_prompt,
            spec_text=spec_text,
            user_turn=(
                "Propose the Stage 1 schema atoms for the spec above. "
                "Order them so each AttributeAtom appears AFTER the "
                "EntityAtom it lives on, and so ActionAtoms appear "
                "after the entities they reference."
            ),
            output_format=SchemaAtomsResponse,
        )
        return [_translate_atom(a) for a in response.parsed_output.atoms]

    # ------------------------------------------------------------------
    # Stage 2: property atom proposal.
    # ------------------------------------------------------------------

    def propose_property_atom(
        self,
        spec_text: str,
        schema_text: str,
        *,
        prior_atoms: list[PropertyAtom] | None = None,
        prior_decisions: list[Any] | None = None,
    ) -> Optional[PropertyAtom]:
        """Ask the LLM for exactly one next Stage 2 property atom.

        Stage 2 is intentionally a one-atom protocol: the model proposes the
        next property, the verifier checks that property, the human reviews it,
        and only then do we ask for another. This keeps the model context
        aligned with the HITL review unit instead of asking for a monolithic
        list of property/reference pairs.
        """
        prior_atoms = prior_atoms or []
        prior_decisions = prior_decisions or []
        system_prompt = _load_prompt("property_atomization.md")
        prior_json = [_summarize_property_atom(atom) for atom in prior_atoms]
        decision_json = [
            _summarize_atom_decision(decision) for decision in prior_decisions
            if getattr(decision, "action", "") != "approve"
            or getattr(decision, "reason", "") or getattr(decision, "edit_delta", {})
        ]
        coverage_instruction = _property_coverage_instruction(prior_atoms)
        response = self._call_parse(
            system_prompt=system_prompt,
            spec_text=spec_text,
            user_turn=(
                "Use this validated Cedar schema as the grounding context:\n\n"
                f"```cedarschema\n{schema_text}\n```\n\n"
                "Already-approved property atoms:\n\n"
                f"```json\n{json.dumps(prior_json, separators=(',', ':'))}\n```\n\n"
                "Prior review decisions and rejected proposals:\n\n"
                f"```json\n{json.dumps(decision_json, separators=(',', ':'))}\n```\n\n"
                f"Coverage instruction for this next atom: {coverage_instruction}\n\n"
                "Propose exactly ONE next Stage 2 property atom for HITL review, "
                "or return an empty `atoms` list if the approved atoms already "
                "cover the spec. The property atom is the review unit. Focus on "
                "one source requirement and attach only the signal/context needed "
                "to verify that requirement. Do not bundle multiple requirements "
                "into one atom. Do not emit a duplicate of an approved or rejected "
                "atom. Non-liveness atoms must include a complete `reference_cedar` "
                "policy. Liveness atoms should include a concrete probe policy "
                "when the requirement names a slice that must remain possible; "
                "leave it empty only for broad legacy liveness."
            ),
            output_format=PropertyAtomsResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        atoms = response.parsed_output.atoms
        if not atoms:
            return None
        return _translate_property_atom(atoms[0])

    def propose_property_atoms(
        self,
        spec_text: str,
        schema_text: str,
        *,
        prior_atoms: list[PropertyAtom] | None = None,
        prior_decisions: list[Any] | None = None,
    ) -> list[PropertyAtom]:
        """Ask the LLM for a bounded local bundle of Stage 2 atoms.

        The bundle is a planner optimization, not a review shortcut: the
        runtime still symbolically verifies and HITL-reviews each returned atom
        one at a time. The model should use this only to cover the current
        source packet, typically returning the floor plus matching
        ceiling/safety/liveness atoms for the same bounded grant.
        """
        prior_atoms = prior_atoms or []
        prior_decisions = prior_decisions or []
        if is_condition_packet(spec_text):
            return self.propose_condition_atoms(spec_text, schema_text, prior_decisions=prior_decisions)
        system_prompt = _load_prompt("property_atomization.md")
        prior_json = [_summarize_property_atom(atom) for atom in prior_atoms]
        decision_json = [
            _summarize_atom_decision(decision) for decision in prior_decisions
            if getattr(decision, "action", "") != "approve"
            or getattr(decision, "reason", "") or getattr(decision, "edit_delta", {})
        ]
        coverage_instruction = _property_coverage_instruction(prior_atoms)
        response = self._call_parse(
            system_prompt=system_prompt,
            spec_text=spec_text,
            user_turn=(
                "Use this validated Cedar schema as the grounding context:\n\n"
                f"```cedarschema\n{schema_text}\n```\n\n"
                "Already-approved property atoms:\n\n"
                f"```json\n{json.dumps(prior_json, separators=(',', ':'))}\n```\n\n"
                "Prior review decisions and rejected proposals:\n\n"
                f"```json\n{json.dumps(decision_json, separators=(',', ':'))}\n```\n\n"
                f"Coverage instruction for this source packet: {coverage_instruction}\n\n"
                "Propose a COMPLETE LOCAL BUNDLE of materially distinct Stage 2 "
                "property atoms for this packet's focus source node, or return an "
                "empty `atoms` list if approved atoms already cover it. The bundle "
                "should normally include both sides of each bounded grant: floor "
                "atoms for required access plus matching ceiling, disjointness, "
                "or liveness atoms for the approved safety boundary. Keep every "
                "atom narrow and independently reviewable; the runtime will review "
                "and verify them one at a time. Do not include requirements from "
                "outside the packet, do not emit duplicates, and do not merge "
                "several source requirements into one atom. Non-liveness atoms "
                "must include complete `reference_cedar` policies. Liveness atoms "
                "should include a concrete probe policy when the requirement names "
                "a slice that must remain possible."
            ),
            output_format=PropertyAtomsResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return [_translate_property_atom(atom) for atom in response.parsed_output.atoms]

    def propose_alternative_property_atom(
        self,
        rejected_atom: PropertyAtom,
        user_reason: str,
        spec_text: str,
        schema_text: str,
        prior_atoms: list[PropertyAtom] | None = None,
    ) -> Optional[PropertyAtom]:
        """Propose a replacement for a rejected Stage 2 property atom."""
        from autocedar.atoms import to_dict as _atom_to_dict

        prior_atoms = prior_atoms or []
        rejected_json = _atom_to_dict(rejected_atom)
        prior_json = [_summarize_property_atom(atom) for atom in prior_atoms]
        user_turn = (
            "Use this validated Cedar schema as the grounding context:\n\n"
            f"```cedarschema\n{schema_text}\n```\n\n"
            "The user rejected this Stage 2 property atom:\n\n"
            f"```json\n{json.dumps(rejected_json, indent=2)}\n```\n\n"
            f"Their reason: {user_reason}\n\n"
            "Already-approved property atoms, which the replacement must remain "
            "consistent with:\n\n"
            f"```json\n{json.dumps(prior_json, separators=(',', ':'))}\n```\n\n"
            "Propose ONE replacement property atom that addresses the user's "
            "concern. Preserve the same source requirement, action, principal "
            "types, resource types, and constraint_type unless the user's reason "
            "explicitly asks to change or drop one of those. If the rejected atom "
            "was a floor with missing conditions, return a repaired floor; if it "
            "was a ceiling with missing conditions, return a repaired ceiling. "
            "Use a fresh atom name when changing semantics, and avoid reusing the "
            "name of any already-approved atom. Return a PropertyAtomsResponse "
            "with a single atom. If no replacement should be proposed, return "
            "an empty atoms list."
        )
        response = self._call_parse(
            system_prompt=_load_prompt(_property_prompt_name(spec_text)),
            spec_text=spec_text,
            user_turn=user_turn,
            output_format=PropertyAtomsResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        atoms = response.parsed_output.atoms
        if not atoms:
            return None
        return _translate_property_atom(atoms[0])

    def plan_property_rejection(
        self,
        *,
        current_atom: PropertyAtom,
        user_reason: str,
        spec_text: str,
        schema_text: str,
        prior_atoms: list[PropertyAtom],
        symbolic_log: list[str],
    ) -> PropertyRejectionPlanResponse:
        """Classify a HITL property rejection into a structured repair action."""
        from autocedar.atoms import to_dict as _atom_to_dict

        prior_json = [_summarize_property_atom(atom) for atom in prior_atoms]
        current_json = _atom_to_dict(current_atom)
        user_turn = (
            "A reviewer rejected the current Stage 2 property atom. Decide what "
            "AutoCedar should do next. Do not infer from keywords; reason about "
            "the source packet, current atom, prior approved atoms, verifier log, "
            "and reviewer explanation.\n\n"
            "Allowed actions:\n"
            "- repair_current_property: current atom captures real intent but its "
            "encoding/direction/scope needs repair.\n"
            "- repair_prior_property: current atom is valid, but one named prior "
            "approved property must be revised, widened, narrowed, or merged.\n"
            "- repair_schema: the current schema cannot express the required intent.\n"
            "- reject_current: current atom is not wanted intent and should be skipped.\n"
            "- ask_user_clarification: the intent cannot be resolved from the packet.\n\n"
            "If the symbolic log contains `identity-consistency: FAILED`, treat "
            "it as a role/base identity-model error, not as a normal type error. "
            "Cedar validates entity equality across entity types, but "
            "`User::alice` is not `Patient::alice`. Choose `repair_schema` when "
            "the schema lacks bridge fields such as `Patient.user: User` or "
            "`LicensedHealthCareProfessional.user: User`; choose "
            "`repair_current_property` when the bridge exists but the atom used "
            "a direct cross-type comparison such as `principal == "
            "resource.patient`, `principal == context.patient`, "
            "`resource.sender == principal`, or `context.session.user == "
            "principal`.\n\n"
            "If action is repair_prior_property, set target_atom to the exact "
            "name of the prior atom to repair. If action is repair_schema, fill "
            "schema_gap_summary with the missing schema concept. Always provide "
            "a concrete repair_instruction.\n\n"
            "Current property atom:\n"
            f"```json\n{json.dumps(current_json, indent=2)}\n```\n\n"
            "Reviewer reason:\n"
            f"{user_reason}\n\n"
            "Symbolic verifier log for current atom:\n"
            f"```json\n{json.dumps(symbolic_log, indent=2)}\n```\n\n"
            "Prior approved property atoms:\n"
            f"```json\n{json.dumps(prior_json, separators=(',', ':'))}\n```\n\n"
            "Validated Cedar schema:\n"
            f"```cedarschema\n{schema_text}\n```"
        )
        response = self._call_parse(
            # Its own prompt: the atomization prompts ask for atoms, and a
            # model that follows them returns the wrong shape.
            system_prompt=_load_prompt("repair_planner.md"),
            spec_text=spec_text,
            user_turn=user_turn,
            output_format=PropertyRejectionPlanResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return response.parsed_output

    # ------------------------------------------------------------------
    # Stage 1 fix: ask the LLM to fix a cedar-validate failure.
    # ------------------------------------------------------------------

    def review_atom_against_requirements(
        self,
        *,
        atom: Any,
        spec_text: str,
        schema_text: str,
        approved_atoms: list[PropertyAtom],
    ) -> AtomReviewResponse:
        """Judge whether one atom means what the requirements say.

        Used when no person reviews atoms. The full requirements document is
        the reference; the atom's Cedar has already passed AutoCedar's checks.
        """
        from autocedar.atoms import to_dict as _atom_to_dict

        kind = "property atom" if isinstance(atom, PropertyAtom) else "schema atom"
        user_turn = (
            f"Review this {kind} against the requirements.\n\n"
            f"```json\n{json.dumps(_atom_to_dict(atom), indent=2, default=str)}\n```\n\n"
            "Earlier approved property atoms:\n"
            f"```json\n{json.dumps([_summarize_property_atom(a) for a in approved_atoms], separators=(',', ':'))}\n```\n\n"
            "Current Cedar schema (may be empty while the schema is being built):\n"
            f"```cedarschema\n{schema_text}\n```"
        )
        response = self._call_parse(
            system_prompt=_load_prompt("atom_review.md"),
            spec_text=spec_text,
            user_turn=user_turn,
            output_format=AtomReviewResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return response.parsed_output

    def build_intent_map(
        self,
        *,
        outline: str,
        schema_actions: str,
        feedback: str = "",
        previous: IntentMap | None = None,
    ) -> IntentMap:
        """Map the whole document: scopes, slices, and each sentence's role."""
        user_turn = (
            "Schema actions with their principal and resource types:\n"
            f"{schema_actions}\n\n"
        )
        if previous is not None:
            user_turn += (
                "Your earlier map:\n"
                f"```json\n{json.dumps(previous.to_dict(), indent=1)}\n```\n\n"
                "Problems to fix:\n"
                f"{feedback}\n\n"
                "Return the whole corrected map."
            )
        else:
            user_turn += "Return the intent map for this document."
        response = self._call_parse(
            system_prompt=_load_prompt("intent_map.md"),
            spec_text=outline,
            user_turn=user_turn,
            output_format=IntentMapResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        parsed = response.parsed_output
        return IntentMap(
            scopes=[MapScope(**item.model_dump()) for item in parsed.scopes],
            slices=[MapSlice(**item.model_dump()) for item in parsed.slices],
            sentences=[MapSentence(**item.model_dump()) for item in parsed.sentences],
        )

    def review_intent_map(self, *, intent_map: IntentMap, outline: str) -> MapReviewResponse:
        """Judge whether the map assigns every sentence where the document puts it."""
        response = self._call_parse(
            system_prompt=_load_prompt("map_review.md"),
            spec_text=outline,
            user_turn=(
                "Review this intent map against the document.\n\n"
                f"{intent_map.review_text}\n\n"
                "The same map as data:\n"
                f"```json\n{json.dumps(intent_map.to_dict(), separators=(',', ':'))}\n```"
            ),
            output_format=MapReviewResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return response.parsed_output

    def answer_slice_question(self, *, question: SliceQuestion, outline: str) -> AtomReviewResponse:
        """Answer whether an unconditional slice is a real permission (approve = keep it)."""
        response = self._call_parse(
            system_prompt=_load_prompt("unconditional_slice.md"),
            spec_text=outline,
            user_turn=question.render(),
            output_format=AtomReviewResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return response.parsed_output

    def answer_permissions_question(self, *, question: PermissionsQuestion, outline: str) -> AtomReviewResponse:
        """Answer for the author whether the document lists every permission (approve = yes)."""
        response = self._call_parse(
            system_prompt=_load_prompt("permissions_complete.md"),
            spec_text=outline,
            user_turn=question.render(),
            output_format=AtomReviewResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return response.parsed_output

    def propose_condition_atoms(
        self,
        packet_text: str,
        schema_text: str,
        *,
        prior_decisions: list[Any] | None = None,
    ) -> list[PropertyAtom]:
        """One condition atom per scope of the packet's requirement.

        ``prior_decisions`` should be the decisions on this requirement only;
        the pipeline filters them so rejection reasons reach the retry.
        """
        decision_json = [
            _summarize_atom_decision(decision) for decision in prior_decisions or []
            if getattr(decision, "action", "") != "approve"
        ]
        response = self._call_parse(
            system_prompt=_load_prompt("condition_atomization.md"),
            spec_text=packet_text,
            user_turn=(
                "Use this validated Cedar schema:\n\n"
                f"```cedarschema\n{schema_text}\n```\n\n"
                "Earlier decisions on this requirement:\n\n"
                f"```json\n{json.dumps(decision_json, separators=(',', ':'))}\n```\n\n"
                "Return one condition atom for each scope in the packet."
            ),
            output_format=ConditionAtomsResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        proposal = ConditionProposal(_translate_property_atom(atom) for atom in response.parsed_output.atoms)
        objection = response.parsed_output.map_objection
        proposal.map_objection = objection.model_dump() if objection is not None else None
        return proposal

    def review_atoms_batch(
        self,
        *,
        atoms: list[Any],
        spec_text: str,
        schema_text: str,
        approved_atoms: list[PropertyAtom],
    ) -> dict[str, AtomReviewResponse]:
        """Judge several atoms in one call, each on its own; returns the reviews by atom name."""
        from autocedar.atoms import to_dict as _atom_to_dict

        kind = "property atoms" if isinstance(atoms[0], PropertyAtom) else "schema atoms"
        user_turn = (
            f"Review each of these {len(atoms)} {kind} against the requirements, each on its own, "
            "with the same care as a single atom. Return one review per atom, with its exact name.\n\n"
            f"```json\n{json.dumps([_atom_to_dict(a) for a in atoms], indent=2, default=str)}\n```\n\n"
            "Earlier approved property atoms:\n"
            f"```json\n{json.dumps([_summarize_property_atom(a) for a in approved_atoms], separators=(',', ':'))}\n```\n\n"
            "Current Cedar schema (may be empty while the schema is being built):\n"
            f"```cedarschema\n{schema_text}\n```"
        )
        response = self._call_parse(
            system_prompt=_load_prompt("atom_review.md"),
            spec_text=spec_text,
            user_turn=user_turn,
            output_format=AtomBatchReviewResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return {
            r.atom_name: AtomReviewResponse(decision=r.decision, reason=r.reason)
            for r in response.parsed_output.reviews
        }

    def answer_permissions_batch(self, *, question: PermissionsQuestion, outline: str) -> dict[str, _LLMScopeAnswer]:
        """The permissions question for several scopes in one call, answered for each scope on its own."""
        response = self._call_parse(
            system_prompt=_load_prompt("permissions_complete.md"),
            spec_text=outline,
            user_turn=question.render() + (
                "\n\nAnswer for each scope on its own, by its id: a document can list every way to "
                "allow one action and only examples of another."
            ),
            output_format=PermissionsBatchResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return {a.scope_id: a for a in response.parsed_output.answers}

    def answer_map_objection(self, *, question: MapObjectionQuestion, outline: str) -> AtomReviewResponse:
        """Judge the condition writer's objection to the map (approve = change the map)."""
        response = self._call_parse(
            system_prompt=_load_prompt("map_objection.md"),
            spec_text=outline,
            user_turn=question.render(),
            output_format=AtomReviewResponse,
            effort_override=_stage2_effort(self._provider, self._effort),
        )
        return response.parsed_output

    def answer_question_about_atom(
        self,
        atom: Any,
        question: str,
        spec_text: str,
    ) -> str:
        """Answer a user's free-text question about one reviewed atom.

        Used by the interactive review loop's ``[Q]`` key. The atom is
        rendered as JSON in the user turn so the model has the full
        context (rationale, plain English, source excerpt, fields).
        Returns plain text — no structured output needed.
        """
        from autocedar.atoms import to_dict as _atom_to_dict

        atom_json = _atom_to_dict(atom)
        is_property_atom = isinstance(atom, PropertyAtom)
        atom_stage = "Stage 2 property atom" if is_property_atom else "Stage 1 schema atom"
        user_turn = (
            f"The user is reviewing this {atom_stage}:\n\n"
            f"```json\n{atom_json}\n```\n\n"
            f"They ask: {question}\n\n"
            "Answer their question in 1–3 sentences. Stay focused on "
            "this atom and the spec; do not propose changes unless the "
            "user explicitly asks for one."
        )
        response = self._call_text(
            system_prompt=_load_prompt(
                _property_prompt_name(spec_text) if is_property_atom else "schema_atomization.md",
            ),
            spec_text=spec_text,
            user_turn=user_turn,
        )
        return response

    def propose_alternative_atom(
        self,
        rejected_atom: Stage1Atom,
        user_reason: str,
        spec_text: str,
    ) -> Optional[Stage1Atom]:
        """Propose a replacement for an atom the user rejected.

        Used by the interactive review loop's ``[R]`` key. Returns the
        first atom in the LLM's response (always re-using the same
        ``SchemaAtomsResponse`` schema for consistency), or ``None`` if
        the LLM declined to propose an alternative.
        """
        from autocedar.atoms import to_dict as _atom_to_dict

        atom_json = _atom_to_dict(rejected_atom)
        user_turn = (
            "The user rejected this Stage 1 atom:\n\n"
            f"```json\n{atom_json}\n```\n\n"
            f"Their reason: {user_reason}\n\n"
            "Propose ONE replacement atom of the same kind that "
            "addresses the user's concern. Return your proposal in "
            "the same SchemaAtomsResponse format (atoms list with a "
            "single entry). If you cannot improve on the rejected "
            "atom, return an empty atoms list."
        )
        response = self._call_parse(
            system_prompt=_load_prompt("schema_atomization.md"),
            spec_text=spec_text,
            user_turn=user_turn,
            output_format=SchemaAtomsResponse,
        )
        atoms = response.parsed_output.atoms
        if not atoms:
            return None
        return _translate_atom(atoms[0])

    def fix_schema(
        self,
        schema_text: str,
        cedar_error_message: str,
        spec_text: str,
    ) -> str:
        """Ask the LLM to fix a schema that ``cedar validate`` rejected.

        Returns the corrected schema text. The schema-fix prompt is its own
        template: given the atomization prompt, a model returns schema atoms,
        which do not parse as a SchemaFixResponse.
        """
        system_prompt = _load_prompt("schema_fix.md")
        user_turn = (
            "The schema you proposed failed `cedar validate`. The "
            "validator error is:\n\n"
            f"```\n{cedar_error_message}\n```\n\n"
            "The current schema is:\n\n"
            f"```cedarschema\n{schema_text}\n```\n\n"
            "Produce a corrected schema. Keep the entity, attribute, "
            "action, and type-alias structure as close as possible to "
            "what you proposed previously — fix only what the validator "
            "rejected."
        )
        response = self._call_parse(
            system_prompt=system_prompt,
            spec_text=spec_text,
            user_turn=user_turn,
            output_format=SchemaFixResponse,
        )
        return response.parsed_output.fixed_schema_text

    # ------------------------------------------------------------------
    # Internal: shared parse helper.
    # ------------------------------------------------------------------

    def _call_parse(
        self,
        *,
        system_prompt: str,
        spec_text: str,
        user_turn: str,
        output_format: type[BaseModel],
        effort_override: str | None = None,
    ) -> Any:
        """Generate structured output with a cache-hinted instruction prefix.

        Caching layout (per skill §Prompt Caching):

          render order: tools → system → messages

          system: [
            {"type": "text", "text": <stable system prompt>},
            {"type": "text", "text": <spec wrapped in <spec> tags>,
             "cache_control": {"type": "ephemeral"}},   ← cache breakpoint
          ]
          messages: [{"role": "user", "content": <per-turn request>}]
                                                       ← uncached, varies

        Only one breakpoint is needed; the system+spec is the entire
        cached prefix.
        """
        system = self._system_instructions(
            system_prompt=system_prompt,
            spec_text=spec_text,
        )
        started = time.monotonic()
        result = None
        try:
            for attempt in range(MALFORMED_OUTPUT_ATTEMPTS):
                try:
                    result = self._backend.generate_structured(
                        model=self._model,
                        max_tokens=self._max_tokens,
                        reasoning_effort=effort_override or self._effort,
                        system=system,
                        messages=(ChatMessage(role="user", content=user_turn),),
                        output_type=output_format,
                    )
                    break
                except Exception as exc:
                    # A model answer that is not the requested JSON is a bad
                    # sample, not a broken run: ask again.
                    if attempt + 1 >= MALFORMED_OUTPUT_ATTEMPTS or not _is_malformed_output(exc):
                        raise
        finally:
            if self._usage_callback:
                usage = result.usage if result is not None else None
                self._usage_callback({
                    "operation": output_format.__name__, "model": self._model,
                    "effort": effort_override or self._effort,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "success": result is not None,
                    "prompt_characters": len(system_prompt) + len(spec_text) + len(user_turn),
                    "input_tokens": getattr(usage, "input_tokens", None),
                    "output_tokens": getattr(usage, "output_tokens", None),
                    "cached_input_tokens": getattr(usage, "cache_read_input_tokens", None),
                })
        return SimpleNamespace(parsed_output=result.parsed, usage=result.usage)

    def _call_text(
        self,
        *,
        system_prompt: str,
        spec_text: str,
        user_turn: str,
    ) -> str:
        """Generate plain text through the provider-neutral backend.

        Used by ``answer_question_about_atom``. The cache layout is
        identical to ``_call_parse`` so the system+spec cache is shared
        across propose / fix / answer calls in one session.
        """
        result = self._backend.generate_text(
            model=self._model,
            max_tokens=self._max_tokens,
            reasoning_effort=self._effort,
            system=self._system_instructions(
                system_prompt=system_prompt,
                spec_text=spec_text,
            ),
            messages=(ChatMessage(role="user", content=user_turn),),
        )
        return result.text

    def _system_instructions(
        self,
        *,
        system_prompt: str,
        spec_text: str,
    ) -> tuple[InstructionPart, InstructionPart]:
        return (
            InstructionPart(text=system_prompt),
            InstructionPart(
                text=f"<spec>\n{spec_text}\n</spec>",
                cache_hint="ephemeral",
            ),
        )


def _stage2_effort(provider: str, configured_effort: str) -> str:
    """Use cheap bounded reasoning for Codex property-level calls."""
    if canonical_provider_id(provider) == "codex":
        return "low"
    return configured_effort


def _summarize_property_atom(atom: PropertyAtom) -> dict[str, Any]:
    from autocedar.source_doc import atom_source_ids

    result = {
        "name": atom.name,
        "constraint_type": atom.constraint_type,
        "action": atom.action,
        "principal_types": list(atom.principal_types),
        "resource_types": list(atom.resource_types),
        "plain_english_summary": atom.plain_english_summary,
        "source_node_ids": atom_source_ids(atom),
        "reference_cedar": atom.reference_cedar,
    }
    # Legacy/unattributed atoms still need their source text.
    if not result["source_node_ids"]:
        result["source_excerpt"] = atom.source_excerpt
    # Compile-down fields are part of the target, even when the reference alone
    # looks identical (e.g. a disjointness patch affecting sibling floors).
    for key in ("disjoint_target_body", "disjoint_with", "rate_limit_window",
                "rate_limit_threshold", "rate_limit_counter_attr"):
        value = getattr(atom, key, None)
        if value is not None:
            result[key] = value
    return {key: value for key, value in result.items() if value != [] and value != ""}


def _summarize_atom_decision(decision: Any) -> dict[str, Any]:
    return {
        "atom_name": getattr(decision, "atom_name", "?"),
        "action": getattr(decision, "action", "?"),
        "reason": getattr(decision, "reason", ""),
        "edit_delta": getattr(decision, "edit_delta", {}),
    }


def _property_coverage_instruction(prior_atoms: list[PropertyAtom]) -> str:
    counts: dict[str, int] = {}
    for atom in prior_atoms:
        counts[atom.constraint_type] = counts.get(atom.constraint_type, 0) + 1
    floor_atoms = [atom for atom in prior_atoms if atom.constraint_type == "floor"]
    safety_actions = {
        atom.action
        for atom in prior_atoms
        if atom.constraint_type in {"ceiling", "disjointness", "rate_limit"}
    }
    unbounded_floor_atoms = [
        atom for atom in floor_atoms if atom.action and atom.action not in safety_actions
    ]
    if counts.get("floor", 0) == 0:
        return (
            "No approved floor atoms exist yet. If the spec contains any positive "
            "permission language such as 'can', 'may', 'must be able', 'allows', "
            "or a use-case success path, propose one missing floor atom now before "
            "adding more ceilings or disjointness atoms. That floor is only the "
            "first side of a bounded grant; after it is approved, Stage 2 should "
            "surface the matching ceiling/safety side unless the source clearly "
            "says the grant is only an example."
        )
    if unbounded_floor_atoms:
        names = ", ".join(atom.name for atom in unbounded_floor_atoms[:5])
        return (
            "Approved floors exist without any same-action ceiling/disjointness "
            f"yet: {names}. Prefer the missing bounded-grant ceiling/safety side "
            "next. The ceiling should keep the action inside the union of the "
            "approved allowed slices for that action/resource shape; do not emit "
            "a narrow ceiling that would exclude another approved same-action "
            "floor. Propose another floor first only if the source has an "
            "uncovered positive slice that must be included in that same union."
        )
    if counts.get("floor", 0) < counts.get("ceiling", 0) + counts.get("disjointness", 0):
        return (
            "Safety atoms currently outnumber floors. Prefer the next missing "
            "floor for an explicit allowed workflow unless every positive "
            "permission path in the spec already has a floor. This does not "
            "make conditional positive grants floor-only: once a floor exists "
            "for an intended allowed slice, the plan still needs a same-action "
            "ceiling/disjointness that keeps that grant inside the approved "
            "slice unless the source text clearly says it is only an example."
        )
    return (
        "Continue with the most important missing property. Before returning an "
        "empty atoms list, audit existing floors as bounded allowed slices. A "
        "positive conditional grant like a role acting on a related resource "
        "usually needs both the floor and a same-action ceiling/disjointness "
        "covering the same approved slice, unless the source text clearly says "
        "the condition is only an example or non-exhaustive. For multi-slice "
        "actions, the ceiling must be a union of approved slices, not a narrow "
        "local ceiling that would exclude sibling floors. Check every condition "
        "named by the source against the approved floor and safety boundaries. "
        "Do not invent additional conditions. Return empty only when the focus "
        "requirement is covered; neighboring source nodes provide context and "
        "are not additional work for this packet."
    )
