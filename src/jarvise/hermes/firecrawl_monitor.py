"""Scheduled Firecrawl credit monitor for jobs."""

from __future__ import annotations

import logging

from jarvise.hermes.firecrawl_policy import acknowledge_firecrawl_alert, monitor_firecrawl_credits
from jarvise_notify import notify_firecrawl_credit

logger = logging.getLogger(__name__)


def run_hermes_firecrawl_monitor_body() -> dict:
    status = monitor_firecrawl_credits()
    if status.get("disabled"):
        logger.info("hermes firecrawl monitor: disabled (%s)", status.get("reason"))
        return status
    if not status.get("ok"):
        logger.warning("hermes firecrawl monitor: read failed reason=%s", status.get("error"))
        status["telegram_sent"] = False
        return status
    alert = status.get("alert")
    telegram_sent = False
    if alert in {"low", "ok"}:
        sent = notify_firecrawl_credit(kind=str(alert), remaining=status.get("remaining"))
        if sent is True:
            month = status.get("month")
            if isinstance(month, str):
                acknowledge_firecrawl_alert(month, str(alert))
            telegram_sent = True
    status["telegram_sent"] = telegram_sent
    return status
