"""Explicit source plan to immutable snapshot, with visible failures and review state."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from vietlegalcorpus.hierarchy import segment_legal_hierarchy
from vietlegalcorpus.identity import (
    document_identifier,
    document_version_identifier,
    sha256_bytes,
    sha256_text,
)
from vietlegalcorpus.ingestion import (
    IngestionPolicy,
    _validate_official_url,
    ingest_local_file,
    ingest_official_url,
)
from vietlegalcorpus.parsing import DocxParser, HtmlParser, ParseStatus, PdfParser, PlainTextParser
from vietlegalcorpus.quality import CorpusBundle, SourceEvidence
from vietlegalcorpus.schemas import (
    DocumentType,
    DocumentVersion,
    LegalDocument,
    LegalStatus,
    Provision,
    ProvisionVersion,
    RetrievalMethod,
    SourceArtifact,
)
from vietlegalcorpus.snapshot import build_snapshot
from vietlegalcorpus.source_review import OfficialSourceReview, ReviewDecision, read_source_review


class SourceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str
    title: str = Field(min_length=1)
    document_type: DocumentType
    official_number: str = Field(min_length=1)
    issuing_authority: str | None = None
    version_label: str = "original"
    promulgated_on: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    status: LegalStatus = LegalStatus.UNKNOWN


class BatchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0.0"] = "1.0.0"
    corpus_id: str
    created_at: AwareDatetime
    review_date: date
    config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    allowed_hosts: tuple[str, ...] = (
        "vbpl.vn",
        "www.vbpl.vn",
        "vanban.chinhphu.vn",
        "congbao.chinhphu.vn",
    )
    target_document_count: int = Field(default=5, ge=1)
    source_review: str | None = None
    sources: tuple[SourceSpec, ...] = Field(min_length=1)


def _publish_text(path: Path, text: str) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".vlc-batch-", delete=False) as staged:
        temporary = Path(staged.name)
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _acquire_official(url: str, storage_root: Path, policy: IngestionPolicy) -> SourceArtifact:
    _validate_official_url(url, policy)
    receipts = storage_root / "receipts"
    receipts.mkdir(parents=True, exist_ok=True)
    receipt = receipts / f"{sha256_text(url)}.json"
    if not receipt.exists():
        artifact = ingest_official_url(url, storage_root, policy)
        _publish_text(receipt, artifact.model_dump_json())
        return artifact

    artifact = SourceArtifact.model_validate_json(receipt.read_bytes())
    _validate_official_url(artifact.source_locator, policy)
    if (
        artifact.retrieval_method != RetrievalMethod.OFFICIAL_HTTP
        or artifact.media_type not in policy.allowed_media_types
        or artifact.byte_length > policy.max_bytes
    ):
        raise ValueError("cached acquisition conflicts with ingestion policy")
    return artifact


def _artifact_content(root: Path, artifact: SourceArtifact) -> bytes:
    path = root / artifact.storage_path
    if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
        raise ValueError("artifact path escapes batch storage")
    if path.stat().st_size != artifact.byte_length:
        raise ValueError("stored artifact length does not match its acquisition receipt")
    content = path.read_bytes()
    if sha256_bytes(content) != artifact.sha256:
        raise ValueError("stored artifact checksum does not match its acquisition receipt")
    return content


def run_batch(plan_path: Path, output_dir: Path, report_path: Path) -> dict[str, object]:
    """Continue past per-source failures; publish only a fully built validated snapshot."""
    plan = BatchPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    report_resolved = report_path.resolve()
    input_paths = {plan_path.resolve()}
    if plan.source_review:
        input_paths.add((plan_path.parent / plan.source_review).resolve())
    input_paths.update(
        (plan_path.parent / spec.source).resolve()
        for spec in plan.sources
        if not spec.source.startswith("https://")
    )
    if report_resolved in input_paths or report_resolved.is_relative_to(output_dir.resolve()):
        raise ValueError("batch report must be separate from the snapshot and plan inputs")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    storage_root = report_path.parent / (report_path.stem + "-artifacts")
    policy = IngestionPolicy(
        frozenset(plan.allowed_hosts),
        frozenset(
            {
                "text/plain",
                "text/html",
                "application/pdf",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            }
        ),
    )
    parsers = {
        media: parser
        for parser in (PlainTextParser(), HtmlParser(), DocxParser(), PdfParser())
        for media in parser.media_types
    }
    artifacts: list[SourceArtifact] = []
    documents: list[LegalDocument] = []
    versions: list[DocumentVersion] = []
    provisions: list[Provision] = []
    provision_versions: list[ProvisionVersion] = []
    evidence: list[SourceEvidence] = []
    outcomes: list[dict[str, object]] = []
    failures: list[dict[str, str]] = []
    pending: list[dict[str, str]] = []
    unresolved_sources = 0
    for spec in plan.sources:
        outcome: dict[str, object] = {"source": spec.source, "status": "pending"}
        outcomes.append(outcome)
        try:
            if spec.source.startswith("https://"):
                artifact = _acquire_official(spec.source, storage_root, policy)
            else:
                source = Path(spec.source)
                if not source.is_absolute():
                    source = plan_path.parent / source
                artifact = ingest_local_file(
                    source, storage_root, policy, retrieved_at=plan.created_at
                )
            parsed = parsers[artifact.media_type].parse(_artifact_content(storage_root, artifact))
            if parsed.status != ParseStatus.PARSED:
                outcome.update(status="unsupported", reason=parsed.status.value)
                unresolved_sources += 1
                pending.append({"source": spec.source, "reason": parsed.status.value})
                continue
            document_id = document_identifier(spec.document_type, spec.official_number)
            version_id = document_version_identifier(document_id, artifact.sha256)
            hierarchy = segment_legal_hierarchy(
                parsed,
                document_id=document_id,
                document_version_id=version_id,
                source_artifact_id=artifact.artifact_id,
            )
            if not hierarchy.provision_versions:
                outcome.update(status="unsupported", reason="no recognized provisions")
                unresolved_sources += 1
                pending.append(
                    {
                        "source": spec.source,
                        "reason": "no recognized provisions; manual parsing review required",
                    }
                )
                continue
            document = LegalDocument(
                document_id=document_id,
                title=spec.title,
                document_type=spec.document_type,
                official_number=spec.official_number,
                issuing_authority=spec.issuing_authority,
            )
            version = DocumentVersion(
                document_version_id=version_id,
                document_id=document_id,
                source_artifact_id=artifact.artifact_id,
                version_label=spec.version_label,
                text_sha256=sha256_text(parsed.raw_text),
                promulgated_on=spec.promulgated_on,
                effective_from=spec.effective_from,
                effective_to=spec.effective_to,
                status=spec.status,
            )
            artifacts.append(artifact)
            documents.append(document)
            versions.append(version)
            provisions.extend(hierarchy.provisions)
            provision_versions.extend(hierarchy.provision_versions)
            evidence.append(
                SourceEvidence(source_artifact_id=artifact.artifact_id, text=parsed.raw_text)
            )
            outcome.update(
                status="parsed",
                document_id=document_id,
                document_version_id=version_id,
                source_artifact_id=artifact.artifact_id,
                artifact_sha256=artifact.sha256,
                provision_version_ids=[
                    v.provision_version_id for v in hierarchy.provision_versions
                ],
            )
            pending.extend(
                {"source": spec.source, "reason": warning}
                for warning in hierarchy.warnings + parsed.warnings
            )
        except (OSError, ValueError, KeyError) as exc:
            outcome.update(
                status="failed",
                reason=str(exc),
                required_evidence="Provide a supported readable source and valid metadata; rerun.",
            )
            failures.append({"source": spec.source, "reason": str(exc)})
    result: dict[str, object] = {
        "status": "failed",
        "sources": outcomes,
        "failures": failures,
        "pending_review": pending,
        "processed_documents": len(documents),
        "source_review_ready": False,
    }
    review: OfficialSourceReview | None = None
    if plan.source_review:
        try:
            review = read_source_review(plan_path.parent / plan.source_review)
        except (OSError, ValueError) as exc:
            failures.append({"source": "source_review", "reason": str(exc)})
        if review is not None:
            result["source_review_id"] = review.review_id
            if review.review_date != plan.review_date:
                pending.append({"source": "source_review", "reason": "review date mismatch"})
            if review.decision is not ReviewDecision.APPROVED:
                pending.append({"source": "source_review", "reason": review.decision.value})
    else:
        pending.append({"source": "source_review", "reason": "no official source review supplied"})
    try:
        if not failures and not unresolved_sources:
            bundle = CorpusBundle(
                tuple(artifacts),
                tuple(documents),
                tuple(versions),
                tuple(provisions),
                tuple(provision_versions),
                (),
                tuple(evidence),
            )
            built = build_snapshot(
                bundle,
                output_dir,
                corpus_id=plan.corpus_id,
                created_at=plan.created_at,
                review_date=plan.review_date,
                generator_version="vietlegalcorpus/batch-1.0.0",
                config_sha256=plan.config_sha256,
                target_document_count=plan.target_document_count,
                official_source_review=review,
                artifact_source_root=storage_root,
            )
            result.update(
                status="built",
                snapshot_sha256=built.snapshot_sha256,
                source_review_ready=built.readiness.ready,
                readiness_blockers=list(built.readiness.blockers),
            )
    except (OSError, ValueError) as exc:
        failures.append({"source": "snapshot", "reason": str(exc)})
    _publish_text(
        report_path, json.dumps(result, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    )
    return result
