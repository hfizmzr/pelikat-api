"""
Document Views

All responses keep the frontend (BFF) contract:
201 → {"status": "ok", ...}
"""

import logging
import re
import uuid

from django.http import HttpResponse
from rest_framework.decorators import api_view, parser_classes, throttle_classes
from rest_framework.response import Response

from .nric import NRIC_RE, validate_nric
from .parsers import BoundedMultiPartParser
from .services import (
    MAX_PROOF_BYTES,
    MAX_UPLOAD_BYTES,
    _encrypt_ic_number,
    assert_image_dimensions,
    decrypt_bank_account,
    decrypt_repc_proof,
    delete_document,
    delete_repc_proofs,
    encrypt_bank_account,
    encrypt_document,
    encrypt_repc_proof,
    is_safe_document_path,
    is_safe_repc_proof_path,
    sniff_image_mime,
    validate_document,
)
from .throttling import UserScopedRateThrottle

logger = logging.getLogger(__name__)

# Anonymous throttle intentionally excluded: every request here is anonymous
# (internal-key middleware, no auth classes), so a shared "anon" bucket would
# rate-limit ALL BFF traffic collectively during registration peak. The
# UserScopedRateThrottle already keys per user id / forwarded client IP.
_THROTTLES = [UserScopedRateThrottle]
_PASSPORT_RE = r"^[A-Za-z0-9]{5,15}$"
_BANK_ACCOUNT_RE = r"^[0-9]{6,25}$"
MAX_DECRYPT_BANK_ITEMS = 1000


def _canonical_uuid(value) -> str:
    """'11111111111111111111111111111111' → '11111111-1111-...'; call after _is_uuid."""
    return str(uuid.UUID(str(value)))


def _is_uuid(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError):
        return False
    return True


def _ensure_dob_gender_valid(data) -> Response | None:
    """400 when the optional dob/gender fields are non-strings."""
    dob, gender = data.get("dob"), data.get("gender")
    if dob and not isinstance(dob, str):
        return Response({"error": "dob must be a string"}, status=400)
    if gender and not isinstance(gender, str):
        return Response({"error": "gender must be a string"}, status=400)
    return None


@api_view(["POST"])
@parser_classes([BoundedMultiPartParser])
@throttle_classes(_THROTTLES)
def encrypt_view(request):
    """
    POST /ai/documents/encrypt (multipart/form-data)

      document:  image file (JPEG/PNG/WebP, max 10MB)
      user_id:   uuid string — storage path is built from this, never
                 taken from any client path field
      [dob]:     optional ISO YYYY-MM-DD (BFF-passed profile DOB)
      [gender]:  optional "male"/"female" for NRIC cross-check

    201 → {"status": "ok",
           "document_path": "{user_id}/{ts}.enc",
           "document_mime": sniffed mime,
           "uploaded_at": iso8601,
           "nric_encrypted": v2 envelope JSON string | null,
           "needs_review": bool,
           "warnings": [...]}
    """
    uploaded = request.FILES.get("document")
    user_id = request.data.get("user_id")

    if not uploaded or not user_id:
        return Response({"error": "document and user_id are required"}, status=400)

    if not _is_uuid(user_id):
        return Response({"error": "user_id must be a UUID"}, status=400)

    # Stream-read with a hard byte cap BEFORE assembling the full buffer.
    # (also rejects File objects whose declared size lies — no memory bomb)
    file_parts: list[bytes] = []
    total = 0
    while True:
        chunk = uploaded.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            return Response(
                {"error": "Document exceeds the 10MB limit. Please upload a smaller photo."},
                status=413)
        file_parts.append(chunk)
    file_bytes = b"".join(file_parts)

    mime = sniff_image_mime(file_bytes)
    if not mime:
        return Response(
            {"error": "Unsupported file type. Please upload a JPEG, PNG or WebP photo."},
            status=415)

    try:
        assert_image_dimensions(file_bytes)
    except ValueError:
        # Details stay in the log only — echoing exception text to the
        # client would leak stack/internal info (CodeQL py/stack-trace-exposure).
        logger.info("image validation rejected (user=%s)", user_id)
        return Response(
            {"error": "Image is too large or unreadable. Please upload a smaller, valid photo."},
            status=413)

    dob = request.data.get("dob") or None
    gender = request.data.get("gender") or None
    early = _ensure_dob_gender_valid(request.data)
    if early:
        return early

    validation = validate_document(file_bytes, dob=dob, gender=gender)

    if not validation["is_valid"]:
        return Response({"error": validation["reason"]}, status=422)

    try:
        # Identity number for the envelope: NRIC when detected, otherwise the
        # MRZ passport number. Without the fallback, a fully valid passport
        # upload stores no encrypted id at all (nric_encrypted null) and,
        # needs_review being False in the clean-MRZ path, no reviewer is
        # ever asked to key it in — data lost silently.
        id_number = validation.get("nric") or validation.get("passport_number")
        result = encrypt_document(file_bytes, user_id, id_number)
    except Exception:
        logger.exception("encrypt_document failed for user %s", user_id)
        return Response(
            {"error": "Could not store the encrypted document. Please try again later."},
            status=500)

    warnings = list(validation.get("warnings") or [])
    return Response({
        "status": "ok",
        "document_path": result["document_path"],
        "document_mime": mime,
        "uploaded_at": result["uploaded_at"],
        "nric_encrypted": result.get("nric_encrypted"),
        "needs_review": bool(validation.get("needs_review")) or bool(warnings),
        "warnings": warnings,
    }, status=201)


