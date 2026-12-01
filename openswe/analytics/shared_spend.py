"""Robin's own gateway key's spend against its cap, sampled every few minutes.

Reviews, system threads and channels' own runs call models on Robin's gateway key, so
when its spend cap runs out, they all fail at once. The gateway only blocks at the cap
and can't warn before it, so Robin logs the policy's spend for a Datadog monitor
(``deployments/modules/datadog/robin_monitors/gateway_spend.tf``) to warn on.
"""

import logging
from datetime import UTC, datetime
from typing import Final

import httpx2
from pydantic import ValidationError
from runtime_api.models import gateway_api_key

from openswe.analytics.gateway import SpendPolicy
from openswe.config import ENV
from openswe.jobs.queue import Job
from openswe.utils.http_pool import pooled_transport

logger = logging.getLogger(__name__)

SAMPLE_JOB: Final = "gateway_spend_sample"
SAMPLE_SCHEDULE: Final = "*/5 * * * *"


class SharedKeySpend:
    @staticmethod
    async def sample(_job: Job) -> None:
        """Log each window of the policy's spend, for alerts before the cap blocks."""
        policy_id = ENV.GATEWAY_SPEND_POLICY_ID.optional()
        key = gateway_api_key()
        if not (policy_id and key):
            return
        url = f"{ENV.LANGSMITH_ENDPOINT.get().rstrip('/')}/api/v1/platform/gateway-policies/{policy_id}"
        try:
            async with httpx2.AsyncClient(
                timeout=httpx2.Timeout(15.0, connect=5.0), transport=pooled_transport()
            ) as client:
                response = await client.get(url, headers={"x-api-key": key})
            response.raise_for_status()
            policy = SpendPolicy.model_validate(response.json())
            windows = await policy.usage()
        except (httpx2.HTTPError, ValidationError, ValueError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx2.HTTPStatusError) else None
            logger.warning(
                "Gateway spend sample failed",
                extra={
                    "gateway_spend_policy_id": policy_id,
                    "error_type": type(exc).__name__,
                    "status_code": status,
                },
            )
            return
        for window in windows:
            spend = window.spend_usd
            if spend is None and policy.enabled:
                continue
            used = 0.0
            if policy.enabled and spend is not None:
                used = float(spend / window.limit_usd * 100) if window.limit_usd else 100.0
            logger.info(
                "Gateway spend",
                extra={
                    "gateway_spend_policy_id": policy.id,
                    "gateway_spend_policy_enabled": policy.enabled,
                    "gateway_spend_window": window.window,
                    "gateway_spend_providers": ",".join(sorted(window.providers)),
                    "gateway_spend_usd": float(spend) if spend is not None else None,
                    "gateway_spend_limit_usd": float(window.limit_usd),
                    "gateway_spend_used_pct": round(used, 2),
                    "gateway_spend_resets_at": (
                        window.resets_at.isoformat() if window.resets_at else None
                    ),
                    "gateway_spend_sampled_at": datetime.now(UTC).isoformat(),
                },
            )
