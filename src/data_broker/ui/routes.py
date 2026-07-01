"""
Server-rendered management UI routes.

Admin Console  /admin/*  — operator-only, gated by broker:admin:manage scope.
Developer Portal /portal/* — public self-service.

Both use Jinja2 templates + htmx (vendored); no Node/npm required.
Session management: itsdangerous signed httpOnly cookie stores broker JWT.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import escape as _esc
from sqlalchemy.orm import Session

from data_broker.auth.registry import (
    get_consumer,
    get_granted_scopes,
    register_consumer,
    verify_secret,
)
from data_broker.auth.tokens import issue_broker_token
from data_broker.config import Settings, get_settings
from data_broker.database import get_db
from data_broker.governance.erasure import erase_subject as _do_erase
from data_broker.governance.ropa import build_ropa
from data_broker.models.db import (
    AuditLog,
    ConsumerRegistration,
    Contact,
    Interaction,
    SourceConnection,
)
from data_broker.pii.vault import PiiVault
from data_broker.policy.audit import query_audit
from data_broker.secrets.provider import get_secret_provider
from data_broker.ui.session import clear_admin_session, get_admin_session, set_admin_session

_TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

admin_router = APIRouter(prefix="/admin", tags=["admin-ui"])
portal_router = APIRouter(prefix="/portal", tags=["portal-ui"])

# ── Available scopes for registration forms ────────────────────────────────────

_ALL_SCOPES = [
    "salesforce:contacts:read",
    "salesforce:contacts:read:pii",
    "salesforce:contacts:write",
    "genesys:interactions:read",
    "genesys:interactions:read:pii",
    "jira:contacts:read",
    "m365:contacts:read",
    "broker:audit:read",
]

_PORTAL_SCOPE_PRESETS = {
    "read": [
        "salesforce:contacts:read",
        "genesys:interactions:read",
        "jira:contacts:read",
        "m365:contacts:read",
    ],
    "read_pii": [
        "salesforce:contacts:read",
        "salesforce:contacts:read:pii",
        "genesys:interactions:read",
        "genesys:interactions:read:pii",
    ],
    "write": [
        "salesforce:contacts:read",
        "salesforce:contacts:write",
        "genesys:interactions:read",
    ],
}


# ── Admin helpers ──────────────────────────────────────────────────────────────

def _session_or_redirect(request: Request, settings: Settings):
    """Return (session_dict, None) or (None, RedirectResponse)."""
    session = get_admin_session(request, settings.ui_session_secret)
    if not session:
        return None, RedirectResponse(url="/admin/login", status_code=303)
    return session, None


def _connector_modes(settings: Settings) -> dict:
    return {
        "salesforce": settings.connector_mode_salesforce,
        "genesys": settings.connector_mode_genesys,
        "jira": settings.connector_mode_jira,
        "m365": settings.connector_mode_m365,
    }


def _mask_contact(contact: Contact, has_pii: bool, vault: PiiVault) -> dict:
    if has_pii and not contact.tombstoned:
        name = vault.decrypt(contact.id, contact.name_enc) if contact.name_enc else contact.name_masked
        email = vault.decrypt(contact.id, contact.email_enc) if contact.email_enc else contact.email_masked
        phone = vault.decrypt(contact.id, contact.phone_enc) if contact.phone_enc else contact.phone_masked
    else:
        name = contact.name_masked
        email = contact.email_masked
        phone = contact.phone_masked
    return {
        "id": contact.id,
        "source": contact.source,
        "name": name or "[—]",
        "email": email or "[—]",
        "phone": phone or "[—]",
        "tombstoned": contact.tombstoned,
    }


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — Login / Logout
# ══════════════════════════════════════════════════════════════════════════════

@admin_router.get("/login", include_in_schema=False)
def admin_login_page(
    request: Request,
    settings: Settings = Depends(get_settings),
):
    session = get_admin_session(request, settings.ui_session_secret)
    if session:
        return RedirectResponse(url="/admin", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="admin/login.html",
        context={"error": None},
    )


@admin_router.post("/login", include_in_schema=False)
def admin_login_submit(
    request: Request,
    client_id: str = Form(...),
    client_secret: str = Form(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    error: str | None = None

    consumer = get_consumer(db, client_id)
    if consumer is None:
        error = "Client not registered or inactive."
    elif not verify_secret(consumer, client_secret):
        error = "Invalid credentials."
    else:
        scopes = get_granted_scopes(consumer)
        if "broker:admin:manage" not in scopes:
            error = "This client does not have admin access (broker:admin:manage scope required)."
        else:
            token_data = issue_broker_token(client_id, scopes, settings)
            response = RedirectResponse(url="/admin", status_code=303)
            set_admin_session(
                response,
                token=token_data["access_token"],
                client_id=client_id,
                secret=settings.ui_session_secret,
            )
            return response

    return templates.TemplateResponse(
        request=request,
        name="admin/login.html",
        context={"error": error},
        status_code=401,
    )


@admin_router.get("/logout", include_in_schema=False)
def admin_logout(request: Request):
    response = RedirectResponse(url="/admin/login", status_code=303)
    clear_admin_session(response)
    return response


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — Dashboard
# ══════════════════════════════════════════════════════════════════════════════

@admin_router.get("", include_in_schema=False)
def admin_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    counts = {
        "contacts": db.query(Contact).filter(Contact.tombstoned.is_(False)).count(),
        "interactions": db.query(Interaction).filter(Interaction.tombstoned.is_(False)).count(),
        "consumers": db.query(ConsumerRegistration).filter(ConsumerRegistration.is_active.is_(True)).count(),
        "audit_entries": db.query(AuditLog).count(),
    }

    return templates.TemplateResponse(
        request=request,
        name="admin/dashboard.html",
        context={
            "session": session,
            "counts": counts,
            "connectors": _connector_modes(settings),
        },
    )


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — Consumers
# ══════════════════════════════════════════════════════════════════════════════

@admin_router.get("/consumers", include_in_schema=False)
def admin_consumers(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    consumers = db.query(ConsumerRegistration).order_by(ConsumerRegistration.created_at).all()
    return templates.TemplateResponse(
        request=request,
        name="admin/consumers.html",
        context={
            "session": session,
            "consumers": consumers,
            "all_scopes": _ALL_SCOPES,
        },
    )


@admin_router.post("/consumers/register", include_in_schema=False)
def admin_register_consumer(
    request: Request,
    new_client_id: str = Form(...),
    lawful_basis: str = Form(""),
    assurance_tier: int = Form(1),
    rate_limit_per_minute: int = Form(60),
    daily_quota: int = Form(10000),
    scopes: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    existing = db.query(ConsumerRegistration).filter_by(client_id=new_client_id).first()
    if existing:
        return HTMLResponse(
            content=f'<div class="alert alert-error">Client ID <code>{_esc(new_client_id)}</code> already exists.</div>',
            status_code=409,
        )

    if not new_client_id.replace("-", "").replace("_", "").isalnum():
        return HTMLResponse(
            content='<div class="alert alert-error">Client ID must be alphanumeric (dashes and underscores allowed).</div>',
            status_code=400,
        )

    generated_secret = secrets.token_urlsafe(32)
    register_consumer(
        db,
        new_client_id,
        client_secret=generated_secret,
        assurance_tier=assurance_tier,
        granted_scopes=scopes,
        rate_limit_per_minute=rate_limit_per_minute,
        daily_quota=daily_quota,
        lawful_basis=lawful_basis or None,
    )
    db.commit()

    scope_tags = "".join(f'<span class="scope-tag">{_esc(s)}</span>' for s in scopes) or "<em>none</em>"
    return HTMLResponse(content=f"""
