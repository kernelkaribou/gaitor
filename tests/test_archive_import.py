"""Import real files in place, preserve provenance, and avoid destructive reimports."""
import hashlib
import json

import pytest

from backend import config
from backend.services import archive_import, metadata
from backend.services.library import update_model_metadata


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_PATH", tmp_path)
    for name, relative in {"METADATA_DIR": ".gaitor", "MODELS_DIR": ".gaitor/models",
                           "THUMBNAILS_DIR": ".gaitor/thumbnails", "INDEX_FILE": ".gaitor/index.json",
                           "CONFIG_FILE": ".gaitor/config.json", "CATEGORIES_FILE": ".gaitor/categories.json"}.items():
        monkeypatch.setattr(metadata, name, tmp_path / relative)
    entry = tmp_path / "library/lora/example/v1"
    entry.mkdir(parents=True)
    (entry / "model.safetensors").write_bytes(b"weights")
    (entry / "README.md").write_text("Original author guidance")
    manifest = {"schema_version": 2, "id": "lora/example/v1", "kind": "lora", "name": "Example",
                "source": {"host": "huggingface", "repo": "org/repo", "commit": "a" * 40},
                "usage": {"activation": {"trigger_words": ["exact trigger"]}},
                "license": {"id": "MIT"}, "files": [
                    {"path": "model.safetensors", "role": "weights", "size": 7, "sha256": hashlib.sha256(b"weights").hexdigest()},
                    {"path": "README.md", "role": "model-card"}]}
    path = entry / "archive.json"
    path.write_text(json.dumps(manifest))
    return path, manifest


def test_preview_does_not_write_metadata(archive):
    result = archive_import.import_archive_manifests()
    assert result["imported"] == 1
    assert not metadata.METADATA_DIR.exists()


def test_import_preserves_files_metadata_and_personal_edits(archive):
    path, manifest = archive
    before = path.read_bytes()
    result = archive_import.import_archive_manifests(False)
    assert result["errors"] == []
    model = metadata.load_all_models()[0]
    assert model.category == "loras"
    assert model.archive_snapshot == manifest
    assert model.source.commit == "a" * 40
    assert "exact trigger" in model.description
    assert "Original author guidance" in model.description
    assert (config.LIBRARY_PATH / model.relative_path).read_bytes() == b"weights"
    update_model_metadata(model.id, {"name": "Personal name"})
    assert archive_import.import_archive_manifests(False)["skipped"] == 1
    assert metadata.load_model(model.id).name == "Personal name"
    assert path.read_bytes() == before


@pytest.mark.parametrize("unsafe", ["../../../../../outside.gguf", "/etc/passwd"])
def test_rejects_payload_escape(archive, unsafe):
    path, manifest = archive
    manifest["files"][0]["path"] = unsafe
    path.write_text(json.dumps(manifest))
    result = archive_import.import_archive_manifests(False)
    assert len(result["errors"]) == 1
    assert metadata.load_all_models() == []


def test_missing_payload_is_reported_without_partial_import(archive):
    path, _ = archive
    (path.parent / "model.safetensors").unlink()
    result = archive_import.import_archive_manifests(False)
    assert len(result["errors"]) == 1
    assert metadata.load_all_models() == []


def test_archive_import_api_defaults_to_preview(archive, client):
    metadata.initialize_library()
    result = client.post("/api/library/import-archive", json={})
    assert result.status_code == 200
    assert result.json()["dry_run"] is True
    assert metadata.load_all_models() == []
    assert client.post("/api/library/import-archive", json={"dry_run": False}).json()["imported"] == 1


def test_supporting_download_is_manifest_scoped(archive, client):
    archive_import.import_archive_manifests(False)
    model = metadata.load_all_models()[0]
    url = f"/api/models/{model.id}/archive-files/"
    response = client.get(url + "README.md")
    assert response.status_code == 200
    assert response.text == "Original author guidance"
    assert response.headers["content-disposition"].startswith("attachment")
    assert client.get(url + "archive.json").status_code == 404
    outside = archive[0].parent / "unlisted.txt"
    outside.write_text("not part of this model")
    assert client.get(url + "unlisted.txt").status_code == 404
