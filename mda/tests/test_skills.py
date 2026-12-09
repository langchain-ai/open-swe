from pathlib import Path
from typing import cast

import pytest
from deepagents.backends import FilesystemBackend
from deepagents.middleware.skills import SkillsMiddleware, SkillsState
from langchain.agents.middleware.types import AgentState, ModelRequest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import SystemMessage
from langgraph.runtime import Runtime
from rt.skills import RunSkillsMiddleware

LONG_LEAD = (
    "Refresh the tracker in Notion from the last week of Slack and Gong call transcripts in"
    " BigQuery, then post a short per-cloud summary with follow-ups for every account owner"
    " and anyone else who asked"
)


def _skill(root: Path, source: str, directory: str, description: str, name: str = "") -> None:
    path = root / source / directory
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {name or directory}\ndescription: {description}\n---\nInstructions\n"
    )


async def _prompt(root: Path) -> str:
    middleware = RunSkillsMiddleware(FilesystemBackend(root_dir=str(root), virtual_mode=True))
    state: SkillsState = {"messages": [], "skills_metadata": None}
    update = await middleware.abefore_agent(state, Runtime(), {})
    assert update is not None
    request = ModelRequest(
        model=FakeListChatModel(responses=["done"]),
        messages=[],
        system_message=SystemMessage("Base"),
        state=cast(AgentState, {**state, **update}),
    )
    prompt = middleware.modify_request(request).system_message
    assert prompt is not None
    return prompt.text


async def test_skills_are_grouped_under_their_source_with_one_path_rule(tmp_path: Path) -> None:
    _skill(tmp_path, "my-skills", "deploy", "Personal deploy steps.")
    _skill(tmp_path, "organization-skills", "deploy", "Organization deploy steps.")
    _skill(tmp_path, "organization-skills", "triage", "Triage an alert.")
    _skill(tmp_path, "skills", "baby-sit", "Watch a pull request.")

    prompt = await _prompt(tmp_path)

    # Fails if deepagents stops calling the overridden formatters or changes how `path` is
    # built, which would put every skill in the explicit-path group.
    assert "for full instructions" not in prompt
    assert "Instructions: `" not in prompt
    assert "`<source directory><name>/SKILL.md` unless the entry gives an `Instructions:`" in prompt
    assert "highest priority first: `/skills/`, `/organization-skills/`, `/my-skills/`" in prompt
    # The higher-priority source's copy is the only one listed, under its own directory.
    assert "Personal deploy steps." not in prompt
    assert (
        "`/organization-skills/`\n"
        "- **deploy**: Organization deploy steps.\n"
        "- **triage**: Triage an alert.\n\n"
        "`/skills/`\n"
        "- **baby-sit**: Watch a pull request."
    ) in prompt
    assert "`/my-skills/`\n" not in prompt


async def test_a_skill_named_unlike_its_directory_names_its_path(tmp_path: Path) -> None:
    _skill(tmp_path, "skills", "old-dir", "Renamed skill.", name="renamed")

    prompt = await _prompt(tmp_path)

    assert (
        "Skills not stored under their name; read each one's `Instructions:` path:\n"
        "- **renamed**: Renamed skill. Instructions: `/skills/old-dir/SKILL.md`"
    ) in prompt
    assert "`/skills/`\n-" not in prompt
    assert "the `Instructions:` path if its entry gives one" in prompt


def test_overridden_deepagents_formatters_still_exist() -> None:
    # RunSkillsMiddleware overrides these private deepagents methods; a rename upstream would
    # silently bring back the long listing.
    assert {"_format_skills_locations", "_format_skills_list"} <= vars(SkillsMiddleware).keys()


async def test_no_skills_keeps_the_empty_listing(tmp_path: Path) -> None:
    prompt = await _prompt(tmp_path)

    assert "(No skills available yet." in prompt


@pytest.mark.parametrize(
    ("description", "summary"),
    [
        ("Short.\nStill short.", "Short. Still short."),
        (
            f"Triage a BYOC alert. {LONG_LEAD}. Use for a Triggered alert.",
            "Triage a BYOC alert. Use for a Triggered alert.",
        ),
        (
            f"{LONG_LEAD}.",
            "Refresh the tracker in Notion from the last week of Slack and Gong call transcripts"
            " in BigQuery…",
        ),
        (
            f"{LONG_LEAD}. Use when someone asks for the weekly tracker refresh.",
            "Refresh the tracker in Notion from the last week of Slack and Gong call transcripts"
            " in BigQuery… Use when someone asks for the weekly tracker refresh.",
        ),
        (
            "Answer whether a PR has shipped to prod or a self-hosted release. Read when someone"
            " asks if a PR is in prod, has shipped, made the release, or reached self-hosted.",
            "Answer whether a PR has shipped to prod or a self-hosted release. Read when someone"
            " asks if a PR is in prod, has shipped, made the release…",
        ),
        (
            "Triage access requests, e.g. expired contractor invitations or failed SSO"
            " enrollment, by comparing the requester's account state with the workspace's"
            " current access policy and recording the reason for each decision.",
            "Triage access requests, e.g. expired contractor invitations or failed SSO enrollment…",
        ),
        (
            f"Use when a skill applies. {LONG_LEAD}.",
            "Use when a skill applies.",
        ),
    ],
)
def test_descriptions_are_cut_to_one_line(description: str, summary: str) -> None:
    cut = RunSkillsMiddleware._one_line(description)  # noqa: SLF001

    assert cut == summary
    assert len(cut) <= 160