<div class="alert alert-success">
  Consumer <code>{_esc(new_client_id)}</code> registered. Copy the secret now — it will not be shown again.
</div>
<div class="card">
  <div class="card-title">Generated Credentials</div>
  <div class="form-group">
    <label>Client ID</label>
    <div class="secret-box">{_esc(new_client_id)}</div>
  </div>
  <div class="form-group">
    <label>Client Secret (one-time)</label>
    <div class="secret-box">{_esc(generated_secret)}</div>
  </div>
  <div class="form-group">
    <label>Granted Scopes</label>
    <div class="scope-tags">{scope_tags}</div>
  </div>
  <p class="text-muted text-small">Tier {_esc(str(assurance_tier))} &bull; {_esc(str(rate_limit_per_minute))} req/min &bull; {_esc(str(daily_quota))} daily quota</p>
</div>
""")


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — Data Browser
# ══════════════════════════════════════════════════════════════════════════════

@admin_router.get("/data", include_in_schema=False)
def admin_data(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    consumers = db.query(ConsumerRegistration).filter(ConsumerRegistration.is_active.is_(True)).all()
    return templates.TemplateResponse(
        request=request,
        name="admin/data.html",
        context={
            "session": session,
            "consumers": consumers,
        },
    )


@admin_router.get("/data/contacts", include_in_schema=False)
def admin_data_contacts(
    request: Request,
    consumer_id: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    has_pii = False
    preview_label = "Default (no consumer selected)"

    if consumer_id:
        c = db.query(ConsumerRegistration).filter_by(client_id=consumer_id).first()
        if c:
            c_scopes = get_granted_scopes(c)
            has_pii = "salesforce:contacts:read:pii" in c_scopes and c.assurance_tier >= 2
            preview_label = f"{consumer_id} (tier {c.assurance_tier}, {'PII' if has_pii else 'masked'})"

    vault = PiiVault(settings, db)
    contacts = db.query(Contact).filter(Contact.tombstoned.is_(False)).order_by(Contact.created_at).limit(50).all()
    rows = [_mask_contact(ct, has_pii, vault) for ct in contacts]

    rows_html = ""
    for r in rows:
        rows_html += (
            "<tr>"
            f'<td class="monospace text-small">{_esc(r["id"][:24])}…</td>'
            f"<td>{_esc(r['source'])}</td>"
            f"<td>{_esc(r['name'])}</td>"
            f"<td>{_esc(r['email'])}</td>"
            f"<td>{_esc(r['phone'])}</td>"
            "</tr>"
        )

    pii_banner = ""
    if has_pii:
        pii_banner = '<div class="alert alert-info">Showing <strong>plaintext PII</strong> — consumer holds <code>:pii</code> scope + tier 2.</div>'
    else:
        pii_banner = '<div class="preview-banner">Showing <strong>pattern-masked</strong> values — consumer does not hold <code>:pii</code> scope.</div>'

    return HTMLResponse(content=f"""
{pii_banner}
<p class="text-muted text-small" style="margin-bottom:0.75rem">Preview as: <strong>{_esc(preview_label)}</strong> — {len(rows)} contacts</p>
<div class="table-wrapper">
<table>
  <thead><tr>
    <th>Broker ID</th><th>Source</th><th>Name</th><th>Email</th><th>Phone</th>
  </tr></thead>
  <tbody>{rows_html}</tbody>
