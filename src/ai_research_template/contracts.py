"""Versioned document and claim contracts with lightweight validators.

Orthogonal axes are kept strictly separate:
- ``DocumentState``: editorial lifecycle of a Markdown record
- ``DecisionState``: ADR decision lifecycle
- ``RunState``: execution lifecycle of a referenced run
- ``RunMode``: execution mode (sandbox/exploration/confirmation/unknown)
- ``EvidenceClass``: fine-grained epistemic class of a claim
- ``ResearchLayer``: ``exploration`` vs ``confirmation`` (research iteration layer)
- ``RecordCategory``: corpus admission category (``research``, ``template``, ...)
- ``LineState``: research line lifecycle (``active`` / ``closed``), on the line card

Decision records and line cards also carry a small YAML front matter block that
knowledge-base exporters (MathKB) can read without parsing prose. See
``validate_record_front_matter``.

Linting and validation never promote a claim to a stronger evidence class.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
LOCAL_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
SELF_SHA_PATTERN = re.compile(
    r"(?i)\b(self[_-]?sha|document[_-]?sha256|blob[_-]?sha256)"
    r"\s*[:=]\s*[\"']?[0-9a-f]{40,64}\b"
)

RECOMMENDED_JP_SECTIONS = (
    "要約",
    "問い",
    "結果",
    "意味",
    "限界",
    "再現方法",
    "出典",
)


class DocumentState(StrEnum):
    DRAFT = "draft"
    REVIEW = "review"
    APPROVED = "approved"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"


class DecisionState(StrEnum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    NOT_APPLICABLE = "not_applicable"


class RunState(StrEnum):
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    COMPLETED = "completed"
    NOT_APPLICABLE = "not_applicable"


class RunMode(StrEnum):
    SANDBOX = "sandbox"
    EXPLORATION = "exploration"
    CONFIRMATION = "confirmation"
    UNKNOWN = "unknown"


class EvidenceClass(StrEnum):
    LEAN_CHECKED = "lean_checked"
    PAPER_PROOF = "paper_proof"
    FINITE_EXHAUSTIVE = "finite_exhaustive"
    EMPIRICAL = "empirical"
    HYPOTHESIS = "hypothesis"


class LegacyEvidence(StrEnum):
    EXACT = "exact"
    EMPIRICAL = "empirical"
    EXPLORATORY = "exploratory"


class ResearchLayer(StrEnum):
    EXPLORATION = "exploration"
    CONFIRMATION = "confirmation"


class LineState(StrEnum):
    """Research line lifecycle. A closed line is reopened in a new repository."""

    ACTIVE = "active"
    CLOSED = "closed"


class RecordCategory(StrEnum):
    RESEARCH = "research"
    TEMPLATE = "template"
    OPERATIONS = "operations"
    GENERATED = "generated"
    RAW = "raw"
    SECRET = "secret"


EVIDENCE_TO_LEGACY: dict[EvidenceClass, LegacyEvidence] = {
    EvidenceClass.LEAN_CHECKED: LegacyEvidence.EXACT,
    EvidenceClass.PAPER_PROOF: LegacyEvidence.EXACT,
    EvidenceClass.FINITE_EXHAUSTIVE: LegacyEvidence.EXACT,
    EvidenceClass.EMPIRICAL: LegacyEvidence.EMPIRICAL,
    EvidenceClass.HYPOTHESIS: LegacyEvidence.EXPLORATORY,
}

_LEGACY_STRENGTH: dict[LegacyEvidence, int] = {
    LegacyEvidence.EXPLORATORY: 0,
    LegacyEvidence.EMPIRICAL: 1,
    LegacyEvidence.EXACT: 2,
}

_EVIDENCE_QUALIFIERS: dict[EvidenceClass, dict[str, Any]] = {
    EvidenceClass.LEAN_CHECKED: {
        "machine_checked": True,
        "scope_note": (
            "requires verified Lean toolchain with zero sorry/untrusted axioms"
        ),
    },
    EvidenceClass.PAPER_PROOF: {
        "machine_checked": False,
        "scope_note": "human-reviewed mathematical proof; not machine-checked",
    },
    EvidenceClass.FINITE_EXHAUSTIVE: {
        "machine_checked": False,
        "scope_note": "exact only within the stated finite domain and bounds",
    },
    EvidenceClass.EMPIRICAL: {
        "machine_checked": False,
        "scope_note": "observed over sampled runs with stated units and denominators",
    },
    EvidenceClass.HYPOTHESIS: {
        "machine_checked": False,
        "scope_note": "exploratory hypothesis; not confirmed evidence",
    },
}


@dataclass(frozen=True)
class ValidationResult:
    """Read-only result of contract validation (never mutates or promotes evidence)."""

    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def map_evidence_to_legacy(evidence_class: EvidenceClass | str) -> dict[str, Any]:
    """Map fine-grained ``EvidenceClass`` to legacy ``exact/empirical/exploratory``."""
    ev = (
        evidence_class
        if isinstance(evidence_class, EvidenceClass)
        else EvidenceClass(evidence_class)
    )
    legacy = EVIDENCE_TO_LEGACY[ev]
    return {
        "evidence_class": ev.value,
        "legacy_evidence": legacy.value,
        **_EVIDENCE_QUALIFIERS[ev],
    }


def _check_enum(
    value: Any,
    enum_cls: type[StrEnum],
    field_name: str,
    errors: list[str],
) -> StrEnum | None:
    if not isinstance(value, str):
        errors.append(f"{field_name} must be a string")
        return None
    try:
        return enum_cls(value)
    except ValueError:
        allowed = ", ".join(item.value for item in enum_cls)
        errors.append(f"Invalid {field_name}: {value!r} (allowed: {allowed})")
        return None


def _check_optional_sha(value: Any, field_name: str, errors: list[str]) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not HEX40_RE.match(value):
        errors.append(f"{field_name} must be a 40-char lowercase hex SHA or null")


def validate_claim(claim: dict[str, Any]) -> ValidationResult:
    """Validate a single claim record without promoting its evidence class."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(claim, dict):
        return ValidationResult(ok=False, errors=["Claim must be an object"])

    local_id = claim.get("local_id")
    if not isinstance(local_id, str) or not LOCAL_ID_RE.match(local_id):
        errors.append(f"Invalid claim local_id: {local_id!r}")

    statement = claim.get("statement")
    if not isinstance(statement, str) or not statement.strip():
        errors.append(f"Claim {local_id!r} must have a non-empty statement")

    ev = _check_enum(
        claim.get("evidence_class"), EvidenceClass, "evidence_class", errors
    )
    declared_legacy = _check_enum(
        claim.get("legacy_evidence"), LegacyEvidence, "legacy_evidence", errors
    )

    if isinstance(ev, EvidenceClass) and isinstance(declared_legacy, LegacyEvidence):
        expected_legacy = EVIDENCE_TO_LEGACY[ev]
        if _LEGACY_STRENGTH[declared_legacy] > _LEGACY_STRENGTH[expected_legacy]:
            errors.append(
                f"Evidence promotion is forbidden for claim {local_id!r}: "
                f"{ev.value} maps to {expected_legacy.value}, "
                f"cannot be labeled {declared_legacy.value}"
            )
        elif _LEGACY_STRENGTH[declared_legacy] < _LEGACY_STRENGTH[expected_legacy]:
            warnings.append(
                f"Claim {local_id!r} conservatively downgraded legacy_evidence "
                f"from {expected_legacy.value} to {declared_legacy.value}."
            )

    sources = claim.get("sources")
    if not isinstance(sources, list) or not sources:
        errors.append(f"Claim {local_id!r} must include a non-empty sources list")
    else:
        for idx, src in enumerate(sources):
            if not isinstance(src, dict):
                errors.append(f"Claim {local_id!r} source[{idx}] must be an object")
                continue
            if not isinstance(src.get("ref"), str) or not src["ref"].strip():
                errors.append(f"Claim {local_id!r} source[{idx}] missing ref")
            _check_optional_sha(
                src.get("source_sha"),
                f"claim[{local_id}].sources[{idx}].source_sha",
                errors,
            )
            _check_optional_sha(
                src.get("executing_commit"),
                f"claim[{local_id}].sources[{idx}].executing_commit",
                errors,
            )

    if ev == EvidenceClass.EMPIRICAL:
        if not claim.get("unit") or not claim.get("denominator"):
            warnings.append(
                f"Empirical claim {local_id!r} should specify unit and denominator."
            )

    if ev == EvidenceClass.LEAN_CHECKED and claim.get("toolchain_verified") is not True:
        errors.append(
            f"Claim {local_id!r} cannot be lean_checked without toolchain_verified=true"
        )

    return ValidationResult(ok=not errors, errors=errors, warnings=warnings)


