"""
Document Encryption Service

AES-256-GCM encrypt/decrypt for IC/passport images.
In-memory OCR validation runs before any bytes touch storage.
If validation fails, the file is rejected without a storage footprint.

Format v2 (Migration note: accepted as irreversible by the audit review):
v1 blobs were uploaded with iv/tag held only in the HTTP response, never
persisted — every v1 blob is unrecoverable. v2 is self-describing:
    {"ver":2,"iv":<b64>,"ct":<b64>,"tag":<b64>}   (JSON, uploaded as-is)
Keys are HKDF-derived per user, and the AEAD associates the user id as
AAD, so ciphertext cannot be transplanted across profiles.
"""

import base64
import io
import json
import logging
import os
import posixpath
import re
import threading
import time
from datetime import UTC, datetime

import cv2
import numpy as np

# Threads=1 for this process' other lib backends (ONNX Runtime sessions set
# their own intra-op thread counts; this only trims NumPy/OpenBLAS noise).
os.environ.setdefault("OMP_NUM_THREADS", "1")

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from PIL import Image  # module unwarped: header peek only, no full decode

from pelikat.supabase import get_sb as get_supabase_client

from .mrz import parse_td3, passport_number_valid
from .nric import extract_nric_from_text, validate_nric

logger = logging.getLogger(__name__)

BUCKET = "ic-documents"

MAX_UPLOAD_BYTES = 10 * 1024 * 1024      # mirrors frontend "Max 10MB"
MAX_IMAGE_DIMENSION = 8000               # px per side
MAX_IMAGE_PIXELS = 24_000_000            # ≤ 24MP

_KEYWORDS = [
    r"KAD PENGENALAN", r"IDENTITY CARD", r"WARGA NEGARA",
    r"PASSPORT", r"MALAYSIA", r"JABATAN PENDAFTARAN", r"IMMIGRATION",
]

_ocr = None
# All init/ocr access goes through one lock: RapidOCR sessions share the
# single global ONNX Runtime arena and concurrent full-page calls were a
# suspected failure source under the old Paddle path as well.
_ocr_lock = threading.Lock()


def _build_ocr():
    # One shared loader (apps/ai_photos.reader.RapidOcrEngine) builds the
    # RapidOCR engine built from the same bundled PP-OCRv5 mobile models
    # documents keeps its own instance to preserve the rebuild-on-crash
    # singleton semantics below.
    from apps.ai_photos.reader import RapidOcrEngine

    return RapidOcrEngine(
        settings.AI_PHOTOS_OCR_DET_MODEL,
        settings.AI_PHOTOS_OCR_REC_MODEL,
        settings.AI_PHOTOS_OCR_REC_KEYS,
    )


def _get_ocr():
    global _ocr
    if _ocr is None:
        _ocr = _build_ocr()
    return _ocr


def run_ocr(image):
    """Run one ocr pass under the class lock. If the engine throws
    mid-run (e.g. ONNX Runtime error), drop the stale singleton, rebuild
    once, and retry a single time inside this request.
    A retry failure propagates to the caller's graceful-degrade path."""
    global _ocr
    with _ocr_lock:
        try:
            return _get_ocr().ocr(image)
        except Exception:
            logger.exception("ocr engine call failed — reinitializing predictor once")
            _ocr = None
            return _get_ocr().ocr(image)


# ── v2 envelope: per-user HKDF key + user-bound AAD ──────────────────