</table>
</div>
""")


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — Governance
# ══════════════════════════════════════════════════════════════════════════════

@admin_router.get("/governance", include_in_schema=False)
def admin_governance(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    audit_entries = query_audit(db, limit=100)
    return templates.TemplateResponse(
        request=request,
        name="admin/governance.html",
        context={
            "session": session,
            "audit_entries": audit_entries,
            "ropa_entries": build_ropa(),  # derived from canonical registry, not hardcoded
        },
    )


@admin_router.post("/governance/erase", include_in_schema=False)
def admin_erase_subject(
    request: Request,
    subject_id: str = Form(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    if not subject_id.strip():
        return HTMLResponse('<div class="alert alert-error">Subject ID is required.</div>', status_code=400)

    subject_id = subject_id.strip()
    result = _do_erase(db, settings, subject_id, actor=session["client_id"])
    tombstoned_count = result["tombstoned"]
    audit_ref = result["audit_ref"]

    if tombstoned_count == 0:
        return HTMLResponse(
            f'<div class="alert alert-warning">No active records found for subject <code>{_esc(subject_id)}</code>.</div>'
        )

    return HTMLResponse(f"""
<div class="alert alert-success">
  Erasure complete. <strong>{tombstoned_count}</strong> record(s) tombstoned for subject
  <code>{_esc(subject_id)}</code>.<br>
  <span class="text-small text-muted">Audit ref: {_esc(audit_ref)}</span>
