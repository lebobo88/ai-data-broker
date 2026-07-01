"""
PII Coverage Gate — REQUIRED (NFR-4).
Asserts 100% detection of all PII in seeded fixture data.

This test is the mandatory gate: if it fails, no PII scoping should
be deployed. The detector MUST find every seeded PII value.
"""
from __future__ import annotations

import pytest

from data_broker.pii.detector import (
    TYPE_EMAIL,
    TYPE_PERSON,
    TYPE_PHONE,
    TYPE_URL_RECORDING,
    detect_record,
)

# ── Salesforce fixture records (must match connector fixture data) ─────────────
SALESFORCE_CONTACTS = [
    {
        "Id": "003Qs00000AAAAAA1",
        "Name": "Alice Johansson",
        "FirstName": "Alice",
        "LastName": "Johansson",
        "Email": "alice.johansson@acme-corp.com",
        "MobilePhone": "+1-415-555-0101",
        "AccountId": "001Qs00000BBBBBB1",
        "CreatedDate": "2024-01-15T08:30:00.000Z",
        "LastModifiedDate": "2024-06-01T12:00:00.000Z",
    },
    {
        "Id": "003Qs00000AAAAAA2",
        "Name": "Bob Ramirez",
        "FirstName": "Bob",
        "LastName": "Ramirez",
        "Email": "bob.ramirez@techco.io",
        "MobilePhone": "+1-212-555-0202",
        "AccountId": "001Qs00000BBBBBB2",
        "CreatedDate": "2024-02-20T10:00:00.000Z",
        "LastModifiedDate": "2024-05-15T09:00:00.000Z",
    },
    {
        "Id": "003Qs00000AAAAAA3",
        "Name": "Carol Chen",
        "FirstName": "Carol",
        "LastName": "Chen",
        "Email": "carol.chen@globalbank.com",
        "MobilePhone": "+1-312-555-0303",
        "AccountId": "001Qs00000BBBBBB3",
        "CreatedDate": "2024-03-10T14:00:00.000Z",
        "LastModifiedDate": "2024-06-10T11:00:00.000Z",
    },
]

# ── Genesys fixture interactions (must match connector fixture data) ───────────
GENESYS_INTERACTIONS = [
    {
        "id": "conv-genesys-0001",
        "contactEmail": "alice.johansson@acme-corp.com",
        "recordingUrl": "https://recordings.genesys.example.com/conversation/conv-0001/voice",
    },
    {
        "id": "conv-genesys-0002",
        "contactEmail": "bob.ramirez@techco.io",
        "recordingUrl": "https://recordings.genesys.example.com/conversation/conv-0002/chat",
    },
    {
        "id": "conv-genesys-0003",
        "contactEmail": "alice.johansson@acme-corp.com",
        "recordingUrl": "https://recordings.genesys.example.com/conversation/conv-0003/voice",
    },
]

# ── Expected PII per record ────────────────────────────────────────────────────
# Each tuple: (record_index, field_path, expected_pii_type, expected_value_substring)
EXPECTED_SF_PII = [
    (0, "Name", TYPE_PERSON, "Alice Johansson"),
    (0, "Email", TYPE_EMAIL, "alice.johansson@acme-corp.com"),
    (0, "MobilePhone", TYPE_PHONE, "+1-415-555-0101"),
    (1, "Name", TYPE_PERSON, "Bob Ramirez"),
    (1, "Email", TYPE_EMAIL, "bob.ramirez@techco.io"),
    (1, "MobilePhone", TYPE_PHONE, "+1-212-555-0202"),
    (2, "Name", TYPE_PERSON, "Carol Chen"),
    (2, "Email", TYPE_EMAIL, "carol.chen@globalbank.com"),
    (2, "MobilePhone", TYPE_PHONE, "+1-312-555-0303"),
]

EXPECTED_GEN_PII = [
    (0, "contactEmail", TYPE_EMAIL, "alice.johansson@acme-corp.com"),
    (0, "recordingUrl", TYPE_URL_RECORDING, "recordings.genesys.example.com"),
    (1, "contactEmail", TYPE_EMAIL, "bob.ramirez@techco.io"),
    (1, "recordingUrl", TYPE_URL_RECORDING, "recordings.genesys.example.com"),
    (2, "contactEmail", TYPE_EMAIL, "alice.johansson@acme-corp.com"),
    (2, "recordingUrl", TYPE_URL_RECORDING, "recordings.genesys.example.com"),
]


