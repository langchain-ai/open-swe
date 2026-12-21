from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from deepagents.backends import FilesystemBackend
from deepagents.backends.protocol import FileUploadResponse, WriteResult
from fastapi import HTTPException

from openswe.skill_store.routes import api_list_organization_skills
from openswe.skill_store.store import (
    HubSkills,
    SkillCreate,
    SkillFiles,
    SkillUpdate,
    create_skill,
    list_skills,
    update_skill,
)
from openswe.tools.organization_skills import save_organization_skill
from openswe.users import User


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("ROBIN_ORG_SKILLS_HUB_PREFIX", raising=False)
    monkeypatch.delenv("ROBIN_SKILLS_HUB_PREFIX", raising=False)
    monkeypatch.setenv("OPENSWE_ENV", "production")
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key")
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", str(UUID(int=1)))
    monkeypatch.setattr("openswe.skill_store.store.Client", MagicMock())

    def backend(repo: str, **kwargs: object) -> FilesystemBackend:
        root = tmp_path / repo.removeprefix("-/")
        root.mkdir(exist_ok=True)
        return FilesystemBackend(root_dir=str(root), virtual_mode=True)

    monkeypatch.setattr("deepagents.backends.context_hub.ContextHubBackend", backend)
    return tmp_path


async def test_skill_crud_is_scoped_to_its_owner_and_preserves_support_files(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, other = (MagicMock(spec=User, id=UUID(int=value)) for value in (2, 3))
    body = SkillCreate(name="review", description="Review changes", instructions="Read the diff")
    saved = await create_skill("owner", body, user=owner)
    broken = hub / f"robin-skills-user-{owner.id}" / "made-by-hand" / "SKILL.md"
    broken.parent.mkdir()
    broken.write_text("No frontmatter")
    assert (await list_skills("owner", limit=100, offset=0, user=owner))["items"] == [saved]
    assert (await list_skills("other", limit=100, offset=0, user=other))["items"] == []
    support = hub / f"robin-skills-user-{owner.id}" / "review" / "reference.md"
    support.write_text("Keep this")
    await update_skill("owner", "review", SkillUpdate(description="Updated"), user=owner)
    assert support.read_text() == "Keep this"
    async with HubSkills.open(owner.id) as skills:
        assert (await skills.get("review"))["description"] == "Updated"
        await skills.delete(" review ")
        assert await skills.get("review") is None
    async with HubSkills.open() as skills:
        await skills.save(body, create=True)
    assert (hub / "robin-skills" / "review" / "SKILL.md").is_file()
    assert (await api_list_organization_skills(limit=100, cursor=None))["read_only"] is False
    monkeypatch.setenv("OPENSWE_ENV", "staging")
    async with HubSkills.open() as skills:
        assert await skills.get("review") is None
    monkeypatch.setenv("ROBIN_ORG_SKILLS_HUB_PREFIX", "robin-skills")
    assert (await api_list_organization_skills(limit=100, cursor=None))["read_only"] is True
    async with HubSkills.open() as skills:
        assert (await skills.get("review"))["description"] == "Review changes"
        with pytest.raises(HTTPException) as edit:
            await skills.save(body.model_copy(update={"description": "Changed"}), create=False)
        assert edit.value.status_code == 403
        with pytest.raises(HTTPException) as delete:
            await skills.delete("review")
        assert delete.value.status_code == 403
        assert (await skills.get("review"))["description"] == "Review changes"
    await create_skill("owner", body, user=owner)
    assert (hub / f"robin-skills-staging-user-{owner.id}" / "review" / "SKILL.md").is_file()


async def test_skill_files_are_written_beside_skill_md_and_stay_inside_its_folder(
    hub: Path,
) -> None:
    async with HubSkills.open() as skills:
        await skills.save(
            SkillCreate(name="review", description="Review"),
            create=True,
            files=SkillFiles(files={"scripts/check.sh": "echo ok"}),
        )
        assert (hub / "robin-skills" / "review" / "scripts" / "check.sh").read_text() == "echo ok"
        rejected = [FileUploadResponse(path="/review/ref.md", error="invalid_path")]
        with (
            patch.object(skills.backend, "aupload_files", AsyncMock(return_value=rejected)),
            pytest.raises(HTTPException),
        ):
            await skills.save(
                SkillCreate(name="review", description="Updated"),
                create=False,
                files=SkillFiles(files={"ref.md": "Notes"}),
            )
        assert (await skills.get("review"))["description"] == "Review"
    for path in ("../x", "/etc/passwd", "a//b", "SKILL.md", "a\\b", "./x", "e\u0301.md", "a:b"):
        with pytest.raises(ValueError, match="Invalid skill file path"):
            SkillFiles(files={path: "x"})


async def test_a_new_skill_holds_only_its_own_files_after_a_delete_or_a_failed_create(
    hub: Path,
) -> None:
    folder = hub / "robin-skills" / "review"
    review = SkillCreate(name="review", description="Review")
    old = SkillFiles(files={"scripts/old.sh": "echo old"})
    async with HubSkills.open() as skills:
        await skills.save(review, create=True, files=old)
        await skills.delete("review")
        assert not folder.exists(), "deleting a skill left its files behind"
        failed = WriteResult(error="Hub unavailable")
        with (
            patch.object(skills.backend, "awrite", AsyncMock(return_value=failed)),
            pytest.raises(HTTPException),
        ):
            await skills.save(review, create=True, files=old)
        await skills.save(
            review, create=True, files=SkillFiles(files={"scripts/new.sh": "echo new"})
        )
    kept = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())
    assert kept == ["SKILL.md", "scripts/new.sh"], "a new skill kept an earlier one's files"