@api_view(["POST"])
@throttle_classes(_THROTTLES)
def encrypt_ic_view(request):
    """
    POST /ai/documents/encrypt-ic (JSON)

      {"ic_number": "900101-14-5123", "user_id": uuid,
       ["dob": iso-date, "gender": male|female]}

    Manual-entry fallback for runners without an IC photo. Valid NRICs
    get the full canonical rule-set; explicit DOB mismatches hard-reject.
    Non-NRIC values are passports: loose alnum format only (an OCR MRZ
    cannot be verified on manual entry → needs_review).

    201 → {"status": "ok", "ic_encrypted": v2 envelope JSON string,
           "needs_review": bool, "warnings": [...]}
    """
    # Non-mapping JSON bodies (array/null) must fall through to the
    # missing-field 400, not AttributeError → 500 (same guard as throttling).
    data = request.data if isinstance(request.data, dict) else {}
    ic_number = data.get("ic_number")
    user_id = data.get("user_id")
    dob = data.get("dob") or None
    gender = data.get("gender") or None
    early = _ensure_dob_gender_valid(data)
    if early:
        return early

    if not ic_number or not user_id:
        return Response({"error": "ic_number and user_id are required"}, status=400)
    if not _is_uuid(user_id):
        return Response({"error": "user_id must be a UUID"}, status=400)
    if not isinstance(ic_number, str):
        return Response({"error": "ic_number must be a string"}, status=422)
    ic_number = ic_number.strip()

    warnings: list[str] = []
    needs_review = False

    if NRIC_RE.fullmatch(ic_number):
        # NRIC shape → full canonical rule-set.
        outcome = validate_nric(ic_number, dob=dob, gender=gender)
        if not outcome["valid"]:
            return Response({"error": outcome["reason"]}, status=422)
        warnings.extend(outcome["warnings"])
        needs_review = bool(warnings)
    elif not re.fullmatch(_PASSPORT_RE, ic_number):
        return Response({"error": "Invalid IC/Passport number format"}, status=422)
    else:
        # Loose-format passport entry has no MRZ verification → review.
        warnings.append("Passport number accepted on format only — no MRZ present to verify.")
        needs_review = True

    return Response({
        "status": "ok",
        "ic_encrypted": _encrypt_ic_number(ic_number, user_id),
        "needs_review": needs_review,
        "warnings": warnings,
    }, status=201)


@api_view(["POST"])
@throttle_classes(_THROTTLES)
def encrypt_bank_view(request):
    """
    POST /ai/documents/encrypt-bank (JSON)

      {"account_number": "123456789012", "organizer_id": uuid}

    201 -> {"status": "ok", "bank_account_no_encrypted": v2 envelope JSON string}
    """
    data = request.data if isinstance(request.data, dict) else {}
    account_number = data.get("account_number")
    organizer_id = data.get("organizer_id")

    if not account_number or not organizer_id:
        return Response({"error": "account_number and organizer_id are required"}, status=400)
    if not _is_uuid(organizer_id):
        return Response({"error": "organizer_id must be a UUID"}, status=400)
    if not isinstance(account_number, str):
        return Response({"error": "account_number must be a string"}, status=422)

    normalized = re.sub(r"[\s-]+", "", account_number.strip())
    if not re.fullmatch(_BANK_ACCOUNT_RE, normalized):
        return Response({"error": "Bank account number must be 6 to 25 digits"}, status=422)

    return Response({
        "status": "ok",
        "bank_account_no_encrypted": encrypt_bank_account(normalized, str(organizer_id)),
    }, status=201)


