"""Deterministic CorpusSnapshot v1 construction, validation, and readiness reporting."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel

from vietlegalcorpus.identity import sha256_bytes, sha256_file
from vietlegalcorpus.quality import CorpusBundle, QualityReport, evaluate_bundle, read_bundle
from vietlegalcorpus.schemas import (
    CorpusManifest,
    DocumentVersion,
    LegalDocument,
    ManifestEntry,
    Provision,
    ProvisionVersion,
    RecordType,
    RelationEdge,
    SourceArtifact,
)
from vietlegalcorpus.source_review import OfficialSourceReview, review_covers_bundle


class SnapshotError(ValueError):
    """A snapshot cannot be built or fails integrity validation."""


@dataclass(frozen=True, slots=True)
class G1Readiness:
    """Technical readiness separated from external official-source review."""

    ready: bool
    technical_checks_passed: bool
    document_count: int
    target_document_count: int
    experiment_target_document_count: int
    experiment_scale_complete: bool
    quality_error_count: int
    quality_warning_count: int
    blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SnapshotBuild:
    manifest: CorpusManifest
    snapshot_sha256: str
    readiness: G1Readiness


@dataclass(frozen=True, slots=True)
class SnapshotValidation:
    manifest: CorpusManifest
    snapshot_sha256: str
    readiness: G1Readiness


_RECORDS: tuple[tuple[str, str, RecordType, str], ...] = (
    ("source_artifacts", "source_artifacts.jsonl", RecordType.SOURCE_ARTIFACT, "artifact_id"),
    ("documents", "legal_documents.jsonl", RecordType.LEGAL_DOCUMENT, "document_id"),
    (
        "document_versions",
        "document_versions.jsonl",
        RecordType.DOCUMENT_VERSION,
        "document_version_id",
    ),
    ("provisions", "provisions.jsonl", RecordType.PROVISION, "provision_id"),
    (
        "provision_versions",
        "provision_versions.jsonl",
        RecordType.PROVISION_VERSION,
        "provision_version_id",
    ),
    ("relation_edges", "relation_edges.jsonl", RecordType.RELATION_EDGE, "relation_id"),
)

_MODELS: dict[RecordType, type[BaseModel]] = {
    RecordType.SOURCE_ARTIFACT: SourceArtifact,
    RecordType.LEGAL_DOCUMENT: LegalDocument,
    RecordType.DOCUMENT_VERSION: DocumentVersion,
    RecordType.PROVISION: Provision,
    RecordType.PROVISION_VERSION: ProvisionVersion,
    RecordType.RELATION_EDGE: RelationEdge,
}


def _snapshot_path(root: Path, relative_path: str) -> Path:
    path = root.joinpath(*Path(relative_path).parts)
    if not path.resolve().is_relative_to(root.resolve()):
        raise SnapshotError(f"snapshot path escapes root: {relative_path}")
    if any(parent.is_symlink() for parent in (path, *path.parents) if parent != root.parent):
        raise SnapshotError(f"snapshot paths must not use symlinks: {relative_path}")
    return path


def _validate_record_files(manifest: CorpusManifest, record_files: dict[str, bytes]) -> None:
    entries = {entry.relative_path: entry for entry in manifest.entries}
    for _field, filename, record_type, identifier in _RECORDS:
        relative_path = f"records/{filename}"
        entry = entries.get(relative_path)
        if entry is None or entry.record_type != record_type:
            raise SnapshotError(f"missing or mistyped record inventory: {relative_path}")
        identifiers: list[str] = []
        for number, line in enumerate(record_files[filename].splitlines(), 1):
            try:
                record = _MODELS[record_type].model_validate_json(line)
            except ValueError as exc:
                raise SnapshotError(f"{relative_path}:{number}: invalid record") from exc
            identifiers.append(getattr(record, identifier))
        if identifiers != sorted(set(identifiers)):
            raise SnapshotError(f"records must have sorted unique IDs: {relative_path}")


def build_snapshot(
    bundle: CorpusBundle,
    output_dir: Path,
    *,
    corpus_id: str,
    created_at: datetime,
    review_date: date,
    generator_version: str,
    config_sha256: str,
    target_document_count: int = 5,
    official_source_review: OfficialSourceReview | None = None,
    artifact_source_root: Path | None = None,
) -> SnapshotBuild:
    """Build a byte-reproducible snapshot without overwriting an existing build."""
    if output_dir.is_symlink() or (
        output_dir.exists() and (not output_dir.is_dir() or any(output_dir.iterdir()))
    ):
        raise SnapshotError("snapshot output directory must be empty")
    try:
        output_dir.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".vlc-snapshot-", dir=output_dir.parent) as temporary:
            staged = Path(temporary) / "snapshot"
            result = _build_snapshot(
                bundle,
                staged,
                corpus_id=corpus_id,
                created_at=created_at,
                review_date=review_date,
                generator_version=generator_version,
                config_sha256=config_sha256,
                target_document_count=target_document_count,
                official_source_review=official_source_review,
                artifact_source_root=artifact_source_root,
            )
            validate_snapshot(staged)
            if output_dir.exists():
                output_dir.rmdir()  # Fails safely if another writer populated the directory.
            staged.rename(output_dir)
            return result
    except (OSError, ValueError) as exc:
        if isinstance(exc, SnapshotError):
            raise
        raise SnapshotError(f"snapshot build failed: {exc}") from exc


def _build_snapshot(
    bundle: CorpusBundle,
    output_dir: Path,
    *,
    corpus_id: str,
    created_at: datetime,
    review_date: date,
    generator_version: str,
    config_sha256: str,
    target_document_count: int,
    official_source_review: OfficialSourceReview | None,
    artifact_source_root: Path | None,
) -> SnapshotBuild:
    if target_document_count < 1:
        raise SnapshotError("target_document_count must be positive")
    if output_dir.exists() and any(output_dir.iterdir()):
        raise SnapshotError("snapshot output directory must be empty")
    output_dir.mkdir(parents=True, exist_ok=True)
    records_dir = output_dir / "records"
    records_dir.mkdir()

    quality = evaluate_bundle(bundle)
    if not quality.passed:
        raise SnapshotError("corpus quality errors must be resolved before snapshot construction")

    entries: list[ManifestEntry] = []
    for field_name, file_name, record_type, identifier_field in _RECORDS:
        records = getattr(bundle, field_name)
        path = records_dir / file_name
        _write_jsonl(records, path, identifier_field)
        entries.append(
            ManifestEntry(
                record_type=record_type,
                relative_path=path.relative_to(output_dir).as_posix(),
                sha256=sha256_file(path),
                record_count=len(records),
            )
        )

    evidence = {item.source_artifact_id: item.text for item in bundle.source_evidence}
    for artifact in sorted(bundle.source_artifacts, key=lambda item: item.artifact_id):
        if artifact.storage_path.split("/")[0] in {
            "records",
            "manifest.json",
            "snapshot.sha256",
            "g1_readiness.json",
            "source_review.json",
        }:
            raise SnapshotError(f"source artifact uses reserved path: {artifact.storage_path}")
        destination = _snapshot_path(output_dir, artifact.storage_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if artifact_source_root is not None:
            content = _snapshot_path(artifact_source_root, artifact.storage_path).read_bytes()
        else:
            text = evidence.get(artifact.artifact_id)
            if text is None:
                raise SnapshotError(f"source bytes unavailable for {artifact.artifact_id}")
            content = text.encode("utf-8")
        if sha256_bytes(content) != artifact.sha256:
            raise SnapshotError(f"source bytes disagree with {artifact.artifact_id}")
        if len(content) != artifact.byte_length:
            raise SnapshotError(f"source byte length disagrees with {artifact.artifact_id}")
        destination.write_bytes(content)
        entries.append(
            ManifestEntry(
                record_type=RecordType.SOURCE_ARTIFACT,
                relative_path=destination.relative_to(output_dir).as_posix(),
                sha256=artifact.sha256,
                record_count=1,
            )
        )

    evidence_path = records_dir / "source_evidence.jsonl"
    _write_jsonl(bundle.source_evidence, evidence_path, "source_artifact_id")
    review_path = output_dir / "source_review.json"
    if official_source_review is not None:
        review_path.write_bytes(_model_json_bytes(official_source_review))
    readiness = _readiness(
        bundle,
        quality,
        target_document_count=target_document_count,
        review_date=review_date,
        official_source_review=official_source_review,
    )
    readiness_path = output_dir / "g1_readiness.json"
    readiness_path.write_text(
        json.dumps(asdict(readiness), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    manifest = CorpusManifest(
        corpus_id=corpus_id,
        created_at=created_at,
        review_date=review_date,
        generator_version=generator_version,
        config_sha256=config_sha256,
        source_evidence_sha256=sha256_file(evidence_path),
        source_review_sha256=sha256_file(review_path) if official_source_review else None,
        readiness_sha256=sha256_file(readiness_path),
        entries=tuple(sorted(entries, key=lambda item: item.relative_path)),
    )
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_bytes(_model_json_bytes(manifest))
    snapshot_sha256 = sha256_file(manifest_path)
    (output_dir / "snapshot.sha256").write_text(
        f"{snapshot_sha256}\n", encoding="ascii", newline="\n"
    )

    return SnapshotBuild(manifest, snapshot_sha256, readiness)


def validate_snapshot(
    snapshot_dir: Path,
    *,
    expected_sha256: str | None = None,
) -> SnapshotValidation:
    """Validate integrity, optionally pinning the manifest to a trusted external digest."""
    try:
        if expected_sha256 is not None:
            if re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
                raise SnapshotError("expected_sha256 must be 64 lowercase hexadecimal characters")
        return _validate_snapshot(snapshot_dir, expected_sha256)
    except (OSError, ValueError) as exc:
        if isinstance(exc, SnapshotError):
            raise
        raise SnapshotError(f"snapshot validation failed: {exc}") from exc


def _validate_snapshot(snapshot_dir: Path, expected_sha256: str | None) -> SnapshotValidation:
    """Validate manifest schema, ordering, counts, file hashes, and snapshot hash."""
    try:
        manifest_bytes = _snapshot_path(snapshot_dir, "manifest.json").read_bytes()
    except OSError as exc:
        raise SnapshotError("manifest is missing or invalid") from exc
    snapshot_sha256 = sha256_bytes(manifest_bytes)
    if expected_sha256 is not None and snapshot_sha256 != expected_sha256:
        raise SnapshotError("snapshot does not match the expected SHA-256")
    try:
        manifest = CorpusManifest.model_validate_json(manifest_bytes)
    except ValueError as exc:
        raise SnapshotError("manifest is missing or invalid") from exc
    paths = [entry.relative_path for entry in manifest.entries]
    if paths != sorted(paths):
        raise SnapshotError("manifest entries are not sorted")
    record_files: dict[str, bytes] = {}
    for entry in manifest.entries:
        path = _snapshot_path(snapshot_dir, entry.relative_path)
        if not path.is_file():
            raise SnapshotError(f"manifest file is missing: {entry.relative_path}")
        if entry.relative_path.startswith("records/"):
            data = path.read_bytes()
            record_files[entry.relative_path.removeprefix("records/")] = data
            digest = sha256_bytes(data)
            count = sum(bool(line.strip()) for line in data.splitlines())
        else:
            digest = sha256_file(path)
            count = 1
        if digest != entry.sha256:
            raise SnapshotError(f"checksum mismatch: {entry.relative_path}")
        if count != entry.record_count:
            raise SnapshotError(f"record count mismatch: {entry.relative_path}")

    _validate_record_files(manifest, record_files)
    evidence_path = _snapshot_path(snapshot_dir, "records/source_evidence.jsonl")
    if manifest.source_evidence_sha256 is None:
        raise SnapshotError("snapshot lacks source evidence integrity metadata; rebuild it")
    evidence_bytes = evidence_path.read_bytes() if evidence_path.is_file() else None
    if evidence_bytes is None or sha256_bytes(evidence_bytes) != manifest.source_evidence_sha256:
        raise SnapshotError("source evidence checksum mismatch")
    record_files["source_evidence.jsonl"] = evidence_bytes
    try:
        bundle = read_bundle(snapshot_dir / "records", verified_files=record_files)
    except (OSError, ValueError) as exc:
        raise SnapshotError("snapshot corpus records are invalid") from exc
    quality = evaluate_bundle(bundle)
    if not quality.passed:
        raise SnapshotError(f"snapshot corpus quality failed: {quality.error_count} errors")
    artifacts = {artifact.storage_path: artifact for artifact in bundle.source_artifacts}
    expected_record_paths = {f"records/{filename}" for _, filename, _, _ in _RECORDS}
    for entry in manifest.entries:
        if entry.relative_path in expected_record_paths:
            continue
        artifact = artifacts.get(entry.relative_path)
        if (
            artifact is None
            or entry.record_type != RecordType.SOURCE_ARTIFACT
            or entry.sha256 != artifact.sha256
            or _snapshot_path(snapshot_dir, entry.relative_path).stat().st_size
            != artifact.byte_length
        ):
            raise SnapshotError(f"source artifact inventory mismatch: {entry.relative_path}")
    if not set(artifacts).issubset(paths):
        raise SnapshotError("source artifact files are missing from the manifest")

    review = None
    if manifest.source_review_sha256 is not None:
        review_path = _snapshot_path(snapshot_dir, "source_review.json")
        review_bytes = review_path.read_bytes() if review_path.is_file() else None
        if review_bytes is None or sha256_bytes(review_bytes) != manifest.source_review_sha256:
            raise SnapshotError("source review checksum mismatch")
        try:
            review = OfficialSourceReview.model_validate_json(review_bytes)
        except (OSError, ValueError) as exc:
            raise SnapshotError("source review record is invalid") from exc
    readiness_path = _snapshot_path(snapshot_dir, "g1_readiness.json")
    readiness_bytes = readiness_path.read_bytes() if readiness_path.is_file() else None
    if readiness_bytes is None or sha256_bytes(readiness_bytes) != manifest.readiness_sha256:
        raise SnapshotError("readiness checksum missing or mismatched; rebuild legacy snapshots")
    try:
        reported = json.loads(readiness_bytes)
        target = reported["target_document_count"]
        if type(target) is not int or target < 1:
            raise ValueError("target_document_count must be a positive integer")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SnapshotError("readiness report is invalid") from exc
    readiness = _readiness(
        bundle,
        quality,
        target_document_count=target,
        review_date=manifest.review_date,
        official_source_review=review,
    )
    expected_report = json.loads(json.dumps(asdict(readiness)))
    if json.dumps(reported, sort_keys=True) != json.dumps(expected_report, sort_keys=True):
        raise SnapshotError("readiness report disagrees with corpus and source review")

    expected_files = set(paths).union(
        {
            "manifest.json",
            "snapshot.sha256",
            "g1_readiness.json",
            "records/source_evidence.jsonl",
        }
    )
    if manifest.source_review_sha256 is not None:
        expected_files.add("source_review.json")
    actual_files = {
        path.relative_to(snapshot_dir).as_posix()
        for path in snapshot_dir.rglob("*")
        if path.is_file()
    }
    if actual_files != expected_files:
        raise SnapshotError("snapshot contains missing or unlisted files")
    recorded_hash = (
        _snapshot_path(snapshot_dir, "snapshot.sha256").read_text(encoding="ascii").strip()
    )
    if recorded_hash != snapshot_sha256:
        raise SnapshotError("snapshot hash does not match the manifest")
    return SnapshotValidation(manifest, snapshot_sha256, readiness)


def _write_jsonl(records: tuple[object, ...], path: Path, identifier_field: str) -> None:
    ordered = sorted(records, key=lambda item: getattr(item, identifier_field))
    lines = [
        json.dumps(
            record.model_dump(mode="json"),  # type: ignore[attr-defined]
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        for record in ordered
    ]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")


def _model_json_bytes(model: BaseModel) -> bytes:
    serialized = json.dumps(
        model.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"{serialized}\n".encode()


def _readiness(
    bundle: CorpusBundle,
    quality: QualityReport,
    *,
    target_document_count: int,
    review_date: date,
    official_source_review: OfficialSourceReview | None,
) -> G1Readiness:
    official_source_review_complete = review_covers_bundle(
        bundle, official_source_review, review_date=review_date
    )
    technical = (
        quality.error_count == 0
        and quality.warning_count == 0
        and len(bundle.documents) >= target_document_count
    )
    blockers: list[str] = []
    if not technical:
        blockers.append("technical corpus checks are incomplete")
    if not official_source_review_complete:
        blockers.append("official source review is incomplete")
    return G1Readiness(
        ready=technical and official_source_review_complete,
        technical_checks_passed=technical,
        document_count=len(bundle.documents),
        target_document_count=target_document_count,
        experiment_target_document_count=100,
        experiment_scale_complete=len(bundle.documents) >= 100,
        quality_error_count=quality.error_count,
        quality_warning_count=quality.warning_count,
        blockers=tuple(blockers),
    )