def _effective_claim_legacy(claim: dict[str, Any], ev: EvidenceClass) -> LegacyEvidence:
    """Return explicit claim legacy_evidence (never stronger than default map)."""
    default_legacy = EVIDENCE_TO_LEGACY[ev]
    raw_legacy = claim.get("legacy_evidence")
    if isinstance(raw_legacy, str):
        try:
            explicit = LegacyEvidence(raw_legacy)
        except ValueError:
            return default_legacy
        if _LEGACY_STRENGTH[explicit] <= _LEGACY_STRENGTH[default_legacy]:
            return explicit
    return default_legacy


def _validate_claims_list(
    claims_list: list[dict[str, Any]],
    errors: list[str],
    warnings: list[str],
) -> list[tuple[EvidenceClass, LegacyEvidence]]:
    seen_ids: set[str] = set()
    claim_evidences: list[tuple[EvidenceClass, LegacyEvidence]] = []
    for claim in claims_list:
        res = validate_claim(claim)
        errors.extend(res.errors)
        warnings.extend(res.warnings)
        if isinstance(claim, dict):
            cid = claim.get("local_id")
            if isinstance(cid, str):
                if cid in seen_ids:
                    errors.append(f"Duplicate claim local_id: {cid!r}")
                seen_ids.add(cid)
            ev_raw = claim.get("evidence_class")
            if isinstance(ev_raw, str):
                try:
                    ev = EvidenceClass(ev_raw)
                except ValueError:
                    pass
                else:
                    claim_evidences.append((ev, _effective_claim_legacy(claim, ev)))
    return claim_evidences