class TestPiiCoverageGate:
    """
    REQUIRED GATE (NFR-4, ADR-004):
    Every seeded PII field MUST be detected with 100% coverage.
    Failure = block connector deployment.
    """

    def test_salesforce_contacts_pii_100_percent(self):
        """Detect all PII in all seeded Salesforce contacts."""
        total_expected = len(EXPECTED_SF_PII)
        found = 0

        for idx, record in enumerate(SALESFORCE_CONTACTS):
            detections = detect_record(record)
            detected_map = {d.field_path: d for d in detections}

            for rec_idx, field_path, pii_type, value_substr in EXPECTED_SF_PII:
                if rec_idx != idx:
                    continue
                assert field_path in detected_map, (
                    f"[COVERAGE FAIL] Contact[{idx}] field '{field_path}' "
                    f"not detected as PII. Got detections: {list(detected_map.keys())}"
                )
                det = detected_map[field_path]
                assert det.pii_type == pii_type, (
                    f"[TYPE FAIL] Contact[{idx}].{field_path}: "
                    f"expected type {pii_type}, got {det.pii_type}"
                )
                assert value_substr in det.value, (
                    f"[VALUE FAIL] Contact[{idx}].{field_path}: "
                    f"expected value containing {value_substr!r}, got {det.value!r}"
                )
                found += 1

        assert found == total_expected, (
            f"PII coverage: found {found}/{total_expected}. Gate requires 100%."
        )

    def test_genesys_interactions_pii_100_percent(self):
        """Detect all PII in all seeded Genesys interactions."""
        total_expected = len(EXPECTED_GEN_PII)
        found = 0

        for idx, record in enumerate(GENESYS_INTERACTIONS):
            detections = detect_record(record)
            detected_map = {d.field_path: d for d in detections}

            for rec_idx, field_path, pii_type, value_substr in EXPECTED_GEN_PII:
                if rec_idx != idx:
                    continue
                assert field_path in detected_map, (
                    f"[COVERAGE FAIL] Interaction[{idx}] field '{field_path}' "
                    f"not detected as PII. Got: {list(detected_map.keys())}"
                )
                det = detected_map[field_path]
                assert det.pii_type == pii_type, (
                    f"[TYPE FAIL] Interaction[{idx}].{field_path}: "
                    f"expected {pii_type}, got {det.pii_type}"
                )
                assert value_substr in det.value, (
                    f"[VALUE FAIL] Interaction[{idx}].{field_path}: "
                    f"expected {value_substr!r} in {det.value!r}"
                )
                found += 1

        assert found == total_expected, (
            f"PII coverage: found {found}/{total_expected}. Gate requires 100%."
        )

    def test_pii_tiers_are_t2(self):
        """All seeded contact/interaction PII is T2 (high sensitivity)."""
        for record in SALESFORCE_CONTACTS:
            for det in detect_record(record):
                if det.pii_type in (TYPE_EMAIL, TYPE_PHONE, TYPE_PERSON):
                    assert det.sensitivity_tier == "T2", (
                        f"Expected T2 for {det.pii_type}, got {det.sensitivity_tier}"
                    )
        for record in GENESYS_INTERACTIONS:
            for det in detect_record(record):
                if det.pii_type in (TYPE_EMAIL, TYPE_URL_RECORDING):
                    assert det.sensitivity_tier == "T2", (
                        f"Expected T2 for {det.pii_type}, got {det.sensitivity_tier}"
                    )

    def test_non_pii_fields_not_flagged(self):
        """Non-PII fields (AccountId, Id, dates) should NOT be flagged."""
        non_pii_fields = {"Id", "AccountId", "CreatedDate", "LastModifiedDate"}
        for record in SALESFORCE_CONTACTS:
            detections = detect_record(record)
            detected_fields = {d.field_path for d in detections}
            for field in non_pii_fields:
                assert field not in detected_fields, (
                    f"Field {field!r} incorrectly flagged as PII"
                )

    def test_email_regex_detection(self):
        """Email regex L1 detector finds emails in arbitrary text."""
        record = {"description": "Please contact user@example.org for support"}
        detections = detect_record(record)
        types = {d.pii_type for d in detections}
        assert TYPE_EMAIL in types

    def test_phone_regex_detection(self):
        """Phone regex L1 detector finds phones in arbitrary text."""
        record = {"notes": "Call me at 555-867-5309 tomorrow"}
        detections = detect_record(record)
        types = {d.pii_type for d in detections}
        assert TYPE_PHONE in types