async def test_a_skill_saved_with_windows_line_endings_can_be_edited() -> None:
    from deepagents.backends.context_hub import ContextHubBackend
    from langsmith import Client
    from langsmith.schemas import AgentContext, FileEntry

    client = MagicMock(spec=Client)
    client.pull_agent.return_value = AgentContext(
        commit_id=UUID(int=1),
        commit_hash="1" * 64,
        files={
            "review/SKILL.md": FileEntry(
                content="---\r\nname: review\r\ndescription: Review\r\n---\r\n\r\nRead the diff\r\n"
            )
        },
    )
    client.push_agent.return_value = f"https://smith.invalid/context/robin-skills/{'2' * 64}"
    skills = HubSkills(ContextHubBackend("-/robin-skills", client=client), None)
    await skills.save(
        SkillCreate(name="review", description="Updated", instructions="Read the diff"),
        create=False,
    )
    [pushed] = client.push_agent.call_args.kwargs["files"].values()
    assert "description: Updated" in pushed.content.splitlines()


@pytest.mark.usefixtures("registry_db")
async def test_save_organization_skill_requires_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFIGURED_ADMINS", "ramonn")
    with patch(
        "openswe.run_config.get_config",
        return_value={"configurable": {"github_login": "someone-else"}},
    ):
        assert (await save_organization_skill("deslop", "Minimize diffs"))["ok"] is False


@pytest.mark.usefixtures("hub")
async def test_a_skill_description_reads_back_as_saved() -> None:
    # JSON quoting garbles emoji, and YAML reads a literal U+0085 back as a line break.
    body = SkillCreate(name="review", description="Review 🔍\x85then approve")
    async with HubSkills.open() as skills:
        await skills.save(body, create=True)
        saved = await skills.get("review")
    assert saved is not None and saved["description"] == body.description


