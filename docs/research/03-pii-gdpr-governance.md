# PII Detection, GDPR Obligations, and Data Governance — CDO Research Brief
**Data Broker Platform — Solera Hackathon**
Date: 2026-06-30
Author: Chief Data Officer stream

---

## 1. Executive Summary

This brief establishes the data governance posture for the Solera data broker: a central service routing events between Salesforce, Genesys Cloud, Jira, and M365. Because the broker is the first node to receive cross-system events, it is the single best enforcement point for PII scrubbing, policy application, and lineage recording. The recommended approach is a three-layer detection stack built on **Microsoft Presidio** (open source, self-hosted), governed by an attribute-based consumer-scope model, with **column-level lineage** backing Art. 17 erasure propagation and an immutable WORM audit log feeding the Art. 30 Record of Processing Activities (RoPA).

---

## 2. PII Detection and Classification Tooling

### 2.1 Tooling Landscape

| Tool | Type | Strengths | Weaknesses | Fit for In-Flight Broker |
|---|---|---|---|---|
| **Microsoft Presidio** | OSS framework (regex + spaCy/HF NER) | Extensible, self-hosted, 50+ entity types, pluggable anonymizer operators, structured + unstructured support | Needs tuning for non-EN locales; large spaCy model (~560 MB) | **Primary choice.** Runs inline; no data leaves perimeter |
| **Azure AI Language PII** | Cloud API | High accuracy, low ops overhead, pre-trained for many jurisdictions | Data leaves perimeter; latency; cost per call; vendor lock | Fallback for async enrichment where latency tolerates |
| **spaCy NER (standalone)** | OSS NLP | Fast, lightweight | No regex complement, no anonymizer operators, low entity recall on structured patterns (SSN, IBAN) | Sub-component inside Presidio; not standalone |
| **DeBERTa v3 NER models** | OSS transformer | High F1 on ambiguous entities (person names in context) | GPU-hungry for real-time | Layer 2 in detection stack (async or GPU node) |
| **LLM-judge (GPT/Claude)** | Generative API | Handles edge cases, hallucinated token detection | Expensive, latency, egress risk | Layer 3 confidence arbitration on flagged boundary cases only |
| **Regex + checksum** | Rule-based | Zero latency, deterministic, 100% recall on structured PII (credit card, IBAN, SSN) | No context; false-positive on random digit strings | Layer 1 in detection stack |

### 2.2 Recommended Detection Stack (Three Layers)

**Layer 1 — Regex + Checksum (synchronous, <1 ms)**
Catch all structurally deterministic PII: email, phone, SSN, IBAN, credit card (Luhn), IP address, passport format. Presidio's built-in recognizers cover this tier.

**Layer 2 — DeBERTa / spaCy NER (synchronous, <50 ms)**
Catch contextual PII: PERSON, LOCATION, ORGANIZATION, DATE_OF_BIRTH in free-text fields (ticket descriptions, call notes, email bodies). Use Presidio Analyzer with `en_core_web_lg` or a fine-tuned DeBERTa model.

**Layer 3 — LLM Confidence Arbitration (async, flagged records only)**
Records where Layer 1+2 confidence is in the 0.4–0.7 range are queued for an LLM-judge call. Result updates the entity tag asynchronously; the record is held in a staging zone until the verdict arrives, or released with a conservative (higher sensitivity) treatment if SLA requires.

### 2.3 Presidio Configuration Notes

```python
# Presidio Analyzer initialization pattern
from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
from presidio_analyzer.nlp_engine import NlpEngineProvider

# Load hybrid: regex + transformer NER
nlp_config = {"nlp_engine_name": "spacy", "models": [{"lang_code": "en", "model_name": "en_core_web_lg"}]}
provider = NlpEngineProvider(nlp_configuration=nlp_config)
analyzer = AnalyzerEngine(nlp_engine=provider.create_engine())

# Anonymizer with per-entity operators
from presidio_anonymizer import AnonymizerEngine
from presidio_anonymizer.entities import OperatorConfig

anonymizer = AnonymizerEngine()
operators = {
    "PERSON":         OperatorConfig("replace",  {"new_value": "<PERSON>"}),
    "EMAIL_ADDRESS":  OperatorConfig("mask",      {"chars_to_mask": 20, "masking_char": "*", "from_end": False}),
    "PHONE_NUMBER":   OperatorConfig("mask",      {"chars_to_mask": 7,  "masking_char": "X", "from_end": True}),
    "CREDIT_CARD":    OperatorConfig("hash",      {"hash_type": "sha256"}),
    "US_SSN":         OperatorConfig("encrypt",   {"key": "<vault_key>"}),  # reversible
    "IBAN_CODE":      OperatorConfig("redact",    {}),                        # irreversible suppress
}
```

