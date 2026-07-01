"""
Field masking — server-side, per-consumer scope level.

Scope levels (ADR-004):
  0 — suppressed (field omitted / null)
  1 — pattern-masked: j***@***.com  /  ***-***-4567  /  J*** D***
  2 — reversible token (Fernet-encrypted, stored in PiiToken table; rehydrate via /pii/rehydrate)
  3 — plaintext (requires lawful basis + signed DPA; Tier 3)

The mask level is determined by the ABAC policy engine based on the
consumer's registered scope and assurance tier — never self-declared.

STRIDE (Info disclosure): masking happens server-side before serialization;
the consumer receives ONLY the masked form unless explicitly permitted.
"""
from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from data_broker.pii.vault import PiiVault

# ── Email masking ─────────────────────────────────────────────────────────────

def mask_email(email: str) -> str:
    """
    j***@***.com
    Keeps first char of local part and the TLD, masks everything else.
    """
    if not email or "@" not in email:
        return "***@***"
    local, domain = email.split("@", 1)
    masked_local = local[0] + "***" if local else "***"
    # mask domain parts except TLD
    domain_parts = domain.split(".")
    if len(domain_parts) >= 2:
        masked_domain = "***." + domain_parts[-1]
    else:
        masked_domain = "***"
    return f"{masked_local}@{masked_domain}"


# ── Phone masking ─────────────────────────────────────────────────────────────

_DIGIT_RE = re.compile(r"\d")


def mask_phone(phone: str) -> str:
    """
    ***-***-4567 — keep last 4 digits, mask everything else.
    """
    if not phone:
        return "***-***-****"
    digits = re.sub(r"\D", "", phone)
    if len(digits) >= 4:
        last4 = digits[-4:]
        return f"***-***-{last4}"
    return "***-***-****"


# ── Name masking ──────────────────────────────────────────────────────────────

def mask_name(name: str) -> str:
    """
    J*** D*** — first initial of each word, rest masked.
    """
    if not name:
        return "***"
    parts = name.strip().split()
    return " ".join((p[0] + "***" if p else "***") for p in parts)


# ── Recording URL masking ──────────────────────────────────────────────────────

def mask_recording_url(url: str) -> str:
    """Suppress recording URLs for non-PII consumers."""
    return "[recording:redacted]"


# ── Reversible token (scope-2) ────────────────────────────────────────────────

def make_reversible_token(
    value: str,
    subject_id: str,
    vault: PiiVault,
    db: Session,
) -> str:
    """
    Encrypt *value* with the subject's Fernet key (via PiiVault), persist a
    PiiToken row, and return a token reference string "[tok:<uuid>]".

    The token can be reversed by any consumer with a :pii scope via
    POST /pii/rehydrate {"token": "[tok:<uuid>]"}.
    Cryptographic erasure of the subject's vault key automatically invalidates
    all tokens for that subject (GDPR Art.17).
    """
    from data_broker.models.db import PiiToken

    token_ref = str(uuid.uuid4())
    ciphertext = vault.encrypt(subject_id, value)
    token_row = PiiToken(
        token_ref=token_ref,
        subject_id=subject_id,
        ciphertext=ciphertext,
    )
    db.add(token_row)
    db.flush()
    return f"[tok:{token_ref}]"


# ── Dispatch ──────────────────────────────────────────────────────────────────

def apply_mask(
    field_name: str,
    value: str | None,
    mask_level: int,
    *,
    vault: Any | None = None,
    subject_id: str | None = None,
    db: Any | None = None,
) -> str | None:
    """
    Apply the appropriate mask to a field value based on mask_level.

    mask_level:
      0 → None (suppress)
      1 → pattern-masked string
      2 → reversible token "[tok:<uuid>]" (requires vault + subject_id + db kwargs)
          Falls back to a one-way hash placeholder when vault is not supplied.
      3 → plaintext (return as-is)
    """
    if value is None:
        return None
    if mask_level == 3:
        return value
    if mask_level == 0:
        return None
    if mask_level == 2:
        # Scope 2: reversible Fernet token via PiiVault (A4 fix)
        if vault is not None and subject_id is not None and db is not None:
            return make_reversible_token(value, subject_id, vault, db)
        # Fallback when vault context not available (should not happen in production)
        return f"[tok:{hash(value) & 0xFFFFFFFF:08x}]"

    # mask_level == 1: pattern mask
    fname = field_name.lower()
    if "email" in fname:
        return mask_email(value)
    if "phone" in fname or "mobile" in fname:
        return mask_phone(value)
    if "name" in fname:
        return mask_name(value)
    if "recording" in fname or "url" in fname:
        return mask_recording_url(value)
    # Generic: mask everything except first char
    if len(value) > 1:
        return value[0] + "***"
    return "***"
