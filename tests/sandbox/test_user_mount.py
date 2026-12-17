from collections.abc import Callable
from unittest.mock import patch
from uuid import UUID, uuid7

import httpx2
import pytest
from langsmith.sandbox import AsyncSandbox, CommandTimeoutError, ExecutionResult

from openswe.sandboxes.providers.langsmith_api import SandboxAPI
from openswe.sandboxes.user_mount import UserMount


class TestUserMount:
    @pytest.mark.parametrize(
        ("step", "code", "seconds", "status"),
        [
            ("mount", -1, 91, "suspected"),
            ("client_lock", -1, 2, "unknown"),
            ("probe_mount", 124, 8, "confirmed"),
            ("check_mount", 1, 1, "not_reported"),
        ],
    )
    async def test_failed_setup_logs_only_known_steps(
        self, caplog: pytest.LogCaptureFixture, step: str, code: int, seconds: int, status: str
    ) -> None:
        box = AsyncSandbox(name="client", id="box")
        result = ExecutionResult(
            stdout=f"robin-nfs:client_init\nrobin-nfs:{step}\nrobin-nfs:private\n",
            stderr="private stderr",
            exit_code=code,
        )
        with (
            patch.object(box, "run", return_value=result),
            patch("openswe.sandboxes.user_mount.monotonic", side_effect=[10, 10 + seconds]),
            pytest.raises(RuntimeError, match=f"NFS setup client.sh failed with exit code {code}"),
        ):
            await UserMount.run("thread", box, "client.sh", "private argument")
        fields = caplog.records[-1].__dict__
        assert fields["agent_thread_id"] == "thread"
        assert fields["sandbox_id"] == "box"
        assert fields["last_step"] == step
        assert fields["elapsed_ms"] == seconds * 1000
        assert fields["timeout_status"] == status
        assert fields["exit_code"] == code
        assert "private" not in repr(fields)

    async def test_timeout_keeps_streamed_step_and_original_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        box = AsyncSandbox(name="filer", id="box")
        error = CommandTimeoutError("private error", timeout=90)

        async def timeout(command: str, *, timeout: int, on_stdout: Callable[[str], None]) -> None:
            assert timeout == 90
            on_stdout("robin-nfs:filer_lock\nrobin-nfs:check_")
            on_stdout("volume\nprivate output\n")
            raise error

        with (
            patch.object(box, "run", side_effect=timeout),
            pytest.raises(CommandTimeoutError) as exc,
        ):
            await UserMount.run("thread", box, "filer.sh")
        assert exc.value is error
        fields = caplog.records[-1].__dict__
        assert fields["last_step"] == "check_volume"
        assert fields["timeout_status"] == "confirmed"
        assert fields["exit_code"] is None
        assert "private" not in repr(fields)

    @pytest.mark.parametrize(
        "override",
        [
            {"visibility": "public"},
            {"owner_user_id": None},
            {"source": "slack"},
            {"sandbox_owner": "external"},
            {"sandbox_id": "other"},
            {"relayed_thread": True},
            {"owner_type": "system"},
            {"trigger_kind": "api"},
            {"sandbox_host_thread_id": "parent"},
            {"provisional_visibility": True},
            {"thread_category": "automation"},
            {"user_mount_scope": "another-owner"},
            {"unlisted": True},
        ],
    )
    async def test_private_binding_required(
        self, monkeypatch: pytest.MonkeyPatch, override: dict[str, object]
    ) -> None:
        monkeypatch.setenv("MDA_WORKSPACE_ID", str(uuid7()))
        raw = {
            "visibility": "private",
            "owner_type": "user",
            "owner_user_id": uuid7(),
            "source": "dashboard",
            "thread_category": "interactive",
            "trigger_kind": "user",
            "sandbox_owner": "mda",
            "sandbox_id": "mine",
        }
        raw["user_files_owner"] = str(raw["owner_user_id"])
        with pytest.raises(PermissionError):
            await UserMount.for_binding({**raw, **override}, "mine")

    async def test_preference_is_fixed_before_first_bind(self, registry_db) -> None:
        from openswe.sandboxes import lifecycle, user_mount
        from openswe.threads import index

        tenant, owner = str(uuid7()), str(uuid7())
        metadata = {
            "visibility": "private",
            "owner_type": "user",
            "owner_user_id": owner,
            "source": "dashboard",
            "thread_category": "interactive",
            "trigger_kind": "user",
            "mda_tenant": tenant,
        }
        old, new = str(uuid7()), str(uuid7())
        with patch.object(user_mount, "get_profile", return_value=None) as profile:
            await index.create(
                old,
                runtime="mda",
                metadata={
                    **metadata,
                    "user_files_owner": owner,
                    "user_mount_scope": f"{tenant}:{owner}",
                },
            )
            profile.return_value = {"experimental_user_files": True}
            await index.create(old, runtime="mda", metadata=metadata, if_exists="do_nothing")
            await index.create(new, runtime="mda", metadata=metadata)
            profile.return_value = {"experimental_user_files": False}
            for thread_id in (old, new):
                await index.update(
                    thread_id,
                    {
                        "sandbox_id": thread_id,
                        "sandbox_owner": "mda",
                        "user_files_owner": owner if thread_id == old else None,
                    },
                )
            profile.side_effect = AssertionError("bind must not read the current profile")
            with (
                patch.object(UserMount, "serve") as serve,
                patch.object(UserMount, "connect", autospec=True) as connect,
            ):
                await lifecycle.bind_mda_sandbox(old, old)
                serve.assert_not_awaited()
                serve.side_effect = RuntimeError("filer down")
                with pytest.raises(lifecycle.SandboxUnreachableError):
                    await lifecycle.bind_mda_sandbox(new, new)
                connect.assert_not_awaited()
                serve.side_effect = None
                await lifecycle.bind_mda_sandbox(new, new)
                assert connect.await_args.args[0].scope == f"{tenant}:{owner}"
                await lifecycle.bind_mda_sandbox(new, new)
                assert connect.await_count == 2
                serve.side_effect = RuntimeError("filer down")
                with pytest.raises(lifecycle.SandboxUnreachableError):
                    await lifecycle.bind_mda_sandbox(new, new)
                serve.side_effect = None
                await index.update(new, {"owner_user_id": str(uuid7())})
                with pytest.raises(lifecycle.SandboxUnreachableError):
                    await lifecycle.bind_mda_sandbox(new, new)
                assert connect.await_count == 2

    async def test_slack_consent_requires_settled_dm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from openswe.sandboxes import user_mount

        tenant, owner = str(uuid7()), str(uuid7())
        monkeypatch.setenv("MDA_WORKSPACE_ID", tenant)
        stub = {
            "source": "slack",
            "visibility": "private",
            "owner_type": "user",
            "owner_user_id": owner,
            "provisional_visibility": True,
        }
        with patch.object(
            user_mount, "get_profile", return_value={"experimental_user_files": True}
        ):
            assert await UserMount.for_new_thread(stub) == UUID(owner)
        dm = {
            **stub,
            "user_files_owner": owner,
            "thread_category": "interactive",
            "trigger_kind": "user",
            "sandbox_owner": "mda",
            "sandbox_id": "second",
            "source_context": {"slack_thread": {"channel_id": "D123"}},
        }
        with pytest.raises(PermissionError):
            await UserMount.for_binding(dm, "second")
        dm.pop("provisional_visibility")
        assert (await UserMount.for_binding(dm, "second")).scope == f"{tenant}:{owner}"
        with pytest.raises(PermissionError):
            await UserMount.for_binding({**dm, "owner_user_id": str(uuid7())}, "second")
        with pytest.raises(PermissionError):
            await UserMount.for_binding(
                {**dm, "user_mount_scope": f"{tenant}:{owner}", "mda_tenant": str(uuid7())},
                "second",
            )

    async def test_scope_is_write_once(self, registry_db) -> None:
        import asyncio

        from openswe.threads import index

        thread_id = str(uuid7())
        await index.create(
            thread_id, runtime="mda", metadata={"visibility": "private", "sandbox_id": "mine"}
        )
        assert await index.pin_user_mount(thread_id, "a", "other") is None
        results = await asyncio.gather(
            *(index.pin_user_mount(thread_id, scope, "mine") for scope in ("a", "b"))
        )
        (winner,) = [row for row in results if row is not None]
        updated = await index.update(thread_id, {"user_mount_scope": None, "relayed_thread": True})
        assert updated is not None
        assert updated.metadata["user_mount_scope"] == winner.metadata["user_mount_scope"]
        assert "relayed_thread" not in updated.metadata

    async def test_failed_filer_is_replaced_on_the_same_volume(
        self, registry_db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openswe.users import User

        monkeypatch.setenv("ALLOWED_GITHUB_USERS", "octocat")
        user = await User.sign_in("github", "1", login="octocat")
        api = SandboxAPI("https://example.invalid", None)
        volume, boxes, creates = uuid7(), dict[str, str](), list[str]()

        async def request(method: str, path: str, **_: object) -> httpx2.Response:
            if method == "POST":
                creates.append(path)
                if path == "/volumes":
                    return httpx2.Response(200, json={"id": str(volume)})
                box = str(uuid7())
                boxes[box] = "ready" if boxes else "failed"
                return httpx2.Response(200, json={"id": box})
            box = path.rsplit("/", 1)[1]
            if method == "DELETE":
                boxes[box] = "deleting"
                return httpx2.Response(204)
            attached = [{"volume_id": str(volume), "mount_path": "/mnt/data", "read_only": False}]
            return httpx2.Response(200, json={"id": box, "status": boxes[box], "volumes": attached})

        mount = UserMount(user.id, uuid7(), api)
        with patch.object(api, "request", side_effect=request):
            filer = await mount.filer()
            assert filer.status == "ready"
            assert (await mount.filer()).id == filer.id
        assert creates == ["/volumes", "/boxes", "/boxes"]
        assert sorted(boxes.values()) == ["deleting", "ready"]

    async def test_refuse_wrong_volume(self, monkeypatch: pytest.MonkeyPatch) -> None:
        api = SandboxAPI("https://example.invalid", None)
        box, volume = uuid7(), uuid7()
        response = httpx2.Response(
            200,
            json={
                "id": str(box),
                "volumes": [
                    {"volume_id": str(uuid7()), "mount_path": "/mnt/data", "read_only": False}
                ],
            },
        )
        mount = UserMount(uuid7(), uuid7(), api)
        with (
            patch.object(UserMount, "ensure", side_effect=[volume, box]),
            patch.object(api, "request", return_value=response),
            pytest.raises(PermissionError),
        ):
            await mount.filer()