---

## 3. GDPR Obligations for a Data Broker / Processor

### 3.1 Dual Role: Processor and Potential Controller

A data broker platform occupies a nuanced position:
- **Processor** when routing data on behalf of source-system controllers (Salesforce operator, Jira operator).
- **Independent controller** when it creates derived records, maintains a canonical store, or makes autonomous decisions about data use.

The broker must explicitly document each role per processing activity in its Art. 30 RoPA. Conflation is a material compliance risk.

### 3.2 Core GDPR Obligations Matrix

| Obligation | GDPR Article | Broker Implication | Implementation Hook |
|---|---|---|---|
| Lawful basis | Art. 6 | Each connector's data stream needs a mapped legal basis (contract, legitimate interest, or explicit consent). Purpose must be documented before processing begins. | Source-system metadata tag: `lawful_basis` per event type |
| Data minimisation | Art. 5(1)(c) | Only fields necessary for the downstream consumer's stated purpose may be forwarded. No "just-in-case" forwarding. | Consumer scope contract: allowlist of field paths per consumer |
| Purpose limitation | Art. 5(1)(b) | Data collected for CRM (Salesforce) cannot be re-used for analytics unless the data subject was informed of that purpose. | Event-type → purpose registry; cross-purpose use blocked by policy engine |
| Privacy by design | Art. 25 | The broker's default must be to withhold PII unless a positive policy rule permits it. Opt-in for PII, not opt-out. | Policy engine default: DENY; explicit grants required |
| Records of processing | Art. 30 | Maintain a RoPA covering: controller identity, data subject categories, PII field categories, purpose, retention period, transfer safeguards, security measures. | Auto-generated from lineage catalog + event schema registry |
| Right to erasure | Art. 17 | On receipt of a DSAR erasure request: locate all records linked to the subject identifier across canonical store, caches, derived datasets; delete within a reasonable timeframe; notify downstream consumers (Art. 19). | Erasure orchestrator with lineage-graph walk |
| Data subject access | Art. 15 | Data subjects can request a full export of all data held. Must be machine-readable (Art. 20 portability). | DSAR export API; resolved via lineage graph |
| Retention limits | Art. 5(1)(e) | Data cannot be kept longer than necessary for its purpose. Each event type must have a documented retention period and TTL enforced on the canonical store. | TTL policy per event type in canonical store |
| Cross-border transfers | Art. 46 | If any consumer or sub-processor is outside the EEA, SCCs or an adequacy decision must be in place. Data residency of canonical store must be EEA-locked or explicitly covered. | Transfer impact assessment per consumer connector |
| Processor contracts | Art. 28 | Written DPA required with each source system operator. Must include: subject matter, duration, nature/purpose, data types, obligations and rights. | DPA template per connector |
| Special category data | Art. 9 | Health, biometric, racial/ethnic, religious data requires explicit consent or Art. 9(2) exemption. Must be flagged with heightened sensitivity tier. | Tier 1 Critical tag → Scope 3 only consumers with documented Art. 9 basis |

### 3.3 Pseudonymization vs. Anonymization

| Concept | GDPR Definition | Effect on GDPR Scope | Broker Usage |
|---|---|---|---|
| **Pseudonymization** | Art. 4(5): processing that replaces identifiers with a pseudonym, where re-identification requires separately held additional information | Still personal data — GDPR applies, but Art. 25 and Art. 89 incentivize it as a risk-reduction control | Reversible tokens in the canonical store; re-identification key held in vault, access-controlled |
| **Anonymization** | Recital 26: irreversibly prevents identification of the natural person | Outside GDPR scope | Aggregated/statistical outputs only; requires robust k-anonymity or differential privacy analysis before declaring |

**Operational rule:** The broker's canonical store uses pseudonymization (reversible tokens), not anonymization. True anonymization requires rigorous proof and limits analytical value. Consumers needing only aggregate insights receive pre-aggregated, k-anonymized projections.

---

## 4. PII Taxonomy — Entity Types and Sensitivity Tiers

### 4.1 Sensitivity Tier Definitions