</div>
""")


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — Connections  (source connection config + mode toggle)
# ══════════════════════════════════════════════════════════════════════════════

# Per-source field definitions.
# "config" tuples: (field_name, label, input_type, placeholder)
# "secrets" tuples: (secret_suffix, label, input_type)
#   secret key stored as "<source>:<secret_suffix>"
_SOURCE_META: dict = {
    "salesforce": {
        "label": "Salesforce",
        "auth_type": "OAuth2 JWT Bearer (RS256)",
        "config": [
            ("instance_url", "Instance URL", "url", "https://myorg.my.salesforce.com"),
            ("client_id", "Consumer Key (Client ID)", "text", "3MVG..."),
            ("username", "Service Account Username", "text", "svc@myorg.com"),
        ],
        "secrets": [
            ("private_key", "RSA Private Key (PEM)", "textarea"),
        ],
    },
    "genesys": {
        "label": "Genesys Cloud",
        "auth_type": "OAuth2 Client Credentials",
        "config": [
            ("region", "Region", "text", "usw2"),
            ("client_id", "OAuth Client ID", "text", ""),
        ],
        "secrets": [
            ("client_secret", "OAuth Client Secret", "password"),
        ],
    },
    "jira": {
        "label": "Jira Cloud",
        "auth_type": "Email + API Token (Basic)",
        "config": [
            ("base_url", "Base URL", "url", "https://myorg.atlassian.net"),
            ("email", "Service Account Email", "email", "svc@myorg.com"),
        ],
        "secrets": [
            ("api_token", "API Token", "password"),
        ],
    },
    "m365": {
        "label": "Microsoft 365",
        "auth_type": "Entra Client Credentials",
        "config": [
            ("tenant_id", "Entra Tenant ID (GUID)", "text", ""),
            ("client_id", "App Registration Client ID", "text", ""),
        ],
        "secrets": [
            ("client_secret", "App Registration Secret", "password"),
        ],
    },
}

_ALL_SOURCES = ("salesforce", "genesys", "jira", "m365")


def _get_or_create_source_connection(db: Session, source: str) -> SourceConnection:
    row = db.query(SourceConnection).filter_by(source=source).first()
    if row is None:
        row = SourceConnection(source=source, mode="mock", config_json={})
        db.add(row)
        db.flush()
    return row


@admin_router.get("/connections", include_in_schema=False)
def admin_connections(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    provider = get_secret_provider(settings, db)

    connections = []
    for source in _ALL_SOURCES:
        row = db.query(SourceConnection).filter_by(source=source).first()
        meta = _SOURCE_META[source]
        config_json = (row.config_json or {}) if row else {}
        mode = row.mode if row else "mock"
        last_test_status = row.last_test_status if row else None
        last_test_at = row.last_test_at if row else None

        # Check which secrets are already set (show •••• set; never echo value)
        secret_set: dict[str, bool] = {}
        for (suffix, _label, _itype) in meta["secrets"]:
            secret_set[suffix] = provider.get_secret(f"{source}:{suffix}") is not None

        connections.append({
            "source": source,
            "label": meta["label"],
            "auth_type": meta["auth_type"],
            "mode": mode,
            "config": config_json,
            "last_test_status": last_test_status,
            "last_test_at": last_test_at,
            "config_fields": meta["config"],
            "secret_fields": meta["secrets"],
            "secret_set": secret_set,
        })

    return templates.TemplateResponse(
        request=request,
        name="admin/connections.html",
        context={
            "session": session,
            "connections": connections,
        },
    )


@admin_router.post("/connections/{source}/save", include_in_schema=False)
def admin_connections_save(
    source: str,
    request: Request,
    # Non-secret config fields (all optional; only the relevant source fields are sent)
    instance_url: str = Form(default=""),
    client_id: str = Form(default=""),
    username: str = Form(default=""),
    region: str = Form(default=""),
    base_url: str = Form(default=""),
    email: str = Form(default=""),
    tenant_id: str = Form(default=""),
    # Secret fields (write-only; empty string = "don't update the stored secret")
    private_key: str = Form(default=""),
    client_secret: str = Form(default=""),
    api_token: str = Form(default=""),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    if source not in _SOURCE_META:
        return HTMLResponse('<div class="alert alert-error">Unknown source.</div>', status_code=400)

    meta = _SOURCE_META[source]
    row = _get_or_create_source_connection(db, source)

    # Build config_json from the submitted non-secret fields for this source
    config_map: dict[str, str] = {
        "instance_url": instance_url,
        "client_id": client_id,
        "username": username,
        "region": region,
        "base_url": base_url,
        "email": email,
        "tenant_id": tenant_id,
    }
    # Only store fields that are defined for this source
    source_config_keys = {field[0] for field in meta["config"]}
    new_config = {k: v.strip() for k, v in config_map.items() if k in source_config_keys and v.strip()}
    row.config_json = {**(row.config_json or {}), **new_config}

    # Secrets — only update if a non-empty value was submitted
    provider = get_secret_provider(settings, db)
    secret_map = {
        "private_key": private_key,
        "client_secret": client_secret,
        "api_token": api_token,
    }
    source_secret_keys = {s[0] for s in meta["secrets"]}
    updated_secrets = []
    for suffix in source_secret_keys:
        value = secret_map.get(suffix, "").strip()
        if value:
            provider.set_secret(f"{source}:{suffix}", value)
            updated_secrets.append(suffix)

    db.commit()

    secret_note = (
        f" Secret(s) updated: {', '.join(updated_secrets)}." if updated_secrets
        else " No secret fields submitted (existing secrets unchanged)."
    )
    return HTMLResponse(
        f'<div class="alert alert-success">Configuration saved for <strong>{meta["label"]}</strong>.{secret_note}</div>'
    )


@admin_router.post("/connections/{source}/test", include_in_schema=False)
async def admin_connections_test(
    source: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    if source not in _SOURCE_META:
        return HTMLResponse('<div class="alert alert-error">Unknown source.</div>', status_code=400)

    # Instantiate a fresh live connector (not the cached instance) so it picks
    # up the config just saved to SourceConnection by the operator.
    from data_broker.connectors.genesys.live import GenesysLiveConnector
    from data_broker.connectors.jira.live import JiraLiveConnector
    from data_broker.connectors.m365.live import M365LiveConnector
    from data_broker.connectors.salesforce.live import SalesforceLiveConnector

    live_cls_map = {
        "salesforce": SalesforceLiveConnector,
        "genesys": GenesysLiveConnector,
        "jira": JiraLiveConnector,
        "m365": M365LiveConnector,
    }
    connector = live_cls_map[source](settings)
    ok, detail = await connector.test_connection()  # type: ignore[attr-defined]

    # Persist result
    row = _get_or_create_source_connection(db, source)
    row.last_test_status = "ok" if ok else "fail"
    row.last_test_at = datetime.utcnow()
    db.commit()

    status_class = "alert-success" if ok else "alert-error"
    icon = "&#10003;" if ok else "&#10007;"
    ts = row.last_test_at.strftime("%Y-%m-%d %H:%M:%S UTC") if row.last_test_at else ""
    return HTMLResponse(
        f'<div class="alert {status_class}">'
        f'{icon} <strong>{"OK" if ok else "FAIL"}</strong> — {detail}'
        f'<br><span class="text-small text-muted">Tested at {ts}</span>'
        f'</div>'
    )


@admin_router.post("/connections/{source}/mode", include_in_schema=False)
def admin_connections_mode(
    source: str,
    request: Request,
    mode: str = Form(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    session, redirect = _session_or_redirect(request, settings)
    if redirect:
        return redirect

    if source not in _SOURCE_META:
        return HTMLResponse('<div class="alert alert-error">Unknown source.</div>', status_code=400)

    if mode not in ("mock", "live"):
        return HTMLResponse('<div class="alert alert-error">Invalid mode.</div>', status_code=400)

    meta = _SOURCE_META[source]
    row = _get_or_create_source_connection(db, source)

    if mode == "live":
        if row.last_test_status != "ok":
            return HTMLResponse(
                '<div class="alert alert-error">'
                'Cannot switch to <strong>live</strong> — last connection test did not pass. '
                'Run a successful Test Connection first.'
                '</div>',
                status_code=422,
            )

    row.mode = mode
    db.commit()

    # Update in-memory registry so the API also picks up the new mode immediately
    from data_broker.connectors.registry import set_source_mode
    set_source_mode(source, mode)

    badge_cls = "badge-live" if mode == "live" else "badge-mock"
    toggle_label = "Switch to mock" if mode == "live" else "Switch to live"
    toggle_mode = "mock" if mode == "live" else "live"

    return HTMLResponse(
        f'<div class="alert alert-success">'
        f'<strong>{meta["label"]}</strong> is now in '
        f'<span class="badge {badge_cls}">{mode}</span> mode.'
        f'</div>'
        f'<div id="mode-badge-{source}" style="display:inline-block;margin-top:.5rem">'
        f'<span class="badge {badge_cls}">{mode}</span>'
        f'</div>'
        f'<form hx-post="/admin/connections/{source}/mode" hx-target="#mode-result-{source}" '
        f'hx-swap="innerHTML" style="display:inline;margin-left:.5rem">'
        f'<input type="hidden" name="mode" value="{toggle_mode}">'
        f'<button type="submit" class="btn btn-secondary btn-sm">{toggle_label}</button>'
        f'</form>'
    )


# ══════════════════════════════════════════════════════════════════════════════
# PORTAL — Home / Register
# ══════════════════════════════════════════════════════════════════════════════

@portal_router.get("", include_in_schema=False)
def portal_index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="portal/index.html",
        context={},
    )


@portal_router.post("/register", include_in_schema=False)
def portal_register(
    request: Request,
    new_client_id: str = Form(...),
    lawful_basis: str = Form(""),
    scope_level: str = Form("read"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    existing = db.query(ConsumerRegistration).filter_by(client_id=new_client_id).first()
    if existing:
        return HTMLResponse(
            f'<div class="alert alert-error">Client ID <code>{_esc(new_client_id)}</code> already exists. Choose a different ID.</div>',
            status_code=409,
        )

    if not new_client_id.replace("-", "").replace("_", "").isalnum() or len(new_client_id) < 4:
        return HTMLResponse(
            '<div class="alert alert-error">Client ID must be at least 4 alphanumeric characters (dashes/underscores allowed).</div>',
            status_code=400,
        )

    chosen_scopes = _PORTAL_SCOPE_PRESETS.get(scope_level, _PORTAL_SCOPE_PRESETS["read"])
    assurance_tier = 2 if scope_level == "read_pii" else 1
    generated_secret = secrets.token_urlsafe(32)

    register_consumer(
        db,
        new_client_id,
        client_secret=generated_secret,
        assurance_tier=assurance_tier,
        granted_scopes=chosen_scopes,
        rate_limit_per_minute=60,
        daily_quota=10000,
        lawful_basis=lawful_basis or "Self-registered via developer portal",
    )
    db.commit()

    scope_tags = "".join(f'<span class="scope-tag">{_esc(s)}</span>' for s in chosen_scopes)
    return HTMLResponse(f"""
