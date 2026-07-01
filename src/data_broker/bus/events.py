"""
In-process pub/sub event bus.
Prototype maps to Azure Service Bus + Event Grid.
Event taxonomy per ADR-001: contact.changed | interaction.changed | contact.erased
"""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ChangeEvent:
    event_type: str  # e.g. "contact.changed"
    entity_type: str  # "contact" | "interaction"
    entity_id: str
    source: str
    payload: dict[str, Any] = field(default_factory=dict)
    occurred_at: datetime = field(default_factory=datetime.utcnow)


Handler = Callable[[ChangeEvent], None]


class EventBus:
    """
    Simple in-process publish/subscribe bus.
    Consumers subscribe to topic strings (exact match or '*' wildcard).
    Production: replace with Azure Service Bus client.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._emitted: list[ChangeEvent] = []  # for testing / introspection

    def subscribe(self, topic: str, handler: Handler) -> None:
        self._handlers[topic].append(handler)
        logger.debug("Subscribed handler to topic %s", topic)

    def publish(self, event: ChangeEvent) -> None:
        self._emitted.append(event)
        logger.info("Event published: %s entity=%s", event.event_type, event.entity_id)
        for handler in self._handlers.get(event.event_type, []):
            try:
                handler(event)
            except Exception:
                logger.exception("Event handler error for topic %s", event.event_type)
        for handler in self._handlers.get("*", []):
            try:
                handler(event)
            except Exception:
                logger.exception("Wildcard event handler error")

    def last_events(self, n: int = 10) -> list[ChangeEvent]:
        return list(self._emitted[-n:])

    def clear(self) -> None:
        """For testing."""
        self._emitted.clear()


# Module-level singleton (swappable in tests)
_bus: EventBus | None = None


def get_bus() -> EventBus:
    global _bus
    if _bus is None:
        _bus = EventBus()
    return _bus


def set_bus(bus: EventBus) -> None:
    global _bus
    _bus = bus