| Tier | Label | Definition | GDPR Article | Retention Default |
|---|---|---|---|---|
| T1 | Critical | Re-identification alone causes material harm or violates Art. 9 | Art. 9, Art. 10 | 30 days max in broker; delete on purpose completion |
| T2 | High | Direct identifier; enables identity theft or discrimination | Art. 4(1) | 90 days in canonical store; pseudonymized at rest |
| T3 | Medium | Quasi-identifier; harmful in combination | Art. 4(1) | 180 days; masked by default on egress |
| T4 | Low | Contextual; low re-identification risk alone | Art. 5(1)(c) | 365 days; subject to purpose scope |

### 4.2 Entity Type Catalog

| Entity Type | Presidio Name | Tier | Description | Detection Method |
|---|---|---|---|---|
| Social Security Number | `US_SSN` | T1 | US federal tax identifier | Regex + pattern |
| Health / Medical Record | `MEDICAL_RECORD` | T1 | Clinical notes, diagnosis codes, PHI | NER + regex |
| Biometric Data | `BIOMETRIC_ID` | T1 | Fingerprint hash, face encoding | Custom recognizer |
| Financial Account | `CREDIT_CARD`, `IBAN_CODE`, `US_BANK_NUMBER` | T1 | Payment card, bank account, routing | Regex + Luhn checksum |
| Government ID | `PASSPORT`, `DRIVER_LICENSE`, `NATIONAL_ID` | T1 | Passport no., DL, national ID | Regex + country patterns |
| Full Name | `PERSON` | T2 | First + last name in context | NER (spaCy/DeBERTa) |
| Email Address | `EMAIL_ADDRESS` | T2 | RFC 5322 email | Regex (deterministic) |
| Phone Number | `PHONE_NUMBER` | T2 | E.164 and regional formats | Regex + libphonenumber |
| Date of Birth | `DATE_TIME` + context | T2 | DoB, age, birthdate | NER + temporal classifier |
| Home Address | `LOCATION` (home context) | T2 | Street address, postal code + name | NER + geocode context |
| IP Address | `IP_ADDRESS` | T3 | IPv4/IPv6 (personal device) | Regex |
| User / Account ID | `custom:USER_ID` | T3 | Internal system user references | Custom recognizer per system |
| Employer / Company | `ORGANIZATION` | T3 | Employer name associated to a person | NER |
| Geographic Location | `LOCATION` (general) | T3 | City, region (not home address) | NER |
| Job Title | `custom:JOB_TITLE` | T4 | Role/title without full name context | NER |
| General Demographic | `custom:DEMOGRAPHIC` | T4 | Gender, age band, country of residence | NER + classifier |
| URL | `URL` | T4 | Profile URLs (may encode usernames) | Regex |

---

## 5. Data Governance Pipeline — In-Flight Scrubbing

### 5.1 Pipeline Stages

```
Classify → Tag → Redact/Mask/Tokenize → Policy-Enforce per Consumer Scope → Audit
```

**Stage 1 — Ingest and Schema Normalize**
Source event arrives at the broker ingress gateway. Schema registry validates the event against the known connector schema (Salesforce Contact, Genesys call record, Jira issue, M365 user). Normalization produces a canonical event envelope with a `source_system`, `event_type`, `subject_id`, and field path map.

**Stage 2 — PII Detection and Classification**
Three-layer Presidio stack runs against each field value (Layer 1 regex → Layer 2 NER → Layer 3 LLM arbitration on low-confidence spans). Output: entity annotations list `[{field_path, entity_type, tier, confidence, span_start, span_end}]`.

**Stage 3 — Entity Tagging**
Each detected entity is tagged on the canonical event with: entity type, sensitivity tier, detection method, confidence score, and a globally unique `entity_instance_id` used in the lineage graph.

**Stage 4 — Tokenization / Masking**
Per entity tier and action configuration:
- T1 Critical: reversible Format-Preserving Encryption (NIST SP 800-38G FF1) or vaulted token (per-tenant CMK, HSM-backed). The plaintext never leaves the vault.
- T2 High: partial mask on egress (first 2 chars + domain for email; last 4 for phone). Reversible token stored in vault for authorized re-identification.
- T3 Medium: replace with entity-type placeholder `<LOCATION>` for low-scope consumers; token for authorized consumers.
- T4 Low: pass through unless consumer scope is 0.

**Stage 5 — Policy Engine (Consumer-Scope Resolution)**
Each consumer registered in the broker has a declared **scope level** (0–3) per event type. The policy engine resolves the action matrix (see Section 6) and applies the appropriate transformation to each field before egress.

