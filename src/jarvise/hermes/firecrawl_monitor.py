"""Scheduled Firecrawl credit monitor for jobs."""

from __future__ import annotations

import logging

from jarvise.hermes.firecrawl_policy import monitor_firecrawl_credits
from jarvise_notify import notify_firecrawl_credit

logger = logging.getLogger(__name__)


def run_hermes_firecrawl_monitor_body() -> dict:
    status = monitor_firecrawl_credits()
    if status.get("disabled"):
        logger.info("hermes firecrawl monitor: disabled (%s)", status.get("reason"))
        return status
    alert = status.get("alert")
    telegram_sent = False
    if alert == "low":
        telegram_sent = notify_firecrawl_credit(kind="low", remaining=status.get("remaining"))
    elif alert == "ok":
        telegram_sent = notify_firecrawl_credit(kind="ok", remaining=status.get("remaining"))
    status["telegram_sent"] = telegram_sent
    return status