@pytest.mark.parametrize(
    ("scope", "allowed"),
    [
        ("owner", True),
        ("dm", True),
        ("public", False),
        ("sole-writer", False),
        ("channel", False),
        ("other-actor", False),
        ("wrong-user-id", False),
        ("automation", False),
        ("reviewer", False),
        ("system-owner", False),
        ("unlinked", True),
    ],
)
async def test_personal_skills_require_saved_private_owner_every_run(
    monkeypatch: pytest.MonkeyPatch, scope: str, allowed: bool
) -> None:
    from openswe.agent_api.run_kinds import RunKind
    from openswe.skill_store.run_skills import RunSkillStores
    from openswe.utils.json_types import JsonObject

    user = MagicMock(spec=User, id=UUID(int=2))
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=user))
    monkeypatch.setattr(User, "get", AsyncMock(return_value=user))
    config: JsonObject = {
        "thread_id": "thread-private",
        "github_login": "octocat",
        "user_id": str(user.id),
        "source": "dashboard",
    }
    metadata: JsonObject = {"owner_login": "octocat", "visibility": "private"}
    if scope in {"public", "sole-writer"}:
        metadata["visibility"] = "public"
        metadata["sole_writer_id"] = str(user.id)
    elif scope == "other-actor":
        config["github_login"] = "other"
    elif scope == "wrong-user-id":
        config["user_id"] = str(UUID(int=3))
    elif scope == "automation":
        config["schedule_id"] = "schedule"
    elif scope == "system-owner":
        metadata["owner_type"] = "system"
    elif scope in {"dm", "channel"}:
        metadata["source_context"] = {
            "slack_thread": {"channel_id": "D1" if scope == "dm" else "C1", "thread_ts": "1.0"}
        }
    elif scope == "unlinked":
        config["github_linked"] = False
        metadata["owner_login"] = f"user:{user.id}"
    monkeypatch.setattr(
        "openswe.skill_store.run_skills.read_thread", AsyncMock(return_value={"metadata": metadata})
    )
    stores = await RunSkillStores.for_run({"configurable": config})
    if scope == "reviewer":
        stores = await RunKind().skills({"configurable": config})
        allowed = False
    listed = await stores.listed()
    assert listed.organization_repo == HubSkills.repo()
    assert listed.personal_repo == (HubSkills.repo(user.id) if allowed else None)
    if allowed:
        metadata["visibility"] = "public"
        resumed = await RunSkillStores.for_run({"configurable": config})
        assert (await resumed.listed()).personal_repo is None


async def test_creator_input_automation_can_read_its_owners_skills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.run_auth import RunAuth
    from openswe.run_config import RunConfig
    from openswe.skill_store.run_skills import RunSkillStores

    owner = UUID(int=2)
    cfg = RunConfig(
        thread_id="automation",
        source="schedule",
        schedule_id="schedule",
        invocation_id="kickoff",
        automation_invocation_id="kickoff",
        user_id=str(owner),
    )
    config = {"configurable": cfg.dump()}
    metadata = {
        "visibility": "private",
        "owner_type": "user",
        "source": "schedule",
        "schedule_id": "schedule",
        "owner_user_id": str(owner),
        "automation_creator_user_id": str(owner),
        "automation_input": "creator",
    }
    monkeypatch.setattr(
        "openswe.skill_store.run_skills.read_thread", AsyncMock(return_value={"metadata": metadata})
    )
    auth = RunAuth.of(cfg, thread=metadata, run_metadata={"acting_user_id": str(owner)})
    assert (await (await RunSkillStores.for_run(config)).listed()).personal_repo is None
    with RunAuth.bind(auth):
        assert (
            await (await RunSkillStores.for_run(config)).listed()
        ).personal_repo == HubSkills.repo(owner)
        follow_up = {"configurable": {**cfg.dump(), "invocation_id": "follow-up"}}
        assert (await (await RunSkillStores.for_run(follow_up)).listed()).personal_repo is None
        metadata["automation_has_attached_skill"] = True
        assert (await (await RunSkillStores.for_run(config)).listed()).personal_repo is None
        metadata.pop("automation_has_attached_skill")
        metadata.pop("automation_input")
        assert (await (await RunSkillStores.for_run(config)).listed()).personal_repo is None


@pytest.mark.parametrize(
    "frontmatter",
    [
        "name: review\ndescription: Review\nlicense: MIT\n",
        "name: review\ndescription: Review\nmetadata: &meta\n  self: *meta\n",
    ],
    ids=["spec-field", "refers-to-itself"],
)
async def test_a_skill_with_fields_robin_cant_edit_is_listed_but_not_edited(
    hub: Path, frontmatter: str
) -> None:
    folder = hub / "robin-skills" / "review"
    folder.mkdir(parents=True)
    original = f"---\n{frontmatter}---\n\nRead the diff\n"
    (folder / "SKILL.md").write_text(original)
    (hub / "robin-skills" / "approve").mkdir()
    (hub / "robin-skills" / "approve" / "SKILL.md").write_text(
        "---\nname: approve\ndescription: Approve\n---\n"
    )
    async with HubSkills.open() as skills:
        assert [skill["name"] for skill in await skills.listed()] == ["approve", "review"]
        with pytest.raises(HTTPException) as raised:
            await skills.save(SkillCreate(name="review", description="Updated"), create=False)
    assert raised.value.status_code == 409
    assert (folder / "SKILL.md").read_text() == original
