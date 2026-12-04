"""Offline MathKB JSONL export, read-only mock MCP, and Research Hub contracts.

Strict boundaries:
- Offline-only adapter; never connects to production MathKB DB, live MCP, or Hub deploy.
- ProofGraph span validation follows the exact upstream specification in
  ``mathkb/src/lib/proofGraph.ts:62-91@f99e59c0463aa82b916264b64851efb0e60bca98``:
  lines split on ``/\\r?\\n/``, 1-based inclusive line numbers ``start..end``,
  and ``quote in "\\n".join(lines[start - 1 : end])``.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
LOCAL_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")

KIND_RULES: tuple[tuple[str, str], ...] = (
    ("docs/decisions/", "adr"),
    ("docs/paper1/", "paper"),
    ("docs/paper2/", "paper"),
    ("docs/studies/", "study"),
    ("docs/plans/", "plan"),
    ("docs/experiments/", "experiment"),
    ("docs/audits/", "audit"),
    ("docs/specs/", "spec"),
    ("references/", "reference"),
    ("kb/", "kb"),
    ("reports/", "report"),
)

FORBIDDEN_PATH_PREFIXES = (
    "docs/templates/",
    "docs/examples/",
    "outputs/",
    "raw/",
    "logs/",
    "sandbox/",
    ".venv/",
    "dist/",
    "build/",
)
FORBIDDEN_SUFFIXES = frozenset({".html", ".htm", ".log", ".env", ".key", ".pem"})
VALID_RUN_MODES = frozenset({"sandbox", "exploration", "confirmation", "unknown"})
ALLOWED_CORPUS_TIERS = frozenset({"confirmation", "confirmation_strict", "exploration"})
SECRET_PATTERNS = (
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)(api[_-]?key|secret[_-]?token)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{12,}"),
)

AUTHORITATIVE_HUB_EXTENSIONS = frozenset({".md", ".csv", ".json", ".tex", ".lean"})
DERIVED_HUB_EXTENSIONS = frozenset({".html", ".htm"})
ALLOWED_HUB_MODES = frozenset({"research", "fixture_demo"})


class IntegrationContractError(ValueError):
    """Raised when an offline export, proof graph, or hub manifest violates contract."""


@dataclass(frozen=True)
class AdmissionDecision:
    """Result of the shared pre-read/pre-export corpus admission check."""

    admitted: bool
    resolved_run_mode: str
    target_corpus: str
    errors: list[str]


def _check_clean_path_only(path: str) -> None:
    normalized = path.lstrip("./")
    if not normalized or ".." in Path(normalized).parts or normalized.startswith("/"):
        raise IntegrationContractError(f"Unsafe path in candidate: {path!r}")
    for prefix in FORBIDDEN_PATH_PREFIXES:
        if normalized.startswith(prefix) or f"/{prefix}" in normalized:
            raise IntegrationContractError(
                f"Excluded non-research path rejected from corpus: {path!r}"
            )
    suffix = Path(normalized).suffix.lower()
    if suffix in FORBIDDEN_SUFFIXES or Path(normalized).name.startswith(".env"):
        raise IntegrationContractError(
            f"Forbidden file type rejected from corpus: {path!r}"
        )


def _validate_independent_receipt(
    candidate: dict[str, Any],
    commit_sha: Any,
    blob_sha: Any,
    errors: list[str],
) -> None:
    receipt = candidate.get("verification_receipt")
    if not isinstance(receipt, dict):
        errors.append(
            "Strict Confirmation requires a separate independent verification_receipt "
            "(in-process verify_run is an integrity check only, not independent review)"
        )
        return
    if receipt.get("status") != "verified":
        errors.append("verification_receipt must have status='verified'")
    if receipt.get("independent_process") is not True:
        errors.append("verification_receipt must assert independent_process=true")
    for req in ("verifier_id", "verified_utc"):
        val = receipt.get(req)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"verification_receipt missing non-empty {req}")
    if receipt.get("verified_commit_sha") != commit_sha:
        errors.append("verification_receipt verified_commit_sha does not match commit")
    if receipt.get("verified_blob_sha256") != blob_sha:
        errors.append("verification_receipt verified_blob_sha256 does not match hash")


def check_corpus_admission(
    candidate: dict[str, Any],
    *,
    target_corpus: str = "confirmation",
    allow_legacy_unknown: bool = True,
    require_blob_hash: bool = False,
    require_commit_sha: bool = True,
) -> AdmissionDecision:
    """Common pre-read/pre-export admission check for MathKB, Hub, and Static Views.

    Rules:
    - Called BEFORE reading candidate bodies or inserting into exports/summaries/search.
    - Hard-excludes ``run_mode == 'sandbox'`` and sandbox markers/paths even if forged.
    - Never infers ``run_mode`` from ``layer``; missing ``run_mode`` is ``'unknown'``.
    - ``confirmation_strict`` requires ``run_mode='confirmation'``, explicit approval,
      pinned 40-char commit SHA, mandatory 64-char content hash, and an independent
      verification receipt.
    - Keeps approved ``exploration`` strictly separated from ``confirmation``.
    """
    errors: list[str] = []
    if target_corpus not in ALLOWED_CORPUS_TIERS:
        return AdmissionDecision(
            admitted=False,
            resolved_run_mode="unknown",
            target_corpus=target_corpus,
            errors=[f"Invalid target_corpus: {target_corpus!r}"],
        )
    if not isinstance(candidate, dict):
        return AdmissionDecision(
            admitted=False,
            resolved_run_mode="unknown",
            target_corpus=target_corpus,
            errors=["Candidate metadata must be an object"],
        )

    raw_mode = candidate.get("run_mode")
    if raw_mode is None:
        resolved_mode = "unknown"
    elif not isinstance(raw_mode, str) or raw_mode not in VALID_RUN_MODES:
        errors.append(f"Malformed or forged run_mode metadata: {raw_mode!r}")
        resolved_mode = "unknown"
    else:
        resolved_mode = raw_mode

    if resolved_mode == "sandbox" or candidate.get("sandbox_id") is not None:
        errors.append(
            "Sandbox records are permanently excluded from corpus exports, "
            "summaries, search indices, and aggregates."
        )

    if target_corpus == "confirmation_strict":
        if resolved_mode != "confirmation":
            errors.append(
                "Strict Confirmation channel requires explicit "
                f"run_mode='confirmation', got {resolved_mode!r} "
                "(legacy unknown records must stay on compatibility routes)."
            )
    elif target_corpus == "confirmation":
        if resolved_mode == "exploration":
            errors.append(
                "Exploration records must use the separate exploration channel "
                "and cannot enter the confirmation corpus/index/aggregates."
            )
        elif resolved_mode == "unknown" and not allow_legacy_unknown:
            errors.append(
                "Legacy unknown run_mode is not allowed when strict confirmation "
                "mode is required."
            )
    elif target_corpus == "exploration" and resolved_mode != "exploration":
        errors.append(
            f"Exploration channel requires explicit run_mode='exploration', "
            f"got {resolved_mode!r}"
        )

    category = candidate.get("record_category", "research")
    if category != "research":
        errors.append(
            f"Non-research category {category!r} cannot enter corpus "
            f"(path={candidate.get('path')!r}); use operations catalog instead."
        )

    if candidate.get("approved") is not True:
        errors.append(
            f"Unapproved record rejected from corpus: {candidate.get('path')!r}"
        )

    rel_path = candidate.get("path")
    if not isinstance(rel_path, str) or not rel_path.strip():
        errors.append("Candidate metadata requires non-empty string path")
    else:
        try:
            _check_clean_path_only(rel_path)
        except IntegrationContractError as exc:
            errors.append(str(exc))

    commit_sha = candidate.get("commit_sha") or candidate.get("source_sha")
    if require_commit_sha and (
        not isinstance(commit_sha, str) or not HEX40_RE.match(commit_sha)
    ):
        errors.append(
            f"Candidate requires pinned 40-char lowercase hex commit_sha: "
            f"{commit_sha!r}"
        )

    blob_sha = candidate.get("expected_blob_sha256") or candidate.get("blob_sha256")
    must_have_hash = require_blob_hash or target_corpus in {
        "exploration",
        "confirmation_strict",
    }
    if must_have_hash:
        if not isinstance(blob_sha, str) or not HEX64_RE.match(blob_sha):
            errors.append(
                f"Candidate requires verified 64-char blob_sha256 (got {blob_sha!r})"
            )
    elif blob_sha is not None and (
        not isinstance(blob_sha, str) or not HEX64_RE.match(blob_sha)
    ):
        errors.append(f"Malformed blob_sha256: {blob_sha!r}")

    if target_corpus == "confirmation_strict":
        _validate_independent_receipt(candidate, commit_sha, blob_sha, errors)

    return AdmissionDecision(
        admitted=not errors,
        resolved_run_mode=resolved_mode,
        target_corpus=target_corpus,
        errors=errors,
    )


def classify_document_kind(path: str) -> str:
    """Derive document kind strictly from repository-relative path."""
    for prefix, kind in KIND_RULES:
        if path.startswith(prefix):
            return kind
    return "doc"


def extract_h1_title(body: str, fallback: str) -> str:
    """Extract H1 heading (no arbitrary frontmatter extraction)."""
    for line in re.split(r"\r?\n", body):
        stripped = line.strip()
        if stripped.startswith("# "):
            heading = stripped[2:].strip()
            if heading:
                return heading
    for line in re.split(r"\r?\n", body):
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading
        elif stripped:
            return stripped[:120]
    return fallback


def hash_body(body: str) -> str:
    """UTF-8 SHA-256 hex digest matching ``mathkb/src/lib/proofGraph.ts:62``."""
    return sha256(body.encode("utf-8")).hexdigest()


def _check_clean_research_path_and_body(path: str, body: str) -> None:
    _check_clean_path_only(path)
    for pattern in SECRET_PATTERNS:
        if pattern.search(body):
            raise IntegrationContractError(
                f"Secret-like pattern detected; refusing export for {path!r}"
            )


def _git_show_blob(repo_root: Path, commit_sha: str, rel_path: str) -> bytes:
    if not HEX40_RE.match(commit_sha):
        raise IntegrationContractError(
            f"commit_sha must be a pinned 40-char lowercase hex SHA: {commit_sha!r}"
        )
    verify = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-t", commit_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0 or verify.stdout.strip() != "commit":
        raise IntegrationContractError(
            f"Pinned commit_sha not found in {repo_root}: {commit_sha}"
        )
    blob = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{commit_sha}:{rel_path}"],
        capture_output=True,
        check=False,
    )
    if blob.returncode != 0:
        raise IntegrationContractError(
            f"Blob {commit_sha}:{rel_path} not readable in {repo_root}"
        )
    return blob.stdout


def _export_corpus_jsonl(
    allowlist: list[dict[str, Any]],
    output_path: Path,
    *,
    repo_roots: dict[str, Path],
    target_corpus: str,
    allow_legacy_unknown: bool,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for entry in allowlist:
        decision = check_corpus_admission(
            entry,
            target_corpus=target_corpus,
            allow_legacy_unknown=allow_legacy_unknown,
            require_blob_hash=(target_corpus == "exploration"),
            require_commit_sha=True,
        )
        if not decision.admitted:
            raise IntegrationContractError("; ".join(decision.errors))

        repo = entry.get("repo")
        commit_sha = entry.get("commit_sha")
        rel_path = entry.get("path")
        expected_blob_sha = entry.get("expected_blob_sha256") or entry.get(
            "blob_sha256"
        )

        if not isinstance(repo, str) or repo not in repo_roots:
            raise IntegrationContractError(f"Unknown repository in allowlist: {repo!r}")
        if not isinstance(commit_sha, str) or not isinstance(rel_path, str):
            raise IntegrationContractError("Allowlist entry requires commit_sha & path")

        blob = _git_show_blob(repo_roots[repo], commit_sha, rel_path)
        actual_sha = sha256(blob).hexdigest()
        if expected_blob_sha is not None and actual_sha != expected_blob_sha:
            raise IntegrationContractError(
                f"blob_sha256 mismatch for {repo}:{rel_path}: "
                f"expected {expected_blob_sha}, got {actual_sha}"
            )
        body = blob.decode("utf-8")
        _check_clean_research_path_and_body(rel_path, body)

        tier_label = (
            "legacy_compat"
            if decision.resolved_run_mode == "unknown"
            else (
                "confirmation"
                if target_corpus == "confirmation_strict"
                else target_corpus
            )
        )
        records.append(
            {
                "doc_key": f"{repo}:{rel_path}",
                "repo": repo,
                "path": rel_path,
                "commit_sha": commit_sha,
                "blob_sha256": actual_sha,
                "title": extract_h1_title(body, rel_path),
                "kind": classify_document_kind(rel_path),
                "run_mode": decision.resolved_run_mode,
                "corpus_tier": tier_label,
                "body": body,
            }
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(rec, ensure_ascii=False) for rec in records]
    output_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return records


def export_confirmation_mathkb_jsonl(
    allowlist: list[dict[str, Any]],
    output_path: Path,
    *,
    repo_roots: dict[str, Path],
) -> list[dict[str, Any]]:
    """Strict Confirmation exporter requiring approval, pinned SHA, content hash,
    and a separate independent verification receipt (never admits unknown/exploration).
    """
    return _export_corpus_jsonl(
        allowlist,
        output_path,
        repo_roots=repo_roots,
        target_corpus="confirmation_strict",
        allow_legacy_unknown=False,
    )


def export_mathkb_jsonl(
    allowlist: list[dict[str, Any]],
    output_path: Path,
    *,
    repo_roots: dict[str, Path],
) -> list[dict[str, Any]]:
    """Legacy-compatible MathKB exporter (preserves ``unknown`` as ``legacy_compat``).

    Runs the common admission check BEFORE reading blobs. Excludes Sandbox,
    unapproved, malformed, and Exploration records. Legacy entries without ``run_mode``
    stay labeled ``run_mode='unknown'`` and ``corpus_tier='legacy_compat'`` without
    reclassifying them as Confirmation or inferring from ``layer``.
    """
    return _export_corpus_jsonl(
        allowlist,
        output_path,
        repo_roots=repo_roots,
        target_corpus="confirmation",
        allow_legacy_unknown=True,
    )


def export_exploration_mathkb_jsonl(
    allowlist: list[dict[str, Any]],
    output_path: Path,
    *,
    repo_roots: dict[str, Path],
) -> list[dict[str, Any]]:
    """Export approved Exploration records to an explicitly separate JSONL channel.

    Requires ``run_mode == 'exploration'``, pinned 40-char ``commit_sha``, verified
    ``expected_blob_sha256``, and ``approved == True``.
    """
    return _export_corpus_jsonl(
        allowlist,
        output_path,
        repo_roots=repo_roots,
        target_corpus="exploration",
        allow_legacy_unknown=False,
    )


def export_operations_catalog(
    entries: list[dict[str, Any]],
    output_path: Path,
    *,
    repo_roots: dict[str, Path],
) -> dict[str, Any]:
    """Export template/operations catalog separately from the research corpus."""
    items: list[dict[str, Any]] = []
    for entry in entries:
        category = entry.get("record_category")
        if category not in {"operations", "template"}:
            raise IntegrationContractError(
                f"Operations catalog accepts only operations/template, got {category!r}"
            )
        repo = str(entry["repo"])
        commit_sha = str(entry["commit_sha"])
        rel_path = str(entry["path"])
        blob = _git_show_blob(repo_roots[repo], commit_sha, rel_path)
        items.append(
            {
                "doc_key": f"{repo}:{rel_path}",
                "repo": repo,
                "path": rel_path,
                "commit_sha": commit_sha,
                "blob_sha256": sha256(blob).hexdigest(),
                "record_category": category,
            }
        )
    catalog = {
        "schema_version": 1,
        "adapter_mode": "offline_only",
        "catalog_kind": "operations_and_templates",
        "items": items,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return catalog


def check_evidence_spans(body: str, spans: list[dict[str, Any]]) -> None:
    """Validate 1-based inclusive line spans matching mathkb proofGraph.ts:64-72."""
    lines = re.split(r"\r?\n", body)
    for span in spans:
        if not isinstance(span, dict):
            raise IntegrationContractError("Evidence span must be an object")
        start = span.get("start")
        end = span.get("end")
        quote = span.get("quote")
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or not isinstance(quote, str)
        ):
            raise IntegrationContractError(f"Malformed evidence span: {span!r}")
        if start < 1 or start > end or end > len(lines) or not quote.strip():
            raise IntegrationContractError(
                f"Quote does not match lines {start}-{end} (total lines: {len(lines)})"
            )
        window = "\n".join(lines[start - 1 : end])
        if quote not in window:
            raise IntegrationContractError(f"Quote does not match lines {start}-{end}")


def validate_proof_review(body: str, review: dict[str, Any]) -> None:
    """Validate a proofGraph review payload matching mathkb proofGraph.ts:50-91."""
    if not isinstance(review, dict):
        raise IntegrationContractError("Review payload must be an object")
    if "evidence_class" in review:
        raise IntegrationContractError(
            "proofGraph review must not mix evidence_class into proofGraph schema"
        )
    if review.get("approved") is not True:
        raise IntegrationContractError("Review must have approved=true")
    body_hash = review.get("bodyHash")
    if not isinstance(body_hash, str) or not HEX64_RE.match(body_hash):
        raise IntegrationContractError("Review bodyHash must be a 64-char hex digest")
    if hash_body(body) != body_hash:
        raise IntegrationContractError("Document body changed (bodyHash mismatch)")

    statements = review.get("statements")
    proofs = review.get("proofs")
    if not isinstance(statements, list) or not isinstance(proofs, list):
        raise IntegrationContractError("Review requires statements and proofs lists")

    stmt_ids: set[str] = set()
    all_ids: set[str] = set()
    for item in statements:
        if "evidence_class" in item:
            raise IntegrationContractError(
                "proofGraph statement must not embed evidence_class"
            )
        sid = item.get("id")
        if not isinstance(sid, str) or not LOCAL_ID_RE.match(sid):
            raise IntegrationContractError(f"Invalid statement local ID: {sid!r}")
        if item.get("kind") not in {"theorem", "lemma"}:
            raise IntegrationContractError(
                f"Invalid statement kind: {item.get('kind')}"
            )
        if sid in all_ids:
            raise IntegrationContractError(f"Duplicate local ID: {sid}")
        stmt_ids.add(sid)
        all_ids.add(sid)
        check_evidence_spans(body, [item["claim"], *item.get("assumptions", [])])

    for proof in proofs:
        pid = proof.get("id")
        if not isinstance(pid, str) or not LOCAL_ID_RE.match(pid):
            raise IntegrationContractError(f"Invalid proof local ID: {pid!r}")
        if pid in all_ids:
            raise IntegrationContractError(f"Duplicate local ID: {pid}")
        all_ids.add(pid)
        proves = proof.get("proves")
        if proves not in stmt_ids:
            raise IntegrationContractError(f"Unknown proved statement: {proves}")
        proof_ev = proof["evidence"]
        uses = proof.get("uses", [])
        check_evidence_spans(body, [proof_ev, *(u["evidence"] for u in uses)])
        for use in uses:
            u_ev = use["evidence"]
            if u_ev["start"] < proof_ev["start"] or u_ev["end"] > proof_ev["end"]:
                raise IntegrationContractError(
                    "Application evidence is outside its proof"
                )


def _statement_id(doc_key: str, body_hash: str, local_id: str) -> str:
    return json.dumps([doc_key, body_hash, local_id], separators=(",", ":"))


class OfflineMockMcp:
    """Read-only offline mock matching MathKB search/get/proof-dependency shapes.

    Confirmation (plus legacy ``unknown``) and approved ``exploration`` indices are
    kept strictly separated. Sandbox and malformed records are rejected before indexing.
    """

    def __init__(
        self,
        documents: list[dict[str, Any]],
        reviews: list[dict[str, Any]] | None = None,
        *,
        exploration_documents: list[dict[str, Any]] | None = None,
    ) -> None:
        self.adapter_mode = "offline_readonly_mock"
        self._docs: dict[str, dict[str, Any]] = {}
        self._exploration_docs: dict[str, dict[str, Any]] = {}

        for doc in documents:
            self._ingest_doc(doc, target_corpus="confirmation", bucket=self._docs)
        for doc in exploration_documents or []:
            self._ingest_doc(
                doc, target_corpus="exploration", bucket=self._exploration_docs
            )

        self._reviews: dict[str, dict[str, Any]] = {}
        for review in reviews or []:
            doc_key = str(review["docKey"])
            if doc_key not in self._docs:
                raise IntegrationContractError(
                    f"Proof review references unknown docKey: {doc_key}"
                )
            validate_proof_review(self._docs[doc_key]["body"], review)
            self._reviews[doc_key] = review

    @staticmethod
    def _ingest_doc(
        doc: dict[str, Any],
        *,
        target_corpus: str,
        bucket: dict[str, dict[str, Any]],
    ) -> None:
        candidate = {
            **doc,
            "record_category": doc.get("record_category", "research"),
            "approved": doc.get("approved", True),
        }
        decision = check_corpus_admission(
            candidate,
            target_corpus=target_corpus,
            allow_legacy_unknown=(target_corpus == "confirmation"),
            require_blob_hash=(target_corpus == "exploration"),
            require_commit_sha=(target_corpus == "exploration"),
        )
        if not decision.admitted:
            raise IntegrationContractError("; ".join(decision.errors))

        doc_key = str(doc["doc_key"])
        body = str(doc["body"])
        _check_clean_research_path_and_body(str(doc["path"]), body)
        expected = doc.get("blob_sha256")
        actual = hash_body(body)
        if expected is not None and expected != actual:
            raise IntegrationContractError(
                f"Mock document body hash mismatch for {doc_key}"
            )
        bucket[doc_key] = {
            **doc,
            "blob_sha256": actual,
            "run_mode": decision.resolved_run_mode,
            "corpus_tier": target_corpus,
        }

    def _search_bucket(
        self,
        bucket: dict[str, dict[str, Any]],
        query: str,
        *,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        needle = query.lower()
        hits: list[dict[str, Any]] = []
        for doc in bucket.values():
            if kind is not None and doc.get("kind") != kind:
                continue
            haystack = f"{doc.get('title', '')}\n{doc.get('body', '')}".lower()
            if needle in haystack:
                hits.append(
                    {
                        "doc_key": doc["doc_key"],
                        "repo": doc["repo"],
                        "path": doc["path"],
                        "commit_sha": doc.get("commit_sha"),
                        "title": doc.get("title"),
                        "kind": doc.get("kind"),
                        "run_mode": doc.get("run_mode", "unknown"),
                        "corpus_tier": doc.get("corpus_tier"),
                    }
                )
        return sorted(hits, key=lambda item: item["doc_key"])

    def search_documents(
        self, query: str, *, kind: str | None = None
    ) -> list[dict[str, Any]]:
        """Search the Confirmation (and legacy unknown) index only."""
        return self._search_bucket(self._docs, query, kind=kind)

    def search_exploration_documents(
        self, query: str, *, kind: str | None = None
    ) -> list[dict[str, Any]]:
        """Search the separate approved Exploration index only."""
        return self._search_bucket(self._exploration_docs, query, kind=kind)

    def get_document(self, doc_key: str) -> dict[str, Any] | None:
        doc = self._docs.get(doc_key)
        return dict(doc) if doc is not None else None

    def get_exploration_document(self, doc_key: str) -> dict[str, Any] | None:
        doc = self._exploration_docs.get(doc_key)
        return dict(doc) if doc is not None else None

    def list_proof_statements(self, doc_key: str) -> list[dict[str, Any]]:
        review = self._reviews.get(doc_key)
        doc = self._docs.get(doc_key)
        if review is None or doc is None:
            return []
        source = {
            "docKey": doc_key,
            "commitSha": doc.get("commit_sha"),
            "repo": doc["repo"],
            "path": doc["path"],
        }
        return [
            {
                **stmt,
                "statementId": _statement_id(doc_key, review["bodyHash"], stmt["id"]),
                "source": source,
            }
            for stmt in review["statements"]
        ]

    def get_proof_dependencies(
        self, doc_key: str, local_id: str
    ) -> list[dict[str, Any]]:
        review = self._reviews.get(doc_key)
        doc = self._docs.get(doc_key)
        if review is None or doc is None:
            return []
        source = {
            "docKey": doc_key,
            "commitSha": doc.get("commit_sha"),
            "repo": doc["repo"],
            "path": doc["path"],
        }
        stmt_index = {
            (s["source"]["docKey"], s["id"]): s
            for key in self._reviews
            for s in self.list_proof_statements(key)
        }
        deps: list[dict[str, Any]] = []
        for proof in review["proofs"]:
            if proof["proves"] != local_id:
                continue
            for use in proof["uses"]:
                target_ref = use["target"]
                target_stmt = stmt_index.get(
                    (target_ref["docKey"], target_ref["localId"])
                )
                if target_stmt is None:
                    raise IntegrationContractError(
                        f"Missing target statement: {target_ref}"
                    )
                deps.append(
                    {
                        "path": [
                            _statement_id(doc_key, review["bodyHash"], local_id),
                            target_stmt["statementId"],
                        ],
                        "target": target_stmt,
                        "application": {**use["evidence"], **source},
                    }
                )
        return deps


@dataclass(frozen=True)
class HubManifestReport:
    ok: bool
    errors: list[str]


def _validate_hub_path(path: str, *, mode: str, role: str, errors: list[str]) -> None:
    normalized = path.lstrip("./")
    if not normalized or ".." in Path(normalized).parts or normalized.startswith("/"):
        errors.append(f"Unsafe {role} path: {path!r}")
        return
    if mode == "research":
        for prefix in FORBIDDEN_PATH_PREFIXES:
            if normalized.startswith(prefix) or f"/{prefix}" in normalized:
                errors.append(
                    f"Non-research path rejected in research Hub {role}: {path}"
                )
                return
        if Path(normalized).name.startswith(".env"):
            errors.append(f"Secret-like path rejected in Hub {role}: {path}")


def _validate_hub_sources(sources: Any, *, mode: str, errors: list[str]) -> None:
    if not isinstance(sources, list) or not sources:
        errors.append("Hub manifest requires non-empty sources list")
        return
    for item in sources:
        path = str(item.get("path", ""))
        _validate_hub_path(path, mode=mode, role="source", errors=errors)
        raw_mode = item.get("run_mode")
        if raw_mode is not None and (
            not isinstance(raw_mode, str) or raw_mode not in VALID_RUN_MODES
        ):
            errors.append(f"Source {path} has malformed run_mode: {raw_mode!r}")
        elif raw_mode == "sandbox" or item.get("sandbox_id") is not None:
            errors.append(f"Sandbox record rejected from Hub sources: {path}")
        elif raw_mode == "exploration":
            errors.append(
                f"Exploration record {path} must be placed in separate "
                "exploration_sources, not confirmation sources"
            )
        ext = Path(path).suffix.lower()
        if ext in DERIVED_HUB_EXTENSIONS:
            errors.append(f"HTML cannot be an authoritative source: {path}")
        elif ext not in AUTHORITATIVE_HUB_EXTENSIONS:
            errors.append(f"Unsupported authoritative extension for {path}: {ext}")
        sha = item.get("source_sha")
        if not isinstance(sha, str) or not HEX40_RE.match(sha):
            errors.append(f"Source {path} requires 40-char pinned source_sha")
        blob_sha = item.get("blob_sha256")
        if not isinstance(blob_sha, str) or not HEX64_RE.match(blob_sha):
            errors.append(f"Source {path} requires 64-char blob_sha256")


def _validate_hub_aggregates(aggregates: Any, *, mode: str, errors: list[str]) -> None:
    if not isinstance(aggregates, list):
        errors.append("Hub manifest requires selected_aggregates list")
        return
    for agg in aggregates:
        path = str(agg.get("path", ""))
        _validate_hub_path(path, mode=mode, role="selected_aggregate", errors=errors)
        agg_mode = agg.get("run_mode")
        if agg_mode is not None and (
            not isinstance(agg_mode, str) or agg_mode not in VALID_RUN_MODES
        ):
            errors.append(
                f"Selected aggregate {path} has malformed run_mode: {agg_mode!r}"
            )
        elif agg_mode == "sandbox" or agg.get("sandbox_id") is not None:
            errors.append(f"Sandbox record rejected from selected_aggregates: {path}")
        elif agg_mode == "exploration":
            errors.append(
                f"Exploration record {path} cannot enter confirmation "
                "selected_aggregates"
            )
        ext = Path(path).suffix.lower()
        if ext not in {".csv", ".json"}:
            errors.append(f"Selected aggregate must be CSV or JSON: {path}")


def _validate_hub_exploration_sources(
    exploration_sources: Any, *, mode: str, errors: list[str]
) -> None:
    if exploration_sources is None:
        return
    if not isinstance(exploration_sources, list):
        errors.append("Hub manifest exploration_sources must be a list")
        return
    for item in exploration_sources:
        path = str(item.get("path", ""))
        _validate_hub_path(path, mode=mode, role="exploration_source", errors=errors)
        decision = check_corpus_admission(
            {
                **item,
                "commit_sha": item.get("commit_sha") or item.get("source_sha"),
                "record_category": item.get("record_category", "research"),
            },
            target_corpus="exploration",
            allow_legacy_unknown=False,
            require_blob_hash=True,
            require_commit_sha=True,
        )
        if not decision.admitted:
            errors.extend(decision.errors)


def _scan_hub_payload_for_forbidden_modes(
    value: Any,
    *,
    context: str,
    mode: str,
    errors: list[str],
    allow_exploration: bool = False,
) -> None:
    """Recursively reject sandbox, malformed modes, and leaked exploration/paths."""
    if isinstance(value, str):
        if context == "entry" and value.strip():
            _validate_hub_path(value, mode=mode, role="entry", errors=errors)
        return
    if isinstance(value, list):
        for idx, item in enumerate(value):
            _scan_hub_payload_for_forbidden_modes(
                item,
                context=f"{context}[{idx}]",
                mode=mode,
                errors=errors,
                allow_exploration=allow_exploration,
            )
        return
    if not isinstance(value, dict):
        return

    raw_mode = value.get("run_mode")
    if raw_mode is not None and (
        not isinstance(raw_mode, str) or raw_mode not in VALID_RUN_MODES
    ):
        errors.append(f"Malformed run_mode in Hub {context}: {raw_mode!r}")
    elif raw_mode == "sandbox" or value.get("sandbox_id") is not None:
        errors.append(f"Sandbox record rejected in Hub {context}")
    elif raw_mode == "exploration" and not allow_exploration:
        errors.append(
            f"Exploration record rejected in confirmation Hub {context}; "
            "must use separated exploration channel"
        )

    for path_key in ("path", "ref", "entry"):
        pval = value.get(path_key)
        if isinstance(pval, str) and pval.strip():
            _validate_hub_path(
                pval, mode=mode, role=f"{context}.{path_key}", errors=errors
            )

    for key, child in value.items():
        if isinstance(child, (dict, list)):
            _scan_hub_payload_for_forbidden_modes(
                child,
                context=f"{context}.{key}",
                mode=mode,
                errors=errors,
                allow_exploration=allow_exploration,
            )


def validate_hub_manifest(
    manifest: dict[str, Any], *, mode: str = "research"
) -> HubManifestReport:
    """Validate Research Hub source/figure manifest (authoritative vs derived HTML)."""
    errors: list[str] = []
    if mode not in ALLOWED_HUB_MODES:
        return HubManifestReport(
            ok=False,
            errors=[
                f"Unknown Hub validation mode: {mode!r} "
                f"(allowed: {sorted(ALLOWED_HUB_MODES)})"
            ],
        )
    if manifest.get("schema_version") != 1:
        errors.append("Hub manifest requires schema_version == 1")
    if manifest.get("derived_html_policy") != "derived_never_authoritative":
        errors.append("Hub manifest must declare derived_html_policy")

    if manifest.get("entry") is not None:
        _scan_hub_payload_for_forbidden_modes(
            manifest.get("entry"), context="entry", mode=mode, errors=errors
        )
    if manifest.get("recent_changes") is not None:
        _scan_hub_payload_for_forbidden_modes(
            manifest.get("recent_changes"),
            context="recent_changes",
            mode=mode,
            errors=errors,
        )

    _validate_hub_sources(manifest.get("sources"), mode=mode, errors=errors)
    _validate_hub_aggregates(
        manifest.get("selected_aggregates"), mode=mode, errors=errors
    )
    _validate_hub_exploration_sources(
        manifest.get("exploration_sources"), mode=mode, errors=errors
    )
    return HubManifestReport(ok=not errors, errors=errors)


def build_researcher_hub_view(  # noqa: PLR0913
    manifest: dict[str, Any],
    *,
    proof_states: list[dict[str, Any]],
    experiments: list[dict[str, Any]],
    exploration_experiments: list[dict[str, Any]] | None = None,
    filter_layer: str | None = None,
    mode: str = "research",
) -> dict[str, Any]:
    """Build offline data contract demo with Confirmation/Exploration separation.

    Applies recursive pre-admission mode checks to entry, recent_changes,
    proof_states, and experiments before returning any view data.
    """
    validation = validate_hub_manifest(manifest, mode=mode)
    if not validation.ok:
        raise IntegrationContractError(
            f"Invalid Hub manifest: {'; '.join(validation.errors)}"
        )

    payload_errors: list[str] = []
    _scan_hub_payload_for_forbidden_modes(
        proof_states, context="proof_states", mode=mode, errors=payload_errors
    )
    _scan_hub_payload_for_forbidden_modes(
        experiments, context="experiments", mode=mode, errors=payload_errors
    )
    if payload_errors:
        raise IntegrationContractError("; ".join(payload_errors))

    validated_experiments: list[dict[str, Any]] = []
    for exp in experiments:
        raw_mode = exp.get("run_mode")
        normalized_exp = {
            **exp,
            "run_mode": raw_mode if raw_mode is not None else "unknown",
        }
        if filter_layer is None or normalized_exp.get("layer") == filter_layer:
            validated_experiments.append(normalized_exp)

    validated_exploration: list[dict[str, Any]] = []
    for exp in exploration_experiments or []:
        nested_errs: list[str] = []
        _scan_hub_payload_for_forbidden_modes(
            exp,
            context="exploration_experiments",
            mode=mode,
            errors=nested_errs,
            allow_exploration=True,
        )
        if nested_errs:
            raise IntegrationContractError("; ".join(nested_errs))
        decision = check_corpus_admission(
            {
                **exp,
                "commit_sha": exp.get("commit_sha") or exp.get("source_sha"),
                "record_category": exp.get("record_category", "research"),
            },
            target_corpus="exploration",
            allow_legacy_unknown=False,
            require_blob_hash=True,
            require_commit_sha=True,
        )
        if not decision.admitted:
            raise IntegrationContractError("; ".join(decision.errors))
        validated_exploration.append({**exp, "run_mode": "exploration"})

    return {
        "schema_version": 1,
        "mode": "offline_data_contract_demo_no_prod_ui",
        "entry": manifest.get("entry"),
        "recent_changes": list(manifest.get("recent_changes", [])),
        "proof_states": list(proof_states),
        "experiments": validated_experiments,
        "exploration_views": validated_exploration,
        "exploration_sources": list(manifest.get("exploration_sources", [])),
        "selected_aggregates": list(manifest.get("selected_aggregates", [])),
    }
