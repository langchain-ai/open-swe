"""The choices an ACP session offers, as the dashboard's composer offers them: the
repository and visibility a new thread starts with, and the model each message runs on."""

import logging
from dataclasses import dataclass, replace
from typing import Final, Literal

from fastapi import HTTPException
from pydantic import JsonValue

from acp import RequestError
from acp.schema import SessionConfigOptionSelect, SessionConfigSelectOption
from openswe.dashboard.options import ModelOption, available_requested_models
from openswe.dashboard.settings import get_settings
from openswe.github.repos import RepoListing
from openswe.threads.identity import ThreadIdentity

logger = logging.getLogger(__name__)

REPO: Final = "repository"
VISIBILITY: Final = "visibility"
MODEL: Final = "model"
EFFORT: Final = "effort"
NO_REPO: Final = "none"
AUTO: Final = "auto"

type Visibility = Literal["private", "workspace"]


@dataclass(frozen=True)
class SessionChoices:
    """What one session's next message is sent with. ``model_changed`` says the model was
    chosen since the thread's last message, which a follow-up then switches to."""

    repo: str | None
    visibility: Visibility
    model: str
    effort: str | None
    model_changed: bool = False


class SessionOptions:
    """The repositories, models and efforts one person may choose from.

    Auto, which leaves the model to Robin's routing, is always a choice and the default
    unless the person picked a default model. Specific models are offered only while the
    deployment's model picker is on, as the dashboard offers them."""

    def __init__(
        self,
        *,
        repos: list[str],
        models: dict[str, ModelOption],
        default_repo: str | None,
        default_model: str | None,
        default_effort: str | None,
    ) -> None:
        self.repos = repos
        self.models = models
        self.default_repo = default_repo if default_repo in repos else None
        if default_model in models and default_effort is not None:
            self.default_model, self.default_effort = default_model, default_effort
        else:
            self.default_model, self.default_effort = AUTO, None

    @classmethod
    async def for_person(cls, login: str, *, repos: bool) -> SessionOptions:
        """What ``login`` may choose now; with ``repos``, for a thread not started yet,
        the repositories too."""
        settings = await get_settings()
        picker = settings.get("model_selection_enabled") is True
        identity = ThreadIdentity(login)
        model, effort = await identity.personal_model_choice(settings)
        default_repo = settings.get("default_repo")
        return cls(
            repos=await cls._repos(identity) if repos else [],
            models=available_requested_models(fable_enabled=settings.fable_enabled)
            if picker
            else {},
            default_repo=default_repo if isinstance(default_repo, str) else None,
            default_model=model,
            default_effort=effort,
        )

    @staticmethod
    async def _repos(identity: ThreadIdentity) -> list[str]:
        """The repositories a new thread may work on; none for a person who hasn't linked
        GitHub, or whose GitHub sign-in has lapsed, who can still start one without."""
        if identity.github_login is None:
            return []
        try:
            names = await RepoListing(identity.github_login).full_names()
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            logger.warning(
                "No repositories for an ACP session: GitHub sign-in needed",
                extra={"login": identity.github_login},
            )
            return []
        return sorted(names, key=str.lower)

    def defaults(self) -> SessionChoices:
        return SessionChoices(
            repo=self.default_repo,
            visibility="private",
            model=self.default_model,
            effort=self.default_effort,
        )

    def of_thread(self, metadata: dict[str, JsonValue]) -> SessionChoices:
        """The choices a thread that has started is on; its repository and visibility
        are its own for good."""
        model, effort = metadata.get("model"), metadata.get("effort")
        # A thread not pinned to a model is on Auto, whatever new threads start on.
        defaults = replace(self.defaults(), model=AUTO, effort=None)
        if (
            metadata.get("model_selection") == "explicit"
            and isinstance(model, str)
            and model in self.models
        ):
            chosen_effort = (
                effort if isinstance(effort, str) else self.models[model]["default_effort"]
            )
            defaults = replace(defaults, model=model, effort=chosen_effort)
        return defaults

    def config_options(
        self, choices: SessionChoices, *, started: bool
    ) -> list[SessionConfigOptionSelect]:
        """The session's options; a thread that has started keeps its repository and
        visibility, so those are offered only before its first message."""
        options: list[SessionConfigOptionSelect] = []
        if not started:
            options.append(
                SessionConfigOptionSelect(
                    type="select",
                    id=REPO,
                    name="Repository",
                    description="The repository Robin works on in its sandbox",
                    current_value=choices.repo or NO_REPO,
                    options=[
                        SessionConfigSelectOption(value=NO_REPO, name="No repository"),
                        *(SessionConfigSelectOption(value=repo, name=repo) for repo in self.repos),
                    ],
                )
            )
            options.append(
                SessionConfigOptionSelect(
                    type="select",
                    id=VISIBILITY,
                    name="Visibility",
                    current_value=choices.visibility,
                    options=[
                        SessionConfigSelectOption(
                            value="private", name="Private", description="Only you can see it"
                        ),
                        SessionConfigSelectOption(
                            value="workspace",
                            name="Workspace",
                            description="Everyone in your workspace can see it",
                        ),
                    ],
                )
            )
        model_values = [
            SessionConfigSelectOption(value=AUTO, name="Auto", description="Robin picks"),
            *(
                SessionConfigSelectOption(value=model["id"], name=model["label"])
                for model in self.models.values()
            ),
        ]
        options.append(
            SessionConfigOptionSelect(
                type="select",
                id=MODEL,
                name="Model",
                category="model",
                current_value=choices.model,
                options=model_values,
            )
        )
        model = self.models.get(choices.model)
        if model is not None and choices.effort is not None and len(model["efforts"]) > 1:
            options.append(
                SessionConfigOptionSelect(
                    type="select",
                    id=EFFORT,
                    name="Effort",
                    category="thought_level",
                    current_value=choices.effort,
                    options=[
                        SessionConfigSelectOption(value=effort, name=effort.capitalize())
                        for effort in model["efforts"]
                    ],
                )
            )
        return options

    def chosen(
        self, choices: SessionChoices, config_id: str, value: str, *, started: bool
    ) -> SessionChoices:
        """``choices`` with ``config_id`` set to ``value``; an option or value this session
        doesn't offer is refused."""
        if config_id == REPO and not started:
            if value == NO_REPO:
                return replace(choices, repo=None)
            if value in self.repos:
                return replace(choices, repo=value)
        elif config_id == VISIBILITY and not started:
            if value == "private" or value == "workspace":
                return replace(choices, visibility=value)
        elif config_id == MODEL:
            if value == AUTO:
                return replace(choices, model=AUTO, effort=None, model_changed=True)
            if (model := self.models.get(value)) is not None:
                effort = choices.effort if choices.effort in model["efforts"] else None
                return replace(
                    choices,
                    model=value,
                    effort=effort or model["default_effort"],
                    model_changed=True,
                )
        elif config_id == EFFORT:
            model = self.models.get(choices.model)
            if model is not None and value in model["efforts"]:
                return replace(choices, effort=value, model_changed=True)
        raise RequestError.invalid_params({"configId": config_id, "value": value})

    @staticmethod
    def configurable(choices: SessionChoices, *, first: bool) -> dict[str, JsonValue]:
        """The run's configurable keys for a message sent with ``choices``, as the
        dashboard's composer sends them; ``first`` for the message that starts the
        thread."""
        configurable: dict[str, JsonValue] = {}
        if first:
            if choices.repo is None:
                configurable["repo_explicitly_none"] = True
            else:
                configurable["repo"] = choices.repo
            configurable["thread_type"] = choices.visibility
        elif not choices.model_changed:
            return configurable
        if choices.model == AUTO or choices.effort is None:
            configurable["model_selection"] = "auto"
        else:
            configurable["agent_model_id"] = choices.model
            configurable["agent_effort"] = choices.effort
            configurable["model_selection"] = "explicit"
        if not first:
            configurable["model_selection_changed"] = True
        return configurable