def validate_document_contract(
    contract: dict[str, Any],
    markdown_body: str | None = None,
) -> ValidationResult:
    """Validate versioned document/claim metadata and optional Markdown body."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(contract, dict):
        return ValidationResult(
            ok=False, errors=["Document contract must be an object"]
        )

    if contract.get("schema_version") != 1:
        errors.append(
            f"Unsupported document contract schema_version: "
            f"{contract.get('schema_version')!r} (expected 1)"
        )

    _check_enum(contract.get("document_state"), DocumentState, "document_state", errors)
    _check_enum(contract.get("decision_state"), DecisionState, "decision_state", errors)
    _check_enum(contract.get("run_state"), RunState, "run_state", errors)
    _check_enum(contract.get("layer"), ResearchLayer, "layer", errors)
    _check_enum(
        contract.get("record_category"), RecordCategory, "record_category", errors
    )

    if "run_mode" in contract and contract.get("run_mode") is not None:
        rm = _check_enum(contract.get("run_mode"), RunMode, "run_mode", errors)
        if rm == RunMode.SANDBOX:
            if contract.get("document_state") == DocumentState.APPROVED.value:
                errors.append(
                    "Sandbox run_mode records cannot have document_state='approved'"
                )
            if contract.get("record_category") == RecordCategory.RESEARCH.value:
                errors.append(
                    "Sandbox run_mode records cannot enter record_category='research'"
                )

    # source_sha and executing_commit are distinct fields with distinct semantics.
    # Equal values are valid when execution and recording happened on the same commit.
    if "source_sha" not in contract or "executing_commit" not in contract:
        errors.append(
            "Document contract must explicitly include separate "
            "'source_sha' and 'executing_commit' keys (null allowed when absent)"
        )
    else:
        _check_optional_sha(contract.get("source_sha"), "source_sha", errors)
        _check_optional_sha(
            contract.get("executing_commit"), "executing_commit", errors
        )

    if "self_sha" in contract or "document_sha256" in contract:
        errors.append(
            "Document metadata must not embed self-SHA; attach source hashes at export"
        )

    claims = contract.get("claims")
    if not isinstance(claims, list) or not claims:
        errors.append("Document contract must include a non-empty 'claims' list")
        claim_evidences: list[tuple[EvidenceClass, LegacyEvidence]] = []
    else:
        claim_evidences = _validate_claims_list(claims, errors, warnings)

    blanket = contract.get("blanket_legacy_evidence")
    if blanket is not None:
        blanket_enum = _check_enum(
            blanket, LegacyEvidence, "blanket_legacy_evidence", errors
        )
        if isinstance(blanket_enum, LegacyEvidence) and claim_evidences:
            min_strength = min(
                _LEGACY_STRENGTH[eff_legacy] for _, eff_legacy in claim_evidences
            )
            distinct_classes = {ev.value for ev, _ in claim_evidences}
            if _LEGACY_STRENGTH[blanket_enum] > min_strength:
                errors.append(
                    f"Document blanket_legacy_evidence ({blanket_enum.value!r}) "
                    "cannot exceed the weakest claim evidence "
                    "(mixed claims cannot inherit stronger blanket evidence); "
                    f"found evidence classes: {sorted(distinct_classes)}"
                )
            elif blanket_enum == LegacyEvidence.EXACT and len(distinct_classes) > 1:
                errors.append(
                    "Mixed claims cannot inherit blanket 'exact' evidence; "
                    f"found evidence classes: {sorted(distinct_classes)}"
                )

    if markdown_body is not None:
        md_res = validate_japanese_markdown_structure(markdown_body)
        errors.extend(md_res.errors)
        warnings.extend(md_res.warnings)

    return ValidationResult(ok=not errors, errors=errors, warnings=warnings)


FRONT_MATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.DOTALL)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FM_KEY_RE = re.compile(r"^([a-z_][a-z0-9_]*):(?:[ \t]+(.*?))?[ \t]*$")

# Keys each record type declares in its front matter. Values are flat scalars,
# or YAML flow lists of strings for ``supersedes``.
RECORD_FRONT_MATTER: dict[str, dict[str, Any]] = {
    "decision": {
        "required": {"decision_state": DecisionState, "date": "date", "line": "text"},
        "optional": {"supersedes": "list", "superseded_by": "text"},
    },
    "line": {
        "required": {"line_state": LineState, "updated": "date"},
        "optional": {"closed_by": "text"},
    },
}


def _parse_scalar(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _parse_flow_list(raw: str) -> list[str] | None:
    value = raw.strip()
    if not (value.startswith("[") and value.endswith("]")):
        return None
    inner = value[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    for match in re.finditer(r"""\s*("([^"]*)"|'([^']*)'|[^,]+?)\s*(?:,|$)""", inner):
        token = match.group(2) if match.group(2) is not None else match.group(3)
        items.append(token if token is not None else match.group(1).strip())
    return [item for item in items if item]