@api_view(["POST"])
@throttle_classes([])
def decrypt_bank_view(request):
    """
    POST /ai/documents/decrypt-bank (JSON)

      {"items": [{"organizer_id": uuid, "bank_account_no_encrypted": v2_envelope}, ...]}

    Internal-key-only batch endpoint used by the admin-gated payout CSV export.
    Skips UserScopedRateThrottle so batch exports never hit the 10/h IC upload cap.
    Returns per-item failures without failing the whole batch or leaking ciphertext.
    """
    data = request.data if isinstance(request.data, dict) else {}
    items = data.get("items")

    if not isinstance(items, list):
        return Response({"error": "items must be a list"}, status=400)
    if len(items) > MAX_DECRYPT_BANK_ITEMS:
        return Response({"error": f"items cannot exceed {MAX_DECRYPT_BANK_ITEMS}"}, status=400)

    results = []
    for item in items:
        if not isinstance(item, dict):
            results.append({"organizer_id": None, "account_number": None, "error": "invalid_item"})
            continue

        organizer_id = item.get("organizer_id")
        envelope = item.get("bank_account_no_encrypted")

        if not _is_uuid(organizer_id) or not isinstance(envelope, str) or not envelope.strip():
            results.append({
                "organizer_id": organizer_id if isinstance(organizer_id, str) else None,
                "account_number": None,
                "error": "invalid_item",
            })
            continue

        try:
            account_number = decrypt_bank_account(envelope, organizer_id)
            results.append({
                "organizer_id": organizer_id,
                "account_number": account_number,
                "error": None,
            })
        except (ValueError, TypeError):
            logger.warning("bank account decrypt failed for organizer %s", organizer_id)
            results.append({
                "organizer_id": organizer_id,
                "account_number": None,
                "error": "decryption_failed",
            })

    return Response({"status": "ok", "results": results}, status=200)


@api_view(["POST"])
@throttle_classes(_THROTTLES)
def delete_view(request):
    """
    POST /ai/documents/delete (JSON)
      {"user_id": uuid, "encrypted_path": "{user_id}/{ts}.enc"}

    Used during account deletion to remove the encrypted IC document
    before anonymizing the profile. The path MUST live under the
    caller's user_id prefix (IDOR/traversal otherwise 403).
    """
    data = request.data if isinstance(request.data, dict) else {}
    user_id = data.get("user_id")
    encrypted_path = data.get("encrypted_path")

    if not user_id or not encrypted_path:
        return Response({"error": "user_id and encrypted_path are required"}, status=400)

    if not _is_uuid(user_id):
        return Response({"error": "user_id must be a UUID"}, status=400)

    if not is_safe_document_path(encrypted_path, user_id):
        return Response({"error": "Forbidden"}, status=403)

    try:
        delete_document(encrypted_path)
        return Response({"deleted": True})
    except Exception:
        logger.exception("delete_document failed for user %s path %s", user_id, encrypted_path)
        return Response(
            {"error": "Could not delete the document. Please try again later."},
            status=500)


# ── REPC representative proof (Track 4) ──────────────────────────────


def _read_proof_photo(uploaded) -> tuple[bytes | None, Response | None]:
    """Capped read + mime/dimension checks. No OCR: a counter photo of an
    IC must not be rejected for blur — staff are looking at the person."""
    parts: list[bytes] = []
    total = 0
    while True:
        chunk = uploaded.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_PROOF_BYTES:
            return None, Response({"error": "Each photo must be 4MB or smaller."}, status=413)
        parts.append(chunk)
    data = b"".join(parts)
    if not sniff_image_mime(data):
        return None, Response({"error": "Photos must be JPEG, PNG or WebP."}, status=415)
    try:
        assert_image_dimensions(data)
    except ValueError:
        return None, Response({"error": "Photo is too large or unreadable."}, status=413)
    return data, None


