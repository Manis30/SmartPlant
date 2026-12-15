from __future__ import annotations

import logging
import os
from datetime import timedelta
from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from app.core.config import get_settings
from app.core.time_utils import utcnow
from app.db.session import SessionLocal
from app.models import Notification, NotificationDelivery, PlantNotificationRoute

logger = logging.getLogger("smartplant.notifications")


def deliver_notification_batch(limit: int = 20) -> int:
    """Deliver queued Teams notices once; ambiguous outcomes are held for reconciliation, never blindly retried."""
    settings = get_settings()
    if not settings.enable_external_notifications:
        return 0

    now = utcnow()
    batch: list[dict[str, str]] = []
    with SessionLocal() as db:
        interrupted = db.scalars(
            select(NotificationDelivery).where(
                NotificationDelivery.status == "sending",
                NotificationDelivery.attempted_at_utc <= now - timedelta(minutes=2),
            )
        ).all()
        for delivery in interrupted:
            delivery.status = "unknown"
            delivery.error_category = "worker_interrupted_after_dispatch"

        rows = db.scalars(
            select(NotificationDelivery)
            .join(PlantNotificationRoute, PlantNotificationRoute.plant_id == NotificationDelivery.plant_id)
            .join(Notification, Notification.id == NotificationDelivery.notification_id)
            .where(
                NotificationDelivery.status == "queued",
                PlantNotificationRoute.enabled.is_(True),
                PlantNotificationRoute.provider == "teams",
            )
            .order_by(NotificationDelivery.created_at_utc, NotificationDelivery.id)
            .with_for_update(skip_locked=True)
            .limit(max(1, min(100, limit)))
        ).all()
        for delivery in rows:
            route = db.get(PlantNotificationRoute, delivery.plant_id)
            notification = db.get(Notification, delivery.notification_id)
            if not route or not notification:
                delivery.status = "failed"
                delivery.error_category = "route_or_notification_missing"
                continue
            secret_value = os.environ.get(route.webhook_env_var, "").strip()
            delivery.status = "sending"
            delivery.attempt_count += 1
            delivery.attempted_at_utc = now
            batch.append(
                {
                    "delivery_id": delivery.id,
                    "plant_id": delivery.plant_id,
                    "webhook": secret_value,
                    "subject": notification.subject,
                    "body": notification.body,
                    "roles": ", ".join(notification.target_roles or []),
                    "case_id": notification.case_id or "unassigned",
                }
            )
        db.commit()

    for item in batch:
        delivery_id = item["delivery_id"]
        webhook = item["webhook"]
        status = "unknown"
        response_code = None
        error_category = None
        parsed = urlparse(webhook)
        allowed_hosts = settings.notification_allowed_hosts_list
        if not webhook:
            status, error_category = "failed", "webhook_secret_unavailable"
        elif parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            status, error_category = "failed", "invalid_webhook_url"
        elif allowed_hosts and parsed.hostname.lower() not in allowed_hosts:
            status, error_category = "failed", "webhook_host_not_allowed"
        elif settings.app_env == "production" and parsed.hostname.lower() not in allowed_hosts:
            status, error_category = "failed", "production_webhook_host_not_allowed"
        else:
            try:
                response = httpx.post(
                    webhook,
                    json={
                        "text": (
                            f"SmartPlant | {item['subject']}\n"
                            f"Plant: {item['plant_id']} | Case: {item['case_id']}\n"
                            f"For: {item['roles']}\n{item['body']}\n"
                            f"Delivery ID: {delivery_id}"
                        )
                    },
                    timeout=httpx.Timeout(8.0, connect=3.0),
                    follow_redirects=False,
                )
                response_code = response.status_code
                if 200 <= response.status_code < 300:
                    status = "delivered"
                elif response.status_code < 500:
                    status, error_category = "rejected", f"http_{response.status_code}"
                else:
                    status, error_category = "unknown", f"http_{response.status_code}"
            except httpx.ConnectError:
                status, error_category = "failed", "connection_failed"
            except Exception as exc:
                status, error_category = "unknown", type(exc).__name__.lower()[:64]

        with SessionLocal() as db:
            delivery_row = db.get(NotificationDelivery, delivery_id)
            if not delivery_row:
                continue
            delivery_row.status = status
            delivery_row.response_code = response_code
            delivery_row.error_category = error_category
            if status == "delivered":
                delivery_row.delivered_at_utc = utcnow()
            db.commit()
        if status != "delivered":
            logger.warning(
                "Notification delivery did not confirm success (delivery_id=%s, status=%s, category=%s)",
                delivery_id,
                status,
                error_category,
            )
    return len(batch)
