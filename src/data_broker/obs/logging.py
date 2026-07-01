"""
B6 — Structured JSON logging (ADR-010 §1).

Installs a stdlib JSON formatter on the root logger.
No external dependencies — stdlib json + logging only.

PII safety: log records must never contain PII field values.
The formatter emits structured fields; callers must not pass PII in message/args.
"""
from __future__ import annotations

import json
import logging
import sys


class _JsonFormatter(logging.Formatter):
    """Emit each log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        log_obj: dict = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Propagate correlation_id / request_id if bound via LogRecord.correlation_id
        for extra_key in ("correlation_id", "request_id", "tenant_id", "consumer_client_id"):
            val = getattr(record, extra_key, None)
            if val:
                log_obj[extra_key] = val

        if record.exc_info:
            log_obj["exc_info"] = self.formatException(record.exc_info)

        return json.dumps(log_obj, ensure_ascii=False)


def setup_json_logging(level: int = logging.INFO) -> None:
    """
    Replace the root logger's handlers with a JSON-to-stdout handler.
    Safe to call multiple times (idempotent — checks for existing JsonFormatter).
    """
    root = logging.getLogger()

    # Check if already installed
    for handler in root.handlers:
        if isinstance(handler.formatter, _JsonFormatter):
            return

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root.handlers = [handler]
    root.setLevel(level)