**Stage 6 — Canonical Store Write**
The tokenized/masked canonical event is written to the canonical store with:
- TTL per event type (Art. 5(1)(e) retention)
- Lineage record: `{event_id, subject_id, entity_instance_ids[], processing_timestamp, policy_version}`
- Immutable audit entry (WORM log)

**Stage 7 — Consumer Dispatch (Scoped Egress)**
Each downstream consumer receives an egress-scoped projection of the canonical event. Higher-scope consumers with re-identification authorization can call the rehydration API (vault lookup by token) within the broker perimeter.

**Stage 8 — DSAR and Erasure Orchestration**
On Art. 17 erasure request: the erasure orchestrator resolves `subject_id → entity_instance_ids` via the lineage graph, tombstones all canonical records, propagates deletion signals to downstream consumer caches, and logs the erasure event to the WORM audit log.

### 5.2 Mermaid Diagram — In-Flight Scrubbing Pipeline

```mermaid
flowchart TD
    A[Source Event\nSalesforce / Genesys / Jira / M365] --> B[Ingress Gateway\nSchema Registry Validation\nCanonical Envelope Creation]

    B --> C1[Layer 1: Regex + Checksum\nEmail · Phone · SSN · IBAN\nCredit Card Luhn · IP]
    C1 --> C2[Layer 2: DeBERTa NER\nPERSON · LOCATION · ORG\nDATE · Medical context]
    C2 --> C3{Confidence < 0.7?}
    C3 -- Yes --> C4[Layer 3: LLM Arbitration\nAsync queue\nStaging hold or conservative apply]
    C3 -- No --> D
    C4 --> D

    D[Entity Tagger\nfield_path · entity_type · tier\nconfidence · entity_instance_id]

    D --> E[Tokenization Engine\nT1 → FPE / Vaulted Token CMK\nT2 → Partial Mask + Token\nT3 → Placeholder replacement\nT4 → Passthrough]

    E --> F[Policy Engine\nConsumer Scope Lookup\nABAC Rule Evaluation\nAction matrix per entity×scope]

    F --> G[Canonical Event Store\nPseudonymized at rest\nTTL per event type\nLineage record written]

    G --> H[WORM Audit Log\nImmutable · tamper-evident\nArt.30 RoPA feed]

    G --> I{Consumer Dispatch}
    I --> J[Consumer: Scope 0\nAll PII suppressed\nAggregates only]
    I --> K[Consumer: Scope 1\nMasked fields\ne.g. j***@domain.com · XXX-XXX-1234]
    I --> L[Consumer: Scope 2\nReversible tokens\nRehydration API access]
    I --> M[Consumer: Scope 3\nFull PII + Audit log\nDPA + Art.9 basis required]

    N[DSAR Erasure Request\nArt. 17] --> O[Erasure Orchestrator]
    O --> P[Lineage Graph Walk\nsubject_id → entity_instance_ids\nColumn-level propagation map]
    P --> Q[Tombstone Canonical\n+ Propagate to Consumer Caches\n+ Vault Key Rotation / Delete]
    Q --> H

    style A fill:#f0f4ff,stroke:#4a6fa5
    style G fill:#e8f4ea,stroke:#2d8a4e
    style H fill:#fff3e0,stroke:#e67e22
    style N fill:#fdecea,stroke:#c0392b
    style O fill:#fdecea,stroke:#c0392b
```

---

## 6. Redaction Policy Matrix — Entity × Consumer Scope × Action

| Entity Type | Tier | Scope 0 (No PII) | Scope 1 (Operational) | Scope 2 (Admin / Analytics) | Scope 3 (Controller / Authorized) |
|---|---|---|---|---|---|
| SSN / National ID | T1 | SUPPRESS (field null) | SUPPRESS | FPE Token (no rehydration) | FPE Token + rehydration API + mandatory audit |
| Health / Medical | T1 | SUPPRESS | SUPPRESS | SUPPRESS | Vaulted token; Art. 9(2) basis must be documented |
| Biometric | T1 | SUPPRESS | SUPPRESS | SUPPRESS | Vaulted token; explicit consent required |
| Financial Account | T1 | SUPPRESS | Last 4 digits only | FPE Token | Plaintext + audit |
| Government ID | T1 | SUPPRESS | SUPPRESS | FPE Token | Plaintext + audit |
| Full Name (PERSON) | T2 | `<PERSON>` placeholder | First name only | Pseudonym token | Plaintext |
| Email Address | T2 | SUPPRESS | `j***@domain.com` | Pseudonym token | Plaintext |
| Phone Number | T2 | SUPPRESS | `XXX-XXX-1234` | Pseudonym token | Plaintext |
| Date of Birth | T2 | SUPPRESS | Year only (e.g. 1985) | Age band (30–35) or token | Plaintext |
| Home Address | T2 | SUPPRESS | City + postcode only | Pseudonym token | Plaintext |
| IP Address | T3 | `<IP>` placeholder | Last octet zeroed | Pseudonym token | Plaintext |
| User / Account ID | T3 | `<USER_ID>` placeholder | Internal token (opaque) | Internal token | Plaintext |
| Employer / Org | T3 | `<ORG>` placeholder | `<ORG>` placeholder | Plaintext | Plaintext |
| General Location | T3 | Passthrough | Passthrough | Passthrough | Plaintext |
| Job Title | T4 | Passthrough | Passthrough | Passthrough | Plaintext |
| General Demographic | T4 | Passthrough | Passthrough | Passthrough | Plaintext |

