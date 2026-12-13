"""Covers: Track 4 (migration 099) — REPC representative proof endpoints, NFR06.
Layers: endpoint + service tests, Supabase storage mocked.

Face + IC photos taken at the race-kit counter are sealed with the v2
AES-256-GCM envelope (per-registration HKDF key, own purposes), stored in
repc-proxy-proofs, read back only through the internal view endpoint and
removed by the delete endpoint (check-in rollback).
"""
import json
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from PIL import Image

from apps.documents import services

EVENT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
REG = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
OTHER_REG = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
KEY = {"HTTP_X_INTERNAL_KEY": "test-internal-api-key-12345"}


@pytest.fixture(autouse=True)
def _clear_throttle_cache():
    cache.clear()
    yield
    cache.clear()


def _png(color=(10, 20, 30), w=64, h=48):
    buf = BytesIO()
    Image.new("RGB", (w, h), color=color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def store(monkeypatch):
    sb = MagicMock()
    blobs: dict[str, tuple[str, bytes]] = {}
    buckets: dict[str, MagicMock] = {}

    def bucket_for(name):
        if name not in buckets:
            b = MagicMock()
            b.upload.side_effect = lambda path, file, file_options=None: blobs.__setitem__(path, (name, file))
            b.download.side_effect = lambda path: blobs[path][1]
            b.remove.side_effect = lambda paths: [blobs.pop(p, None) for p in paths]
            buckets[name] = b
        return buckets[name]

    sb.storage.from_.side_effect = bucket_for
    monkeypatch.setattr(services, "get_supabase_client", lambda: sb)
    return blobs


def _upload(**overrides):
    data = {
        "event_id": EVENT,
        "registration_id": REG,
        "face": SimpleUploadedFile("face.png", _png((1, 2, 3))),
        "ic": SimpleUploadedFile("ic.png", _png((4, 5, 6))),
    }
    data.update(overrides)
    data = {k: v for k, v in data.items() if v is not None}
    return Client().post("/ai/documents/repc-proof/encrypt", data=data, **KEY)


def _post_json(url, body):
    return Client().post(url, data=json.dumps(body), content_type="application/json", **KEY)


@pytest.mark.security
class TestRepcProofEncrypt:
    def test_contract_201_and_encrypted_at_rest(self, store):
        r = _upload()
        assert r.status_code == 201, r.content
        body = r.json()
        assert body["status"] == "ok"
        assert body["face_path"].startswith(f"{EVENT}/{REG}/") and body["face_path"].endswith("-face.enc")
        assert body["ic_path"].startswith(f"{EVENT}/{REG}/") and body["ic_path"].endswith("-ic.enc")
        assert body["ic_number_encrypted"] is None
        bucket, blob = store[body["face_path"]]
        assert bucket == "repc-proxy-proofs"
        assert b"PNG" not in blob  # sealed, not the raw image
        assert json.loads(blob)["ver"] == 2

    def test_ic_number_encrypted_when_given(self, store):
        r = _upload(ic_number="010101-14-5123")
        assert r.status_code == 201, r.content
        envelope = r.json()["ic_number_encrypted"]
        assert envelope and "010101" not in envelope
        key = services._derive_key(REG, "repc_ic_number")
        plain = services._unseal(envelope, key, services._user_aad(REG, "repc_ic_number"))
        assert plain == b"010101-14-5123"

    @pytest.mark.parametrize("value", ["12", "010101-18-5123", "010101-14-0000", "abc!@#"])
    def test_bad_ic_number_422(self, store, value):
        assert _upload(ic_number=value).status_code == 422
        assert store == {}

    def test_passport_number_accepted(self, store):
        assert _upload(ic_number="a1234567").status_code == 201

    def test_missing_photo_400(self, store):
        r = _upload(ic=None)
        assert r.status_code == 400
        assert store == {}

    def test_non_uuid_400(self, store):
        assert _upload(registration_id="../etc").status_code == 400
        assert _upload(event_id="nope").status_code == 400

    def test_not_an_image_415(self, store):
        r = _upload(face=SimpleUploadedFile("face.png", b"%PDF-1.4 not an image"))
        assert r.status_code == 415
        assert store == {}

    def test_oversize_photo_413(self, store, monkeypatch):
        monkeypatch.setattr("apps.documents.views.MAX_PROOF_BYTES", 100)
        assert _upload().status_code == 413
        assert store == {}

    def test_no_internal_key_401(self, store):
        r = Client().post("/ai/documents/repc-proof/encrypt", data={"event_id": EVENT})
        assert r.status_code == 401

    def test_second_upload_failure_rolls_back_first(self, store, monkeypatch):
        sb = services.get_supabase_client()
        bucket = sb.storage.from_("repc-proxy-proofs")
        original = bucket.upload.side_effect

        def flaky(path, file, file_options=None):
            if path.endswith("-ic.enc"):
                raise RuntimeError("storage down")
            return original(path, file, file_options)

        bucket.upload.side_effect = flaky
        r = _upload()
        assert r.status_code == 500
        assert store == {}


@pytest.mark.security
class TestRepcProofView:
    def test_round_trip(self, store):
        paths = _upload().json()
        r = _post_json("/ai/documents/repc-proof/view", {"registration_id": REG, "path": paths["ic_path"]})
        assert r.status_code == 200
        assert r["Content-Type"] == "image/png"
        assert r["Cache-Control"] == "no-store"
        assert r.content == _png((4, 5, 6))

    def test_path_of_other_registration_403(self, store):
        paths = _upload().json()
        r = _post_json("/ai/documents/repc-proof/view", {"registration_id": OTHER_REG, "path": paths["face_path"]})
        assert r.status_code == 403

    @pytest.mark.parametrize("path", [
        f"{EVENT}/{REG}/../x-face.enc",
        f"{REG}/1765612345678-face.enc",
        f"{EVENT}/{REG}/1765612345678-face.png",
        f"ic-documents/{REG}/1765612345678.enc",
    ])
    def test_bad_paths_403(self, store, path):
        r = _post_json("/ai/documents/repc-proof/view", {"registration_id": REG, "path": path})
        assert r.status_code == 403

    def test_missing_blob_404(self, store):
        r = _post_json("/ai/documents/repc-proof/view",
                       {"registration_id": REG, "path": f"{EVENT}/{REG}/1765612345678-face.enc"})
        assert r.status_code == 404

    def test_key_separated_from_runner_documents(self, store):
        """A runner IC-document envelope for the same id must not open as a proof."""
        path = f"{EVENT}/{REG}/1765612345678-face.enc"
        doc_key = services._derive_key(REG, "document")
        store[path] = ("repc-proxy-proofs", services._seal(doc_key, b"x", services._user_aad(REG, "document")))
        r = _post_json("/ai/documents/repc-proof/view", {"registration_id": REG, "path": path})
        assert r.status_code == 422

    def test_missing_fields_and_bad_body_400(self):
        assert _post_json("/ai/documents/repc-proof/view", {"registration_id": REG}).status_code == 400
        assert _post_json("/ai/documents/repc-proof/view", [1, 2]).status_code == 400


@pytest.mark.security
class TestRepcProofDelete:
    def test_delete_both(self, store):
        paths = _upload().json()
        r = _post_json("/ai/documents/repc-proof/delete",
                       {"registration_id": REG, "paths": [paths["face_path"], paths["ic_path"]]})
        assert r.status_code == 200
        assert store == {}

    def test_other_registration_403(self, store):
        paths = _upload().json()
        r = _post_json("/ai/documents/repc-proof/delete", {"registration_id": OTHER_REG, "paths": [paths["face_path"]]})
        assert r.status_code == 403
        assert len(store) == 2

    @pytest.mark.parametrize("paths", [[], "x", ["a", "b", "c"]])
    def test_bad_paths_400(self, store, paths):
        assert _post_json("/ai/documents/repc-proof/delete", {"registration_id": REG, "paths": paths}).status_code == 400

    def test_storage_failure_502(self, store, monkeypatch):
        def boom(paths):
            raise RuntimeError("down")
        monkeypatch.setattr(services, "delete_repc_proofs", boom)
        monkeypatch.setattr("apps.documents.views.delete_repc_proofs", boom)
        r = _post_json("/ai/documents/repc-proof/delete",
                       {"registration_id": REG, "paths": [f"{EVENT}/{REG}/1765612345678-face.enc"]})
        assert r.status_code == 502


@pytest.mark.security
class TestRepcProofThrottle:
    def test_upload_budget_is_per_event(self, store, monkeypatch, settings):
        rates = dict(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"], repc_proof_upload="2/hour")
        monkeypatch.setattr("rest_framework.throttling.SimpleRateThrottle.THROTTLE_RATES", rates)
        assert _upload().status_code == 201
        assert _upload().status_code == 201
        assert _upload().status_code == 429
        other_event = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        assert _upload(event_id=other_event).status_code == 201
