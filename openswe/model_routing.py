"""The model experiment's arms: which tier a person's thread on Auto runs on."""

import hashlib
from collections.abc import Mapping
from typing import Final, Literal

from openswe.agent_api.connections import SENDER_USER_KEY
from openswe.run_config import RunConfig
from openswe.trace_metadata import RunOrigin

ModelTier = Literal["balanced", "performance"]


class RoutingArm:
    """Which arm of the model experiment a thread runs on, by a stable hash of its id."""

    # The share of split-experiment threads that run on Performance; the rest run on Balanced.
    PERFORMANCE_SHARE: Final = 0.5
    # Sources no person starts: automations and API runs.
    AUTOMATED_SOURCES: Final = frozenset({"schedule", "api"})

    @classmethod
    def on_performance(cls, thread_id: str) -> bool:
        """Whether the thread hashes into the Performance share."""
        digest = hashlib.sha256(thread_id.encode()).hexdigest()
        return int(digest[:8], 16) / float(0xFFFF_FFFF) < cls.PERFORMANCE_SHARE

    @classmethod
    def tier(cls, thread_id: str) -> ModelTier:
        """The tier the thread hashes into."""
        return "performance" if cls.on_performance(thread_id) else "balanced"

    @classmethod
    def tool_mode(cls, thread_id: str) -> Literal["default", "traditional"]:
        """Assign tool modes independently of the model-routing experiment."""
        digest = hashlib.sha256(f"tool-mode-v1:{thread_id}".encode()).digest()
        return "default" if digest[0] < 128 else "traditional"

    @classmethod
    def automated(cls, cfg: RunConfig) -> bool:
        """Whether an automation, an API client or a Slack bot started the run."""
        return (
            cfg.source in cls.AUTOMATED_SOURCES
            or cfg.schedule_id is not None
            or bool(cfg.slack_thread and cfg.slack_thread.triggering_bot_id)
        )

    @classmethod
    def skips_routing(cls, cfg: RunConfig) -> bool:
        """Whether an API client or Slack bot started the run (automations may use Auto)."""
        return cfg.source == "api" or bool(cfg.slack_thread and cfg.slack_thread.triggering_bot_id)

    @classmethod
    def person_started(cls, cfg: RunConfig, run_metadata: Mapping[str, object]) -> bool:
        """Whether a person's own message on Slack or the dashboard started the run.

        Not an automation (a person's own included), an API client, a Slack bot, a GitHub
        event, another thread's relay or Robin's own wakeup. ``SENDER_USER_KEY`` is the
        backend's word for who sent it, stamped before the run's prompt exists: MDA's Slack
        channel writes a Slack turn's prompt only after the run starts.
        """
        return (
            bool(run_metadata.get(SENDER_USER_KEY))
            and cfg.origin in (RunOrigin.SLACK, RunOrigin.DASHBOARD)
            and not cls.automated(cfg)
            and not cfg.eval
        )