def _derive_key(user_id: str, purpose: str) -> bytes:
    """HKDF per user. `purpose` separates document blobs from IC-string
    values so the two ciphertext families cannot be mixed."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=f"pelikat-ic-{purpose}-v2:{user_id}".encode(),
    )
    return hkdf.derive(bytes.fromhex(settings.DOCUMENT_ENCRYPTION_KEY))


def _user_aad(user_id: str, purpose: str) -> bytes:
    return f"pelikat-ic-{purpose}-v2:{user_id}".encode()


def _seal(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    """AES-256-GCM → self-describing v2 envelope (JSON bytes)."""
    nonce = os.urandom(12)
    ct_with_tag = AESGCM(key).encrypt(nonce, plaintext, aad)
    return json.dumps({
        "ver": 2,
        "iv": base64.b64encode(nonce).decode(),
        "ct": base64.b64encode(ct_with_tag[:-16]).decode(),
        "tag": base64.b64encode(ct_with_tag[-16:]).decode(),
    }, separators=(",", ":")).encode()


def _unseal(envelope: bytes | str, key: bytes, aad: bytes) -> bytes:
    """Verify + decrypt a v2 envelope. Legacy v1 (no persisted iv/tag)
    is documented-unrecoverable and rejected explicitly."""
    try:
        env = json.loads(envelope)
    except (ValueError, TypeError):
        raise ValueError("invalid envelope")
    if not isinstance(env, dict) or env.get("ver") != 2:
        # v1 ciphertext was stored without iv/tag — plaintext is lost
        # by design (audit decision). Callers surface this verbatim.
        raise ValueError("legacy_unrecoverable")
    try:
        ciphertext = base64.b64decode(env["ct"]) + base64.b64decode(env["tag"])
        return AESGCM(key).decrypt(base64.b64decode(env["iv"]), ciphertext, aad)
    except (ValueError, TypeError, KeyError, InvalidTag):
        raise ValueError("decryption failed: wrong key or tampered ciphertext")


def _encrypt_ic_number(ic_number: str, user_id: str) -> str:
    """Encrypt an IC/passport string: per-user HKDF key + user-bound AAD
    (same scheme as document blobs), returned as the v2 envelope JSON."""
    key = _derive_key(user_id, "ic_number")
    return _seal(key, ic_number.encode("utf-8"), _user_aad(user_id, "ic_number"))\
        .decode()


def encrypt_bank_account(account_no: str, organizer_id: str) -> str:
    """Encrypt an organizer payout bank account number using the v2 AES-256-GCM
    envelope keyed per organizer_id."""
    key = _derive_key(organizer_id, "bank_account")
    return _seal(key, account_no.encode("utf-8"), _user_aad(organizer_id, "bank_account"))\
        .decode()


def decrypt_bank_account(envelope: str, organizer_id: str) -> str:
    """Decrypt a v2-encrypted organizer payout bank account number."""
    return _unseal(
        envelope,
        _derive_key(organizer_id, "bank_account"),
        _user_aad(organizer_id, "bank_account"),
    ).decode("utf-8")


# ── upload guardrails (pure helpers, no OCR) ─────────────────────────


def sniff_image_mime(data: bytes) -> str | None:
    """Magic-byte sniff restricted to the accepted photo formats."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def assert_image_dimensions(data: bytes) -> None:
    """PIL header peek (no full decode): cap per-side ≤ 8000 and total
    pixels ≤ 24MP. Raises ValueError to be mapped to HTTP 413."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
    except Image.DecompressionBombError as exc:
        # Re-raise as our contract error (→ HTTP 413). Never "return" here:
        # a returned bomb then reaches cv2.imdecode, which allocates the
        # decompressed buffer before any pixel-cap check sees it.
        logger.warning("decompression bomb rejected: %s", exc)
        raise ValueError(
            "Image is too large. Please upload a photo of at most 24 megapixels."
        ) from exc
    except (Image.UnidentifiedImageError, OSError, SyntaxError) as exc:
        # Truncated/corrupt images that pass the magic-byte sniff still fail
        # Pillow's header parse. Map to our contract error (→ HTTP 4xx),
        # never let the OS-level error escape as an HTTP 500.
        logger.warning("undecodable image rejected: %s", exc)
        raise ValueError(
            "Could not decode the uploaded image. Please upload a valid photo."
        ) from exc
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise ValueError(
            "Image is too large. Please upload a photo of at most 8000×8000 pixels.")
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError(
            "Image is too large. Please upload a photo of at most 24 megapixels.")


# ── OCR pipeline ─────────────────────────────────────────────────────


def _iter_ocr_lines(ocr_result):
    """Parse engine page dicts ("rec_texts"/"rec_scores" — consumption
    shape preserved from the PaddleOCR 3.x runtime)."""
    if not ocr_result:
        return
    for page in ocr_result:
        if isinstance(page, dict):
            texts = page.get("rec_texts") or []
            scores = page.get("rec_scores") or []
            for text, score in zip(texts, scores):
                yield str(text), float(score)
            continue
        for line in page or []:
            if len(line) < 2 or len(line[1]) < 2:
                continue
            yield str(line[1][0]), float(line[1][1])


def validate_document(file_bytes: bytes, *, dob: str | None = None,
                      gender: str | None = None) -> dict:
    """
    In-memory OCR validation. Returns::

      {"is_valid": False, "reason": "..."}            — outright rejection
      {"is_valid": True, "needs_review": False}       — fully valid
      {"is_valid": True, "needs_review": True,
       "warnings": [...]}                             — accepted, flags attached

    Result extras: "nric" (canonical NRIC or None) is filled when a
    valid NRIC is detected; "passport_number" when a well-formed MRZ
    is present (MRZ is authoritative for passports and its check digits
    MUST pass, otherwise the upload is a hard reject).
    """
    nparr = np.frombuffer(file_bytes, np.uint8)
    image = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    if image is None:
        return {
            "is_valid": False,
            "needs_review": False,
            "reason": "Could not decode the uploaded image. Please upload a valid photo.",
        }
    try:
        results = run_ocr(image)
    except Exception:
        # Engine failure that survived the controlled re-init
        # retry. Never propagate as a 500: the blob is accepted and
        # stored encrypted as usual, flagged for manual review. Deciding
        # note (PDPA/audit): the runner uploaded the image; holding the
        # AEAD-encrypted blob with needs_review=true is acceptable.
        logger.exception("OCR unavailable — degrading to manual review")
        return {"is_valid": True, "needs_review": True,
                "warnings": ["ocr_failed"], "nric": None}

    texts: list[str] = []
    confidences: list[float] = []
    for text, confidence in _iter_ocr_lines(results):
        texts.append(text)
        confidences.append(confidence)

    if not texts:
        return {
            "is_valid": False,
            "needs_review": False,
            "reason": "No text detected. Please upload a clear photo of your IC or Passport.",
        }

    all_text = " ".join(texts).strip()

    if len(all_text) < 10:
        return {
            "is_valid": False,
            "needs_review": False,
            "reason": "Not enough text found. The image may be too blurry or cropped. Please try again.",
        }

    avg_confidence = sum(confidences) / len(confidences) if confidences else 1.0

    # MRZ authoritative path (High #5): any parseable TD3 for a passport
    # number becomes the trusted value and its check digits must pass.
    mrz = parse_td3("\n".join(texts))
    if mrz is not None:
        if (mrz["errors"] or mrz.get("truncated")
                or not passport_number_valid(mrz["passport_number"])):
            return {
                "is_valid": False,
                "needs_review": False,
                "reason": (
                    "The passport MRZ check digits failed validation. The image may "
                    "be fabricated or the scan is unreadable — please re-upload."),
            }
        result = {
            "is_valid": True,
            "needs_review": avg_confidence < 0.60,
            "warnings": [],
            "nric": None,
            "passport_number": mrz["passport_number"],
        }
        if result["needs_review"]:
            result["reason"] = ("Accepted, but image quality is low. Your document "
                                "has been saved but may require manual review.")
        return result

    text_upper = all_text.upper()
    keyword_match = any(kw in text_upper for kw in _KEYWORDS)

    nric_value = extract_nric_from_text(text_upper)
    needs_review = False
    warnings: list[str] = []

    if nric_value:
        outcome = validate_nric(nric_value, dob=dob, gender=gender, today=None)
        if not outcome["valid"]:
            # OCR misreads are common — soft-fail rather than reject.
            warnings.append(f"Detected NRIC {nric_value} could not be fully validated: {outcome['reason']}")
            needs_review = True
            nric_value = None
        else:
            warnings.extend(outcome["warnings"])
            needs_review = needs_review or bool(outcome["warnings"])

    if not keyword_match and not nric_value:
        return {
            "is_valid": False,
            "needs_review": False,
            "reason": "No identity document text found. This does not appear to be an IC or Passport. Please upload the correct document.",
        }

    if not nric_value:
        # Keyword present but no number extracted → reviewer must key it in.
        warnings.append("OCR could not read the IC/passport number from this image.")
        needs_review = True

    if avg_confidence < 0.60:
        warnings.append(
            "Accepted, but image quality is low. Your document has been saved but may require manual review.")
        needs_review = True

    return {"is_valid": True, "needs_review": needs_review,
            "warnings": warnings, "nric": nric_value}


def encrypt_document(file_bytes: bytes, user_id: str, nric: str | None = None) -> dict:
    """
    Encrypt raw document bytes (AES-256-GCM, v2 envelope) and upload the
    blob. Optionally encrypts an OCR-extracted NRIC for the profile.

    Returns:
        { document_path, uploaded_at, [nric_encrypted] }
    """
    sb = get_supabase_client()

    key = _derive_key(user_id, "document")
    envelope = _seal(key, file_bytes, _user_aad(user_id, "document"))

    ts = int(time.time() * 1000)
    encrypted_path = f"{user_id}/{ts}.enc"

    sb.storage.from_(BUCKET).upload(
        path=encrypted_path,
        file=envelope,
        file_options={"content-type": "application/octet-stream", "upsert": "true"},
    )

    result: dict = {
        "document_path": encrypted_path,
        "uploaded_at": datetime.fromtimestamp(ts / 1000, tz=UTC).isoformat(),
    }

    if nric:
        result["nric_encrypted"] = _encrypt_ic_number(nric, user_id)

    return result


def decrypt_document(encrypted_path: str, user_id: str) -> bytes:
    """
    Internal/admin path only — deliberately NOT exposed via any URL.
    Fetch + verify a v2 enclosure in memory. Legacy v1 blobs (no persisted
    iv/tag) fail with "legacy_unrecoverable" by design.
    """
    sb = get_supabase_client()
    envelope = sb.storage.from_(BUCKET).download(encrypted_path)
    return _unseal(envelope, _derive_key(user_id, "document"),
                   _user_aad(user_id, "document"))


def is_safe_document_path(path: str, user_id: str) -> bool:
    """Storage keys are '{user_id}/{timestamp_ms}.enc'. Reject anything
    escaping that prefix (IDOR / path traversal)."""
    if not isinstance(path, str) or "\\" in path or ".." in path.split("/"):
        return False
    return path == posixpath.normpath(path) and path.startswith(f"{user_id}/")


def delete_document(encrypted_path: str) -> None:
    """Delete encrypted IC document from storage."""
    sb = get_supabase_client()
    sb.storage.from_(BUCKET).remove([encrypted_path])


# ── REPC representative proof (Track 4, migration 099) ───────────────
# Face + IC photos captured at the race-kit counter when a representative
# collects with a forwarded QR and no consent code. Same v2 envelope as IC
# documents, keyed per registration with its own HKDF purposes so proof
# blobs can never be swapped with runner documents. Deleted by the 099
# pg_cron purge 30 days after the event.

REPC_PROOF_BUCKET = "repc-proxy-proofs"
MAX_PROOF_BYTES = 4 * 1024 * 1024   # per photo; two fit the 10MB stream cap
_UUID_PART = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_REPC_PROOF_PATH_RE = re.compile(
    rf"^({_UUID_PART})/({_UUID_PART})/[0-9]{{10,16}}-(face|ic)\.enc$")


def _repc_proof_key(registration_id: str) -> tuple[bytes, bytes]:
    return (_derive_key(registration_id, "repc_proof"),
            _user_aad(registration_id, "repc_proof"))


def encrypt_repc_proof(face: bytes, ic: bytes, event_id: str, registration_id: str,
                       ic_number: str | None = None) -> dict:
    """Seal and upload both proof photos. If the second upload fails the
    first is removed, so a failed call leaves nothing behind."""
    sb = get_supabase_client()
    bucket = sb.storage.from_(REPC_PROOF_BUCKET)
    key, aad = _repc_proof_key(registration_id)
    ts = int(time.time() * 1000)
    face_path = f"{event_id}/{registration_id}/{ts}-face.enc"
    ic_path = f"{event_id}/{registration_id}/{ts}-ic.enc"
    options = {"content-type": "application/octet-stream", "upsert": "false"}

    bucket.upload(path=face_path, file=_seal(key, face, aad), file_options=options)
    try:
        bucket.upload(path=ic_path, file=_seal(key, ic, aad), file_options=options)
    except Exception:
        _remove_orphaned_proof(bucket, face_path)
        raise

    result: dict = {"face_path": face_path, "ic_path": ic_path, "ic_number_encrypted": None}
    if ic_number:
        ikey = _derive_key(registration_id, "repc_ic_number")
        result["ic_number_encrypted"] = _seal(
            ikey, ic_number.encode("utf-8"), _user_aad(registration_id, "repc_ic_number")).decode()
    return result


PROOF_ROLLBACK_ATTEMPTS = 3


def _remove_orphaned_proof(bucket, path: str) -> None:
    """
    Roll back an uploaded face proof after the IC upload failed. No
    collection row will ever name this object, so the 099 purge (which
    deletes the paths stored on collections) can't find it: retry, and if
    it still survives, log the exact path at error level for manual removal.
    """
    for attempt in range(1, PROOF_ROLLBACK_ATTEMPTS + 1):
        try:
            bucket.remove([path])
            return
        except Exception:  # noqa: BLE001 — storage client raises its own types; retried below
            logger.warning("repc proof rollback attempt %d failed for %s", attempt, path)
    logger.error("repc proof rollback gave up; orphaned object in %s: %s", REPC_PROOF_BUCKET, path)


def is_safe_repc_proof_path(path, registration_id: str) -> bool:
    """'{event_id}/{registration_id}/{ts}-(face|ic).enc' with the given
    registration as the second segment; anything else is refused."""
    if not isinstance(path, str):
        return False
    match = _REPC_PROOF_PATH_RE.fullmatch(path)
    return bool(match) and match.group(2) == str(registration_id).lower()


def decrypt_repc_proof(path: str, registration_id: str) -> bytes:
    sb = get_supabase_client()
    envelope = sb.storage.from_(REPC_PROOF_BUCKET).download(path)
    key, aad = _repc_proof_key(registration_id)
    return _unseal(envelope, key, aad)


def delete_repc_proofs(paths: list[str]) -> None:
    sb = get_supabase_client()
    sb.storage.from_(REPC_PROOF_BUCKET).remove(paths)

