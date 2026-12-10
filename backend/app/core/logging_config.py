import json
import logging
import sys
from datetime import datetime, timezone


class StructuredJsonFormatter(logging.Formatter):
    """Format logs as single-line JSON while redacting common credential keys."""

    REDACTED_KEYS = {"token", "password", "authorization", "domo_developer_token", "x-domo-developer-token"}

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "structured", None)
        if isinstance(extra, dict):
            for k, v in extra.items():
                payload[k] = "[REDACTED]" if k.lower() in self.REDACTED_KEYS else v
        if record.exc_info and record.exc_info[1]:
            payload["error_type"] = type(record.exc_info[1]).__name__
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger("smartplant")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(StructuredJsonFormatter())
        root.addHandler(handler)
    root.propagate = False