**Matrix Notes:**
- Scope assignment is a **contractual declaration** in the consumer registration record; it is not self-asserted.
- A consumer requiring Scope 3 access must have a signed DPA, documented lawful basis, and (for T1 Special Category) an Art. 9 basis on file.
- The policy engine applies the **most restrictive** action when multiple entity types overlap in a field.
- "FPE Token" = Format-Preserving Encryption (NIST 800-38G FF1); preserves format (a 9-digit SSN tokenizes to a 9-digit token) to maintain referential integrity across systems.
- "Vaulted token" = random UUID stored in HSM-backed vault; no structural relationship to original value.

---

## 7. Data Lineage, Provenance, and Deletion Propagation

### 7.1 Lineage Architecture

The broker is the authoritative lineage source because all cross-system data flows pass through it. The lineage model has three levels:

| Level | Granularity | Use |
|---|---|---|
| **Event-level** | Which source produced which canonical event | System-to-system audit, Art. 30 RoPA |
| **Record-level** | Which canonical record corresponds to which subject ID | DSAR scope resolution |
| **Column-level** | Which field path in which consumer dataset traces to which PII field in the canonical event | Art. 17 erasure propagation; Art. 15 access requests |

Column-level lineage is the minimum required for a compliant Art. 17 implementation. Without it, deletion scope is unknowable and unverifiable.

### 7.2 Lineage Schema (Minimal Viable)

```json
{
  "lineage_record": {
    "event_id": "uuid",
    "subject_id": "uuid",
    "source_system": "salesforce | genesys | jira | m365",
    "event_type": "contact.created | call.completed | issue.updated | ...",
    "ingested_at": "ISO8601",
    "entity_instances": [
      {
        "entity_instance_id": "uuid",
        "field_path": "contact.email",
        "entity_type": "EMAIL_ADDRESS",
        "tier": "T2",
        "token": "tok_abc123",
        "action_applied": "MASK_PARTIAL",
        "consumer_dispatches": [
          {"consumer_id": "genesys-routing", "scope": 1, "dispatched_at": "ISO8601"},
          {"consumer_id": "analytics-warehouse", "scope": 0, "dispatched_at": "ISO8601"}
        ]
      }
    ],
    "retention_policy": {"expires_at": "ISO8601", "policy_id": "CONTACT_90D"},
    "erasure_log": []
  }
}
```

### 7.3 Retention and TTL

Each event type in the canonical store carries a TTL enforced at the storage layer. Recommended baseline retention periods:

| Event Domain | Retention Default | Trigger for Shorter | Basis |
|---|---|---|---|
| Customer contact data (Salesforce) | 90 days | Erasure request | Art. 5(1)(e) |
| Call recordings metadata (Genesys) | 30 days | Erasure request | Sector regulation + Art. 5(1)(e) |
| Support ticket content (Jira) | 180 days | Erasure request | Legitimate interest; contract |
| Email / calendar metadata (M365) | 90 days | Erasure request | Legitimate interest |
| Audit / lineage logs | 7 years | Legal hold | Art. 5(2) accountability; SOX |

### 7.4 Art. 17 Erasure — Deletion Propagation Protocol

```
1. Receive erasure request → validate identity → log receipt timestamp (T0)
2. Resolve subject_id → all lineage records → all entity_instance_ids
3. Walk consumer_dispatches list → enumerate every consumer that received PII
4. Issue deletion signal to each consumer (async, confirmed via callback)
5. Tombstone canonical event records (soft delete preserving audit metadata)
6. Rotate or destroy vault keys for vaulted tokens linked to this subject
7. Write erasure completion record to WORM log (subject_id, T0, T_complete, systems_notified[])
8. Respond to data subject within 30 days (recommended; GDPR says "without undue delay")
```

