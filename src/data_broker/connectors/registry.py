"""
Config-driven connector registry — FR-11.
CONNECTOR_MODE=mock|live per source; swap is config, not code.

Mode resolution order (highest priority first):
  1. _mode_overrides[source] — set at runtime by admin UI mode toggle.
  2. settings.connector_mode_* — environment variables / .env file.

_mode_overrides is populated at startup from SourceConnection.mode (so mode
persists across restarts) and updated live when the operator toggles mode in
the admin UI.  reset_connectors() clears the cached connector so the next
call to get_connector() re-initialises with the new mode.
"""
from __future__ import annotations

import logging

from data_broker.config import Settings
from data_broker.connectors.genesys.connector import GenesysMockConnector
from data_broker.connectors.jira.connector import JiraMockConnector
from data_broker.connectors.m365.connector import M365MockConnector
from data_broker.connectors.salesforce.connector import SalesforceMockConnector

logger = logging.getLogger(__name__)

_connectors: dict = {}

# Runtime mode overrides — set by admin UI toggle; persisted in SourceConnection.mode.
_mode_overrides: dict[str, str] = {}

_SOURCES = ("salesforce", "genesys", "jira", "m365")

_MOCK_MAP = {
    "salesforce": SalesforceMockConnector,
    "genesys": GenesysMockConnector,
    "jira": JiraMockConnector,
    "m365": M365MockConnector,
}


def _live_map():
    """Lazy import live connectors so missing SDKs never break mock mode."""
    from data_broker.connectors.genesys.live import GenesysLiveConnector
    from data_broker.connectors.jira.live import JiraLiveConnector
    from data_broker.connectors.m365.live import M365LiveConnector
    from data_broker.connectors.salesforce.live import SalesforceLiveConnector

    return {
        "salesforce": SalesforceLiveConnector,
        "genesys": GenesysLiveConnector,
        "jira": JiraLiveConnector,
        "m365": M365LiveConnector,
    }


def init_connector_modes() -> None:
    """
    Load persisted modes from SourceConnection at app startup.

    Called from main.py lifespan so admin-toggled modes survive restarts.
    Safe to call even when source_connection table is empty.
    """
    try:
        from data_broker.database import get_session_factory
        from data_broker.models.db import SourceConnection

        factory = get_session_factory()
        with factory() as db:
            rows = db.query(SourceConnection).all()
            for row in rows:
                if row.mode and row.mode != "mock":
                    _mode_overrides[row.source] = row.mode
                    logger.info("Connector %r loaded from DB in %r mode", row.source, row.mode)
    except Exception as exc:
        logger.warning("init_connector_modes: could not load from DB: %s", exc)


def set_source_mode(source: str, mode: str) -> None:
    """
    Set the runtime mode for a source and clear its cached connector.
    Called by the admin UI mode toggle after writing to SourceConnection.
    """
    if mode == "mock":
        _mode_overrides.pop(source, None)
    else:
        _mode_overrides[source] = mode
    _connectors.pop(source, None)
    logger.info("Connector %r mode set to %r", source, mode)


def get_connector(source: str, settings: Settings):
    """Return the connector for the given source, based on config mode."""
    if source in _connectors:
        return _connectors[source]

    settings_mode_map = {
        "salesforce": settings.connector_mode_salesforce,
        "genesys": settings.connector_mode_genesys,
        "jira": settings.connector_mode_jira,
        "m365": settings.connector_mode_m365,
    }
    # _mode_overrides beats settings (persisted from DB via admin UI)
    mode = _mode_overrides.get(source) or settings_mode_map.get(source, "mock")

    if mode == "live":
        lm = _live_map()
        cls = lm.get(source)
        if cls is None:
            raise ValueError(f"Unknown source: {source!r}")
        connector = cls(settings)
        # Wrap with resilience layer (B1 + B2) when enabled (ADR-007)
        if settings.resilience_enabled:
            from data_broker.connectors.resilience import (  # noqa: PLC0415
                SOURCE_DEFAULTS,
                BreakerConfig,
                RateLimitConfig,
                ResilienceConfig,
                ResilientConnector,
            )
            base_cfg = SOURCE_DEFAULTS.get(source, ResilienceConfig())
            # Apply env-var capacity/rate overrides (zero means "use default")
            cap_override = getattr(settings, f"resilience_{source}_capacity", 0.0)
            rate_override = getattr(settings, f"resilience_{source}_refill_rate", 0.0)
            rl_cfg = RateLimitConfig(
                capacity=cap_override if cap_override > 0 else base_cfg.rate_limit.capacity,
                refill_rate=rate_override if rate_override > 0 else base_cfg.rate_limit.refill_rate,
            )
            cb_cfg = BreakerConfig(
                failure_threshold=settings.resilience_cb_failure_threshold,
                open_duration_secs=settings.resilience_cb_open_duration_secs,
            )
            cfg = ResilienceConfig(
                rate_limit=rl_cfg,
                breaker=cb_cfg,
                max_retries=settings.resilience_retry_max_attempts,
                base_delay_secs=settings.resilience_retry_base_delay_secs,
                max_delay_secs=settings.resilience_retry_max_delay_secs,
                jitter_factor=settings.resilience_retry_jitter_factor,
            )
            connector = ResilientConnector(connector, cfg)
            logger.info("Live connector %r wrapped with resilience layer", source)
        _connectors[source] = connector
        logger.info("Live connector instantiated for %r", source)
        return connector

    # Mock connectors
    cls = _MOCK_MAP.get(source)
    if cls is None:
        raise ValueError(f"Unknown source: {source!r}")

    connector = cls()
    _connectors[source] = connector
    return connector


def reset_connectors() -> None:
    """For testing and admin mode toggle — force re-initialization."""
    _connectors.clear()


def reset_all() -> None:
    """For testing — clear connectors AND mode overrides."""
    _connectors.clear()
    _mode_overrides.clear()
