from __future__ import annotations

import json
from pathlib import Path

import pytest

from vietlegalcorpus.batch import _acquire_official, _artifact_content, run_batch
from vietlegalcorpus.ingestion import IngestionPolicy, ingest_local_file
from vietlegalcorpus.schemas import RetrievalMethod, SourceArtifact
from vietlegalcorpus.snapshot import validate_snapshot


def test_batch_builds_unreviewed_synthetic_source_and_reports_pending(tmp_path: Path) -> None:
    (tmp_path / "sample.txt").write_text("Điều 1. Quy định thử nghiệm\n", encoding="utf-8")
    plan = {
        "corpus_id": "corpus:synthetic-batch",
        "created_at": "2026-08-24T12:00:00Z",
        "review_date": "2026-08-24",
        "config_sha256": "a" * 64,
        "sources": [
            {
                "source": "sample.txt",
                "title": "Synthetic test only",
                "document_type": "law",
                "official_number": "SYNTHETIC/1",
                "effective_from": "2020-01-01",
                "status": "unknown",
            }
        ],
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    snapshot = tmp_path / "snapshot"
    result = run_batch(path, snapshot, tmp_path / "report.json")
    assert result["status"] == "built"
    assert result["source_review_ready"] is False
    assert {"source": "source_review", "reason": "no official source review supplied"} in (
        result["pending_review"]
    )
    assert validate_snapshot(snapshot).snapshot_sha256 == result["snapshot_sha256"]


def test_batch_reports_missing_source_without_publishing_snapshot(tmp_path: Path) -> None:
    plan = {
        "corpus_id": "corpus:synthetic-batch",
        "created_at": "2026-08-24T12:00:00Z",
        "review_date": "2026-08-24",
        "config_sha256": "a" * 64,
        "sources": [
            {
                "source": "missing.txt",
                "title": "Synthetic",
                "document_type": "law",
                "official_number": "SYNTHETIC/1",
            }
        ],
    }
    (tmp_path / "good.txt").write_text("\u0110i\u1ec1u 1. One\n", encoding="utf-8")
    plan["sources"].append(
        {
            "source": "good.txt",
            "title": "Synthetic second",
            "document_type": "law",
            "official_number": "SYNTHETIC/2",
        }
    )
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    result = run_batch(path, tmp_path / "snapshot", tmp_path / "report.json")
    assert result["status"] == "failed" and result["failures"]
    assert not (tmp_path / "snapshot").exists()

    assert result["processed_documents"] == 1
    (tmp_path / "missing.txt").write_text("\u0110i\u1ec1u 1. Two\n", encoding="utf-8")
    retried = run_batch(path, tmp_path / "snapshot", tmp_path / "report.json")
    assert retried["status"] == "built"
    assert retried["processed_documents"] == 2
    assert not list(tmp_path.glob(".vlc-batch-*"))


def test_retry_uses_verified_official_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.txt"
    source.write_bytes(b"synthetic fixture")
    storage = tmp_path / "storage"
    policy = IngestionPolicy(frozenset({"vbpl.vn"}), frozenset({"text/plain"}))
    url = "https://vbpl.vn/synthetic-fixture"
    calls = 0

    def mock_download(locator: str, root: Path, rules: IngestionPolicy) -> SourceArtifact:
        nonlocal calls
        calls += 1
        artifact = ingest_local_file(source, root, rules)
        return artifact.model_copy(
            update={
                "source_locator": locator,
                "retrieval_method": RetrievalMethod.OFFICIAL_HTTP,
                "http_status": 200,
            }
        )

    monkeypatch.setattr("vietlegalcorpus.batch.ingest_official_url", mock_download)
    first = _acquire_official(url, storage, policy)
    assert first == _acquire_official(url, storage, policy)
    assert calls == 1
    assert _artifact_content(storage, first) == b"synthetic fixture"
    (storage / first.storage_path).write_bytes(b"m" * first.byte_length)
    with pytest.raises(ValueError, match="checksum"):
        _artifact_content(storage, first)


def test_mixed_plan_retry_preserves_publication(tmp_path: Path) -> None:
    import pytest

    (tmp_path / "good.txt").write_text("Điều 1. Thử nghiệm\n", encoding="utf-8")
    (tmp_path / "bad.xyz").write_bytes(b"unsupported")
    spec = {"title": "Synthetic", "document_type": "law", "official_number": "TEST/1"}
    plan = {
        "corpus_id": "corpus:synthetic",
        "created_at": "2026-08-24T12:00:00Z",
        "review_date": "2026-08-24",
        "config_sha256": "a" * 64,
        "sources": [{**spec, "source": name} for name in ("good.txt", "missing.txt", "bad.xyz")],
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    output = tmp_path / "snapshot"
    for _ in range(2):
        result = run_batch(path, output, tmp_path / "report.json")
        assert result["status"] == "failed"
        assert not output.exists()
        assert [s["status"] for s in result["sources"]] == ["parsed", "failed", "failed"]
        assert result["sources"][0]["provision_version_ids"]
    plan["sources"] = plan["sources"][:1]
    path.write_text(json.dumps(plan), encoding="utf-8")
    built = run_batch(path, output, tmp_path / "report.json")
    assert built["status"] == "built"
    original = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    assert run_batch(path, output, tmp_path / "report.json")["status"] == "failed"
    assert original == {
        p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()
    }
    again = run_batch(path, tmp_path / "snapshot2", tmp_path / "report.json")
    assert again["snapshot_sha256"] == built["snapshot_sha256"]
    with pytest.raises(ValueError, match="separate"):
        run_batch(path, output, output / "report.json")
