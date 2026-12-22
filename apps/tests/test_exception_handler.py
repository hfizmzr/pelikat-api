"""Covers: EXT (no census FR) — DRF global exception handler validation-payload normalization; adjacent NFR12 informative errors.
Layers: handler unit tests, list/dict payloads. Tests: 4.

Unit tests for the global DRF exception handler (pelikat.exceptions)
normalizing 400 validation payloads: a LIST payload (e.g. array-style
validation errors) and a DICT payload must both wrap as
{"error": ...} without crashing — the list branch is the PR #9
regression. (Non-DRF exceptions → JSON-500 fallback is not exercised
here; that path is covered at the request layer.)
"""

import pytest
from rest_framework.exceptions import ValidationError

from pelikat.exceptions import exception_handler


class TestListPayload:
    """List payloads (array validation errors) normalize to a JSON error key."""

    @pytest.mark.smoke
    def test_list_validation_errors_normalized_to_error_key(self):
        # DRF renders ValidationError(list) as a list payload — the handler
        # must wrap it as {"error": [...]}, not crash on .get("detail").
        response = exception_handler(ValidationError(["bad input"]), {})
        assert response is not None
        assert response.status_code == 400
        assert response.data == {"error": ["bad input"]}

    def test_list_payload_is_json_serializable(self):
        response = exception_handler(ValidationError(["bad input"]), {})
        assert response.data == {"error": ["bad input"]}
        # Would raise AttributeError before the fix.
        assert list(response.data.keys()) == ["error"]


class TestDictPayloadStillNormalized:
    """Dict payloads keep detail→error normalization."""

    def test_detail_renamed_to_error(self):
        response = exception_handler(ValidationError({"detail": "nope"}), {})
        assert response is not None
        assert response.status_code == 400
        assert response.data["error"] == "nope"

    def test_existing_error_key_not_overwritten(self):
        response = exception_handler(ValidationError({"error": "kept"}), {})
        assert response is not None
        assert response.data["error"] == "kept"