<div class="alert alert-success">
  App registered! Save these credentials — the secret is shown <strong>once only</strong>.
</div>
<div class="card">
  <div class="card-title">Your Credentials</div>
  <div class="form-group">
    <label>client_id</label>
    <div class="secret-box">{_esc(new_client_id)}</div>
  </div>
  <div class="form-group">
    <label>client_secret (copy now)</label>
    <div class="secret-box">{_esc(generated_secret)}</div>
  </div>
  <div class="form-group">
    <label>Granted Scopes</label>
    <div class="scope-tags">{scope_tags}</div>
  </div>
  <p class="text-muted text-small">Assurance tier {_esc(str(assurance_tier))} &bull; 60 req/min &bull; token endpoint: <code>POST /oauth/token</code></p>
</div>
<p class="text-small text-muted" style="margin-top:0.75rem">
  Next: use these credentials in the <a href="/portal/try">API playground</a>.
</p>
""")


# ══════════════════════════════════════════════════════════════════════════════
# PORTAL — Try the API
# ══════════════════════════════════════════════════════════════════════════════

@portal_router.get("/try", include_in_schema=False)
def portal_try(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="portal/try.html",
        context={},
    )


@portal_router.post("/try/run", include_in_schema=False)
def portal_try_run(
    request: Request,
    try_client_id: str = Form(...),
    try_client_secret: str = Form(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    consumer = get_consumer(db, try_client_id)
    if consumer is None:
        return HTMLResponse('<div class="alert alert-error">Client not registered or inactive.</div>', status_code=401)

    if not verify_secret(consumer, try_client_secret):
        return HTMLResponse('<div class="alert alert-error">Invalid credentials.</div>', status_code=401)

    scopes = get_granted_scopes(consumer)
    token_data = issue_broker_token(try_client_id, scopes, settings)

    has_pii = "salesforce:contacts:read:pii" in scopes and consumer.assurance_tier >= 2
    can_read = "salesforce:contacts:read" in scopes

    token_info = {
        "token_type": token_data["token_type"],
        "expires_in": token_data["expires_in"],
        "scope": token_data["scope"],
        "assurance_tier": consumer.assurance_tier,
    }

    contacts_html = ""
    if can_read:
        vault = PiiVault(settings, db)
        contacts = db.query(Contact).filter(Contact.tombstoned.is_(False)).order_by(Contact.created_at).limit(5).all()
        rows = [_mask_contact(ct, has_pii, vault) for ct in contacts]
        contacts_json = json.dumps(
            [{"id": r["id"], "source": r["source"], "name": r["name"], "email": r["email"], "phone": r["phone"]} for r in rows],
            indent=2,
        )
        contacts_html = (
            '<div class="section-title" style="margin-top:1.5rem">GET /v1/contacts (first 5)</div>'
            f'<div class="json-view">{_esc(contacts_json)}</div>'
            '<p class="text-small text-muted" style="margin-top:0.5rem">'
            + ("PII <strong>visible</strong> — you hold <code>:pii</code> scope + tier 2"
               if has_pii
               else "PII <strong>masked</strong> — request <code>:pii</code> scope for plaintext")
            + "</p>"
        )
    else:
        contacts_html = '<div class="alert alert-warning">Your scopes do not include <code>salesforce:contacts:read</code>.</div>'

    return HTMLResponse(f"""
<div class="section-title">Token Issued</div>
<div class="json-view">{json.dumps(token_info, indent=2)}</div>
{contacts_html}
""")