**Key constraint:** Audit log metadata (event IDs, timestamps, action types) may be retained even after subject data erasure — they do not themselves re-identify the subject and are required for Art. 5(2) accountability. The WORM log entry for the erasure itself is permanent.

---

## 8. Standards Posture — ISO/IEC 27701 and NIST Privacy Framework

### 8.1 Framework Comparison

| Dimension | ISO/IEC 27701:2025 | NIST Privacy Framework (v1.0 / v2 draft) |
|---|---|---|
| Nature | Prescriptive; certifiable | Outcome-oriented; voluntary |
| Scope | Privacy Information Management System (PIMS) | Organizational privacy risk management |
| GDPR mapping | Explicit Annex D mapping to GDPR | Implicit; requires manual mapping |
| Certification | Yes (standalone from ISO 27001 as of 2025 revision) | No certification; self-assessment only |
| Effort to implement | High (full PIMS); Medium (scoping to broker only) | Low to Medium (profile-based) |
| Prototype fit | Too heavy for full implementation; use as design target | Right level of abstraction for prototype |

### 8.2 Pragmatic Controls for Prototype

For a hackathon prototype the full ISO 27701 PIMS is out of scope. The following controls are the minimum viable governance posture, ordered by risk impact:

**Must-have (before any live data flows):**
1. **Role mapping**: Explicitly declare whether the broker is controller or processor per event type. Document in RoPA.
2. **Lawful basis registry**: Map each source connector's event types to a lawful basis. Reject event types with no documented basis.
3. **Art. 30 RoPA stub**: Machine-generated from the event schema registry; updated automatically on connector registration.
4. **Consent / purpose propagation**: Source system's purpose tag travels with the event; broker does not override it.
5. **Erasure endpoint**: A functioning `/dsar/erasure` API, even if manually triggered for the prototype.

**Should-have (before production):**
6. Privacy impact assessment (PIA/DPIA) — Art. 35 requires it for large-scale processing of special-category data.
7. DPA template for each connector (Art. 28).
8. Cross-border transfer impact assessment if any consumer is outside EEA.
9. Automated TTL enforcement at canonical store layer.
10. WORM audit log with integrity hashing.

**Nice-to-have (roadmap):**
- NIST Privacy Framework profile alignment (Identify → Govern → Control → Communicate → Protect functions).
- ISO 27701 gap assessment as design checklist for production hardening.
- Differential privacy on Scope 0 aggregate outputs.

---

## 9. Source References

1. Microsoft Presidio — Architecture and entity types: https://dev.to/bspann/what-is-microsoft-presidio-and-why-you-need-it-setup-first-detection-6mh
2. Presidio evaluation methodology: https://microsoft.github.io/presidio/evaluation/
3. Three-layer PII redaction pipeline architecture (2026): https://appscale.blog/en/blog/pii-redaction-pipeline-llm-presidio-ner-reversible-tokenisation-2026
4. PII detection for regulated AI pipelines: https://predictionguard.com/blog/pii-detection-redaction-llm-pipelines-regulated-industries
5. GDPR Article 17 — Right to Erasure: https://gdpr-info.eu/art-17-gdpr/
6. GDPR Article 30 — Records of Processing Activities: https://gdpr-info.eu/art-30-gdpr/
7. Art. 17 compliance steps: https://www.reform.app/blog/right-to-erasure-gdpr-compliance-steps
8. Data lineage for GDPR compliance: https://datahub.com/blog/data-lineage-for-compliance/
9. Column-level lineage and erasure scope: https://www.collibra.com/blog/what-is-data-lineage-how-end-to-end-traceability-builds-confidence-in-your-data
10. End-to-end data lineage for privacy reporting: https://www.ethyca.com/guides/end-to-end-data-lineage-privacy-reporting
11. ISO/IEC 27701:2025 guide: https://www.aarc-360.com/iso-iec-277012025-what-the-new-privacy-management-standard-means-for-your-organization/
12. ISO 27701 vs NIST Privacy Framework: https://sentinelafricaconsulting.com/iso-27701-vs-nist-privacy-framework/
13. PII redaction pipeline best practices: https://www.devsecopsnow.com/pii-redaction/
14. GDPR right to be forgotten: https://gdpr.eu/right-to-be-forgotten/

---

*Filed by: cdo | Date: 2026-06-30*
*Saved to: data-broker/docs/research/03-pii-gdpr-governance.md*