def parse_front_matter(body: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Parse the leading ``---`` block as flat ``key: value`` lines.

    Returns ``(None, [])`` when there is no front matter. Only the subset the
    record templates use is accepted (no nesting), so no YAML library is needed.
    """
    match = FRONT_MATTER_RE.match(body)
    if not match:
        return None, []
    meta: dict[str, Any] = {}
    errors: list[str] = []
    for lineno, line in enumerate(match.group(1).splitlines(), start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key_match = _FM_KEY_RE.match(line)
        if not key_match:
            errors.append(f"front matter line {lineno}: expected 'key: value'")
            continue
        key, raw = key_match.group(1), key_match.group(2) or ""
        if key in meta:
            errors.append(f"front matter line {lineno}: duplicate key {key!r}")
            continue
        listed = _parse_flow_list(raw)
        meta[key] = listed if listed is not None else _parse_scalar(raw)
    return meta, errors


def validate_record_front_matter(body: str, record_type: str) -> ValidationResult:
    """Validate the front matter of a decision record or a line card.

    ``decision_state: superseded`` requires ``superseded_by``; ``supersedes`` names
    the replaced records as ``<path>`` or ``<path>#<section>`` (a partial replacement),
    with a ``<repo>/`` prefix for another repository.
    """
    if record_type not in RECORD_FRONT_MATTER:
        raise ValueError(f"unknown record type {record_type!r}")
    spec = RECORD_FRONT_MATTER[record_type]
    meta, errors = parse_front_matter(body)
    warnings: list[str] = []
    if meta is None:
        return ValidationResult(ok=False, errors=["missing front matter block (---)"])
    allowed = {**spec["required"], **spec["optional"]}
    for key in meta:
        if key not in allowed:
            warnings.append(f"unknown front matter key {key!r}")
    for key, kind in allowed.items():
        value = meta.get(key)
        if value in (None, "", []):
            if key in spec["required"]:
                errors.append(f"front matter {key!r} is required")
            continue
        if isinstance(kind, type) and issubclass(kind, StrEnum):
            _check_enum(value, kind, key, errors)
        elif kind == "date":
            if not isinstance(value, str) or not DATE_RE.match(value):
                errors.append(f"front matter {key!r} must be YYYY-MM-DD")
        elif kind == "list":
            if not isinstance(value, list):
                errors.append(f'front matter {key!r} must be a list like ["path"]')
        elif not isinstance(value, str):
            errors.append(f"front matter {key!r} must be a string")
    if (
        record_type == "decision"
        and meta.get("decision_state") == DecisionState.SUPERSEDED
        and not meta.get("superseded_by")
    ):
        errors.append("decision_state 'superseded' requires superseded_by")
    if (
        record_type == "line"
        and meta.get("line_state") == LineState.CLOSED
        and not meta.get("closed_by")
    ):
        warnings.append(
            "line_state 'closed' should name the closing record in closed_by"
        )
    return ValidationResult(ok=not errors, errors=errors, warnings=warnings)


def validate_japanese_markdown_structure(body: str) -> ValidationResult:
    """Check H1 heading, absence of self-SHA, and standard Japanese sections."""
    errors: list[str] = []
    warnings: list[str] = []
    lines = re.split(r"\r?\n", body)

    h1_headings = [line[2:].strip() for line in lines if line.startswith("# ")]
    if not h1_headings or not h1_headings[0]:
        errors.append("Markdown document must start with a non-empty H1 heading")

    if SELF_SHA_PATTERN.search(body):
        errors.append(
            "Markdown body must not embed self-SHA/blob_sha256; attach hashes at export"
        )

    h2_headings = {line[3:].strip() for line in lines if line.startswith("## ")}
    missing_sections = [s for s in RECOMMENDED_JP_SECTIONS if s not in h2_headings]
    if missing_sections:
        warnings.append(
            "Missing recommended standard sections: " + ", ".join(missing_sections)
        )

    return ValidationResult(ok=not errors, errors=errors, warnings=warnings)
