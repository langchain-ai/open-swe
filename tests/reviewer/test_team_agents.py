from unittest.mock import AsyncMock, patch

import pytest

from openswe.github.http import DirectorySnapshot, GraphQLError, RepoClient
from openswe.review.approvals import ApprovalPolicy
from openswe.review.team_agents import TEAM_AGENTS_DIR, TeamAgentConfig, TeamAgentRegistry

_DEFAULT = "a" * 40
_HEAD = "b" * 40
_OWNERS = 'owners: ["@org/security", "@alice_octo"]'
_MANIFEST = _OWNERS + "\n" + 'paths: ["src/*"]\nexclude: ["src/docs/*"]\nmode: shadow'
_MANIFEST += "\nmodel: anthropic:claude-sonnet-4-6"
_PREFIX = f"{TEAM_AGENTS_DIR}/security"


class TestTeamAgents:
    @staticmethod
    def blob(name: str, mode: int = 0o100644) -> dict[str, object]:
        return {"name": name, "mode": mode, "object": {"byteSize": 100, "isBinary": False}}

    @staticmethod
    def directory(name: str, *entries: dict[str, object]) -> dict[str, object]:
        return {"name": name, "mode": 0o040000, "object": {"entries": list(entries)}}

    async def test_default_branch_snapshot_and_matching(self) -> None:
        root = self.directory(
            "review-agents",
            self.directory(
                "security",
                self.blob("z.md"),
                self.blob("agent.yaml"),
                {"name": "evals", "mode": 0o160000, "object": None},
                self.blob("a.md"),
                self.blob("INSTRUCTIONS.md"),
            ),
            self.directory(
                "symlink", self.blob("agent.yaml"), self.blob("INSTRUCTIONS.md", 0o120000)
            ),
        )
        github = AsyncMock()
        repo = RepoClient(github, "org", "repo")
        github.graphql.side_effect = [
            {"repository": {"defaultBranchRef": {"target": {"oid": _DEFAULT, "file": root}}}},
            {
                "repository": {
                    f"f{i}": {"text": text} for i, text in enumerate([_MANIFEST, "Start", "A", "Z"])
                }
            },
            {"repository": {"object": {"oid": _HEAD, "file": None}}},
        ]
        registry = await TeamAgentRegistry.from_default_branch(repo)
        assert registry.sha == _DEFAULT
        [agent] = registry.matching(["src/code.py", "src/docs/readme.md"])
        assert agent.name == "security" and agent.config.owners == ["@org/security", "@alice_octo"]
        assert agent.instructions == tuple(
            (f"{_PREFIX}/{name}", text)
            for name, text in [("INSTRUCTIONS.md", "Start"), ("a.md", "A"), ("z.md", "Z")]
        )
        assert not registry.matching(["src/docs/readme.md", "tests/case.py"])
        assert len(registry.errors) == 1 and "symlink" in registry.errors[0]
        assert not await TeamAgentRegistry.proposed_errors(repo, _HEAD)
        snapshot_call, blobs_call, proposal_call = github.graphql.await_args_list
        assert "defaultBranchRef" in snapshot_call.args[0]
        assert snapshot_call.args[1] == {"owner": "org", "repo": "repo", "path": TEAM_AGENTS_DIR}
        assert proposal_call.args[1]["ref"] == _HEAD
        assert [blobs_call.args[1][f"e{i}"] for i in range(4)] == [
            f"{_DEFAULT}:{_PREFIX}/{name}"
            for name in ["agent.yaml", "INSTRUCTIONS.md", "a.md", "z.md"]
        ]
        github.request.assert_not_awaited()

    async def test_resolves_same_repo_markdown_references_at_one_commit(self) -> None:
        n = chr(10)
        manifest = (
            _MANIFEST
            + n
            + 'instructions_from: ["playbooks/review.md"]'
            + n
            + 'context_from: ["docs/models/", "docs/models/a.md"]'
        )
        root = self.directory(
            "review-agents",
            self.directory("security", self.blob("agent.yaml"), self.blob("INSTRUCTIONS.md")),
            self.directory("broken", self.blob("agent.yaml"), self.blob("INSTRUCTIONS.md")),
        )
        github = AsyncMock()
        repo = RepoClient(github, "org", "repo")
        github.graphql.side_effect = [
            {"repository": {"defaultBranchRef": {"target": {"oid": _DEFAULT, "file": root}}}},
            {
                "repository": {
                    "f0": {"text": _MANIFEST + n + 'context_from: ["docs/missing.md"]'},
                    "f1": {"text": "Broken"},
                    "f2": {"text": manifest},
                    "f3": {"text": "Start"},
                }
            },
            {
                "repository": {
                    "t0": {"entries": []},
                    "t1": {"entries": [self.blob("review.md")]},
                    "t2": {
                        "entries": [
                            self.blob("z.md"),
                            self.blob("a.md"),
                            self.blob("skip.txt"),
                            self.directory("nested", self.blob("skip.md")),
                        ]
                    },
                }
            },
            {
                "repository": {
                    "f0": {"text": "Playbook"},
                    "f1": {"text": "Model A"},
                    "f2": {"text": "Model Z"},
                }
            },
        ]
        registry = await TeamAgentRegistry.from_default_branch(repo)
        [agent] = registry.agents
        assert agent.instructions == (
            (f"{_PREFIX}/INSTRUCTIONS.md", "Start"),
            ("playbooks/review.md", "Playbook"),
        )
        assert agent.context == (("docs/models/a.md", "Model A"), ("docs/models/z.md", "Model Z"))
        [error] = registry.errors
        assert "broken" in error and "docs/missing.md" in error
        assert [call.args[1] for call in github.graphql.await_args_list[2:]] == [
            {
                "owner": "org",
                "repo": "repo",
                "e0": f"{_DEFAULT}:docs",
                "e1": f"{_DEFAULT}:playbooks",
                "e2": f"{_DEFAULT}:docs/models",
            },
            {
                "owner": "org",
                "repo": "repo",
                "e0": f"{_DEFAULT}:playbooks/review.md",
                "e1": f"{_DEFAULT}:docs/models/a.md",
                "e2": f"{_DEFAULT}:docs/models/z.md",
            },
        ]

    @pytest.mark.parametrize(
        "path", ["../other.md", "/docs/", "https://example.com/a.md", "docs/*.md", "docs/script.py"]
    )
    def test_rejects_unsafe_or_unsupported_markdown_references(self, path: str) -> None:
        with pytest.raises(ValueError, match="context_from"):
            TeamAgentConfig.parse_yaml(_MANIFEST + chr(10) + f'context_from: ["{path}"]')

    async def test_config_edits_are_validated_at_head_and_require_human_review(self) -> None:
        head_file = f"{_PREFIX}/agent.yaml"
        repo = AsyncMock(spec=RepoClient)
        repo.pull_request.return_value.files = AsyncMock(
            return_value=[{"filename": "moved.yaml", "previous_filename": head_file}]
        )
        repo.directory_snapshot.return_value = DirectorySnapshot.model_validate(
            {
                "oid": _HEAD,
                "file": self.directory(
                    "review-agents", self.directory("security", self.blob("INSTRUCTIONS.md"))
                ),
            }
        )
        errors = await ApprovalPolicy.config_errors(repo, 1, _HEAD)
        assert len(errors) == 1 and "needs a readable agent.yaml" in errors[0]
        repo.directory_snapshot.assert_awaited_once_with(TEAM_AGENTS_DIR, _HEAD)
        repo.read_files.assert_not_awaited()
        assert await ApprovalPolicy.requires_human_review(repo, 1)

    @pytest.mark.parametrize("reference", ["docs/playbook.md", "docs/"])
    async def test_renaming_referenced_markdown_validates_the_head(self, reference: str) -> None:
        github = AsyncMock()
        repo = RepoClient(github, "org", "repo")
        root = self.directory(
            "review-agents",
            self.directory("security", self.blob("agent.yaml"), self.blob("INSTRUCTIONS.md")),
        )
        files = {
            "repository": {
                "f0": {"text": _MANIFEST + chr(10) + f'context_from: ["{reference}"]'},
                "f1": {"text": "Start"},
            }
        }
        github.graphql.side_effect = [
            {"repository": {"object": {"oid": _DEFAULT, "file": root}}},
            files,
            {"repository": {"object": {"oid": _HEAD, "file": root}}},
            files,
            {"repository": {"t0": {"entries": []}}},
        ]
        with patch.object(RepoClient, "pull_request") as pull:
            pull.return_value.files = AsyncMock(
                return_value=[
                    {"filename": "notes/playbook.md", "previous_filename": "docs/playbook.md"}
                ]
            )
            [error] = await ApprovalPolicy.config_errors(repo, 1, _HEAD, base_sha=_DEFAULT)
        assert reference in error

    async def test_no_agent_tree_is_normal_on_github(self) -> None:
        github = AsyncMock()
        github.graphql.side_effect = GraphQLError(
            [{"type": "NOT_FOUND", "path": ["repository", "defaultBranchRef", "target", "file"]}],
            {"repository": {"defaultBranchRef": {"target": {"oid": _DEFAULT, "file": None}}}},
        )
        registry = await TeamAgentRegistry.from_default_branch(RepoClient(github, "org", "repo"))
        assert registry == TeamAgentRegistry(_DEFAULT)

    def test_managed_user_login_length(self) -> None:
        login = "a" * 34 + "_octo"
        assert (
            f"@{login}" in TeamAgentConfig.parse_yaml(_MANIFEST.replace("alice_octo", login)).owners
        )
        with pytest.raises(ValueError, match="at most 39 characters"):
            TeamAgentConfig.parse_yaml(_MANIFEST.replace("alice_octo", "a" + login))

    @pytest.mark.parametrize(
        ("manifest_text", "detail"),
        [
            (_MANIFEST.replace("mode: shadow", "mode: !!int"), ""),
            (_MANIFEST.removeprefix(_OWNERS + "\n"), " Check: owners."),
            (_MANIFEST.replace(_OWNERS, "owners: []"), " Check: owners."),
            (_MANIFEST.replace("@alice_octo", "owner@example.com"), " Check: owners."),
        ],
    )
    async def test_invalid_manifest_is_a_head_config_error(
        self, manifest_text: str, detail: str
    ) -> None:
        repo = AsyncMock(spec=RepoClient)
        manifest = f"{_PREFIX}/agent.yaml"
        instructions = f"{_PREFIX}/INSTRUCTIONS.md"
        repo.pull_request.return_value.files = AsyncMock(return_value=[{"filename": manifest}])
        repo.directory_snapshot.return_value = DirectorySnapshot.model_validate(
            {
                "oid": _HEAD,
                "file": self.directory(
                    "review-agents",
                    self.directory(
                        "security", self.blob("agent.yaml"), self.blob("INSTRUCTIONS.md")
                    ),
                ),
            }
        )
        repo.read_files.return_value = {
            manifest: manifest_text,
            instructions: "Start",
        }
        [error] = await ApprovalPolicy.config_errors(repo, 1, _HEAD)
        assert error.endswith(f"is not a valid team review agent manifest.{detail}")

    @pytest.mark.parametrize("invalid", ["\napproves: true", "\nmode: active", "\ntriage: &a foo"])
    def test_invalid_manifest(self, invalid: str) -> None:
        with pytest.raises(ValueError):
            TeamAgentConfig.parse_yaml(_MANIFEST + invalid)
        assert not TeamAgentConfig.parse_yaml(_MANIFEST.replace("shadow", "inactive")).matches(
            ["src/code.py"]
        )

    @pytest.mark.parametrize("model", ["auto", "anthropic:claude-haiku-4-5", "openai:gpt-5"])
    def test_execution_requires_a_pinned_supported_model(self, model: str) -> None:
        with pytest.raises(ValueError, match="model"):
            TeamAgentConfig.parse_yaml(_MANIFEST.replace("anthropic:claude-sonnet-4-6", model))

    @pytest.mark.parametrize("mode", ["inactive", "active", "shadow"])
    def test_model_is_required_only_in_shadow_mode(self, mode: str) -> None:
        manifest = _MANIFEST.rsplit(chr(10), 1)[0].replace("mode: shadow", f"mode: {mode}")
        if mode == "shadow":
            with pytest.raises(ValueError, match="pinned model"):
                TeamAgentConfig.parse_yaml(manifest)
        else:
            assert TeamAgentConfig.parse_yaml(manifest).model is None

    def test_shadow_only_receives_matching_patches(self) -> None:
        from openswe.review.team_agents import TeamAgent
        from openswe.review.team_review import TeamReviewPlanner

        config = TeamAgentConfig.parse_yaml(_MANIFEST)
        agent = TeamAgent(
            "team",
            config,
            (("INSTRUCTIONS.md", "Trusted instructions"),),
            (("docs/models/payments.md", "Payments model"),),
        )
        changes = [
            {
                "filename": "new.py",
                "previous_filename": "src/old.py",
                "status": "renamed",
                "patch": "in scope",
            },
            {
                "filename": "src/new.py",
                "previous_filename": "src/docs/old.py",
                "status": "renamed",
                "patch": "excluded source",
            },
            {"filename": "src/docs/new.py", "patch": "excluded destination"},
            {"filename": "elsewhere.py", "patch": "other team"},
        ]
        assignment = TeamReviewPlanner.assignment(agent, changes)
        assert assignment is not None
        assert assignment.publish_to_github
        assert 'a "findings" array' in assignment.instructions
        replay = TeamReviewPlanner.assignment(agent, changes, replay=True)
        assert replay is not None and not replay.publish_to_github
        assert 'a "findings" array' not in replay.instructions
        assert "Trusted instructions" in assignment.instructions
        assert "Payments model" not in assignment.instructions
        assert "Payments model" in assignment.changes
        assert "in scope" in assignment.changes
        assert "excluded" not in assignment.changes
        assert "other team" not in assignment.changes
        active = TeamAgent("team", config.model_copy(update={"mode": "active"}), agent.instructions)
        assert TeamReviewPlanner.assignment(active, changes) is None

    async def test_planner_does_not_redispatch_after_a_lost_reply(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from contextlib import asynccontextmanager

        from openswe.github.http import Comparison
        from openswe.review import team_review
        from openswe.review.team_agents import TeamAgent
        from openswe.run_config import RunConfig

        agent = TeamAgent(
            "team", TeamAgentConfig.parse_yaml(_MANIFEST), (("INSTRUCTIONS.md", "Review"),)
        )
        registry = AsyncMock(return_value=TeamAgentRegistry(_DEFAULT, (agent,)))
        monkeypatch.setattr(TeamAgentRegistry, "from_default_branch", registry)
        repo = AsyncMock(spec=RepoClient)
        repo.compare.return_value = Comparison(
            _DEFAULT, [{"filename": "src/code.py", "patch": "+x"}]
        )
        monkeypatch.setattr(
            "openswe.reviewer.ensure_reviewer_github_token", AsyncMock(return_value="repo-token")
        )

        @asynccontextmanager
        async def connect(*, token: str):
            from unittest.mock import Mock

            assert token == "repo-token"
            yield Mock(repo=Mock(return_value=repo))

        monkeypatch.setattr(team_review.GitHubClient, "connect", connect)
        claim = AsyncMock(side_effect=[True, False])
        monkeypatch.setattr(team_review.event_claims, "claim", claim)
        cfg = RunConfig.model_validate(
            {
                "source": "github",
                "repo": {"owner": "org", "name": "repo"},
                "pr_number": 1,
                "invocation_id": "run",
                "base_sha": "c" * 40,
                "head_sha": _HEAD,
            }
        )
        first = await team_review.TeamReviewPlanner.plan("thread", cfg)
        replay = await team_review.TeamReviewPlanner.plan("thread", cfg)
        assert first.definition_sha == _DEFAULT and first.head_sha == _HEAD
        assert len(first.assignments) == 1 and not replay.assignments
        assert claim.await_count == 2 and claim.await_args_list[0] == claim.await_args_list[1]
        repo.compare.assert_awaited_with("c" * 40, _HEAD)