@api_view(["POST"])
@parser_classes([BoundedMultiPartParser])
@throttle_classes(_THROTTLES)
def repc_proof_encrypt_view(request):
    """
    POST /ai/documents/repc-proof/encrypt (multipart/form-data)

      event_id, registration_id: uuids (storage path is built from these)
      face, ic:                  image files (JPEG/PNG/WebP, max 4MB each)
      [ic_number]:               optional NRIC or passport number

    201 → {"status": "ok", "face_path", "ic_path",
           "ic_number_encrypted": v2 envelope JSON string | null}
    """
    event_id = request.data.get("event_id")
    registration_id = request.data.get("registration_id")
    face = request.FILES.get("face")
    ic = request.FILES.get("ic")
    if not event_id or not registration_id or not face or not ic:
        return Response({"error": "event_id, registration_id, face and ic are required"}, status=400)
    if not _is_uuid(event_id) or not _is_uuid(registration_id):
        return Response({"error": "event_id and registration_id must be UUIDs"}, status=400)
    # Hyphenated lowercase form: paths are built from these and later
    # checked by is_safe_repc_proof_path, which only accepts that form.
    event_id, registration_id = _canonical_uuid(event_id), _canonical_uuid(registration_id)

    ic_number = request.data.get("ic_number") or None
    if ic_number is not None:
        if not isinstance(ic_number, str):
            return Response({"error": "ic_number must be a string"}, status=422)
        ic_number = re.sub(r"[\s]+", "", ic_number).upper()
        if NRIC_RE.fullmatch(ic_number):
            if not validate_nric(ic_number)["valid"]:
                return Response({"error": "Enter a valid IC number"}, status=422)
        elif not re.fullmatch(_PASSPORT_RE, ic_number):
            return Response({"error": "Enter a valid IC or passport number"}, status=422)

    face_bytes, error = _read_proof_photo(face)
    if error:
        return error
    ic_bytes, error = _read_proof_photo(ic)
    if error:
        return error

    try:
        result = encrypt_repc_proof(face_bytes, ic_bytes, event_id, registration_id, ic_number)
    except Exception:
        logger.exception("encrypt_repc_proof failed for registration %s", registration_id)
        return Response({"error": "Could not store the photos. Please try again."}, status=500)

    return Response({"status": "ok", **result}, status=201)


@api_view(["POST"])
@throttle_classes(_THROTTLES)
def repc_proof_view_view(request):
    """
    POST /ai/documents/repc-proof/view (JSON) {"registration_id", "path"}

    200 → decrypted image bytes (sniffed content type, no-store). Only the
    pelikat-web proof viewer calls this, after its own owner/admin check.
    """
    data = request.data if isinstance(request.data, dict) else {}
    registration_id = data.get("registration_id")
    path = data.get("path")
    if not registration_id or not path:
        return Response({"error": "registration_id and path are required"}, status=400)
    if not _is_uuid(registration_id):
        return Response({"error": "Forbidden"}, status=403)
    registration_id = _canonical_uuid(registration_id)
    if not is_safe_repc_proof_path(path, registration_id):
        return Response({"error": "Forbidden"}, status=403)
    try:
        image = decrypt_repc_proof(path, registration_id)
    except ValueError:
        logger.warning("repc proof decrypt failed for %s", path)
        return Response({"error": "Proof could not be read"}, status=422)
    except Exception:  # noqa: BLE001 — storage client raises its own types for a missing object
        logger.info("repc proof not found: %s", path)
        return Response({"error": "Proof not found"}, status=404)

    response = HttpResponse(image, content_type=sniff_image_mime(image) or "application/octet-stream")
    response["Cache-Control"] = "no-store"
    return response


@api_view(["POST"])
@throttle_classes(_THROTTLES)
def repc_proof_delete_view(request):
    """
    POST /ai/documents/repc-proof/delete (JSON) {"registration_id", "paths": [...]}

    Rollback when the check-in fails after the upload. Every path must
    belong to the given registration.
    """
    data = request.data if isinstance(request.data, dict) else {}
    registration_id = data.get("registration_id")
    paths = data.get("paths")
    if not registration_id or not isinstance(paths, list) or not paths or len(paths) > 2:
        return Response({"error": "registration_id and 1-2 paths are required"}, status=400)
    if not _is_uuid(registration_id):
        return Response({"error": "Forbidden"}, status=403)
    registration_id = _canonical_uuid(registration_id)
    if not all(is_safe_repc_proof_path(p, registration_id) for p in paths):
        return Response({"error": "Forbidden"}, status=403)
    try:
        delete_repc_proofs(paths)
    except Exception:
        logger.exception("repc proof delete failed for registration %s", registration_id)
        return Response({"error": "Could not delete the photos"}, status=502)
    return Response({"status": "ok"}, status=200)

