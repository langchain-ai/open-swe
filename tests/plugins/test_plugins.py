"""PostgreSQL regressions for what keeps apps inside the access they were given."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import text, update
from starlette.types import Message

from openswe.client_tools import ClientToolSpec
from openswe.dashboard import repo_access
from openswe.dashboard.settings import (
    Settings,
    SettingsUpdate,
    upsert_instance_settings,
)
from openswe.database import postgres
from openswe.github import repos as github_repos
from openswe.github.http import GitHubClient
from openswe.github.webhook import PreviewReady
from openswe.jobs import queue
from openswe.plugins import records as records_module
from openswe.plugins import routes as plugin_routes
from openswe.plugins.featured import FeaturedApps
from openswe.plugins.installed import InstalledPlugin, PluginPermissionDenied, RepositoryNotGranted
from openswe.plugins.manifest import PluginPermission
from openswe.plugins.records import (
    INLINE_ATTACHMENT_BYTES,
    AppNotFound,
    AppVersion,
    AttachmentObjects,
    Cursor,
    DocumentQuery,
    DocumentScope,
    Installation,
    InstallationNotFound,
    InstallsMoved,
    PluginApps,
    PluginChat,
    PluginChats,
    PluginDocuments,
    PluginInstallations,
    PluginNameTaken,
    PreviewHeldByAnother,
)
from openswe.plugins.rooms import Room
from openswe.plugins.routes import DocumentWrite, RoomJoin, _RoomStream
from openswe.review_apps import requests as review_requests
from openswe.review_apps.outcomes import ReviewOutcomes
from openswe.ui_invalidations.topics import _readable_plugin_documents
from openswe.users import User
from openswe.users.models import UserIdentity
from openswe.utils import ttl_cache
from openswe.utils.object_store import ObjectStore, StoredObject

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.fixture(autouse=True)
def _authorized_logins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "ada,bob")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")


def _bundle(
    name: str = "docs",
    permissions: list[str] | None = None,
    body: str = "<p>docs</p>",
    collections: dict[str, dict[str, str]] | None = None,
    review: dict[str, object] | None = None,
) -> str:
    manifest: dict[str, object] = {
        "name": name,
        "displayName": "Docs",
        "version": "1.0.0",
        "sidebar": {"label": "Docs"},
        "permissions": permissions if permissions is not None else ["storage"],
        "collections": collections or {},
    }
    if review is not None:
        manifest["review"] = review
    return f'<script type="application/openswe-plugin+json">{json.dumps(manifest)}</script>{body}'


async def _install(owner: UUID, html: str | None = None) -> UUID:
    """Publish ``html`` as ``owner``'s app and add it to their web UI."""
    version = await PluginApps.publish(owner, html or _bundle(), origin={})
    return await PluginInstallations.install(version, user_id=owner)


async def _person(login: str, external_id: str) -> UUID:
    return (await User.sign_in("github", external_id, login=login)).id


async def test_documents_stay_in_their_plugin_and_scope() -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    first = await _install(ada)
    # The same name published by someone else is another app with its own data.
    impostor = await _install(bob)
    docs = PluginDocuments((await PluginInstallations.get(first, ada)).plugin)
    other = PluginDocuments((await PluginInstallations.get(impostor, bob)).plugin)
    shared = DocumentScope(repository="acme/app")

    await docs.put("comments", shared, "c1", {"body": "shared"}, by=ada)
    await docs.put("notes", DocumentScope(user_id=ada), "n1", {"body": "ada only"}, by=ada)

    assert await other.get("comments", shared, "c1") is None
    assert await docs.get("comments", DocumentScope(repository="acme/web"), "c1") is None
    assert await docs.get("notes", DocumentScope(user_id=bob), "n1") is None
    assert [
        d.key for d in await docs.query("comments", shared, DocumentQuery(where={"body": "shared"}))
    ] == ["c1"]


async def test_only_the_first_create_of_a_key_is_stored() -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    docs = PluginDocuments((await PluginInstallations.get(await _install(ada), ada)).plugin)
    shared = DocumentScope(repository="acme/app")

    first, second = await asyncio.gather(
        docs.create("drafts", shared, "intro.md", {"branch": "a"}, by=ada),
        docs.create("drafts", shared, "intro.md", {"branch": "b"}, by=bob),
    )

    assert first.document == second.document
    stored = await docs.get("drafts", shared, "intro.md")
    assert stored is not None and stored.document == first.document


async def test_attachments_are_read_like_their_document_and_deleted_with_it() -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    docs = PluginDocuments((await PluginInstallations.get(await _install(ada), ada)).plugin)
    other = PluginDocuments((await PluginInstallations.get(await _install(bob), bob)).plugin)
    shared = DocumentScope(repository="acme/app")

    assert await docs.attach("runs", shared, "r1", "a.png", "image/png", b"png", by=ada) is None
    await docs.put("runs", shared, "r1", {"status": "running"}, by=ada)
    attached = await docs.attach("runs", shared, "r1", "a.png", "image/png", b"png", by=ada)
    assert attached is not None and attached.size == 3

    # Rewriting the document keeps its files.
    await docs.put("runs", shared, "r1", {"status": "complete"}, by=bob)
    found = await docs.attachment("runs", shared, "r1", "a.png")
    assert found is not None and found.content == b"png"
    assert (
        await docs.attachment("runs", DocumentScope(repository="acme/web"), "r1", "a.png") is None
    )
    assert await other.attachment("runs", shared, "r1", "a.png") is None

    await docs.delete("runs", shared, "r1")
    await docs.put("runs", shared, "r1", {"status": "running"}, by=ada)
    assert await docs.attachment("runs", shared, "r1", "a.png") is None


@dataclass(frozen=True, slots=True)
class _MemoryStore(ObjectStore):
    """A bucket in memory: ``objects`` maps each key to its bytes and last write."""

    objects: dict[str, tuple[bytes, datetime]] = field(default_factory=dict)

    async def put(self, key: str, content: bytes, content_type: str) -> None:
        self.objects[key] = (content, datetime.now(UTC))

    async def get(self, key: str) -> bytes | None:
        found = self.objects.get(key)
        return found[0] if found else None

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    async def list(self, prefix: str) -> AsyncIterator[StoredObject]:
        for key, (_, modified) in sorted(self.objects.items()):
            if key.startswith(prefix):
                yield StoredObject(key, modified)


async def test_large_attachments_live_in_object_storage_until_nothing_names_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await _person("ada", "1")
    docs = PluginDocuments((await PluginInstallations.get(await _install(ada), ada)).plugin)
    shared = DocumentScope(repository="acme/app")
    await docs.put("runs", shared, "r1", {"status": "complete"}, by=ada)
    large = b"x" * (INLINE_ATTACHMENT_BYTES + 1)

    # Without object storage, PostgreSQL keeps it.
    monkeypatch.setattr(ObjectStore, "configured", classmethod(lambda _cls: None))
    await docs.attach("runs", shared, "r1", "kept.png", "image/png", large, by=ada)
    kept = await docs.attachment("runs", shared, "r1", "kept.png")
    assert kept is not None and kept.content == large

    store = _MemoryStore("https://objects.test", "bucket", "auto", "key", "secret")
    monkeypatch.setattr(ObjectStore, "configured", classmethod(lambda _cls: store))
    await docs.attach("runs", shared, "r1", "a.png", "image/png", large, by=ada)
    [first] = store.objects
    found = await docs.attachment("runs", shared, "r1", "a.png")
    assert found is not None and found.content == large
    await docs.attach("runs", shared, "r1", "a.png", "image/png", large + b"y", by=ada)

    # The replaced object goes only once it is past the grace an upload in flight gets.
    assert await AttachmentObjects(store).sweep() == 0
    store.objects[first] = (large, datetime.now(UTC) - AttachmentObjects.GRACE * 2)
    assert await AttachmentObjects(store).sweep() == 1
    found = await docs.attachment("runs", shared, "r1", "a.png")
    assert found is not None and found.content == large + b"y"


async def test_documents_come_back_ordered_and_bounded() -> None:
    ada = await _person("ada", "1")
    installation = await _install(ada)
    docs = PluginDocuments((await PluginInstallations.get(installation, ada)).plugin)
    mine = DocumentScope(user_id=ada)
    for key, document in {
        "t-b": {"at": {"rank": 10}},
        "t-a": {"at": {"rank": 10}},
        "t-Z": {"at": {"rank": 2}},
        "t-c": {"at": {"rank": "first"}},
        "t-d": {"at": {"rank": True}},
        "t-e": {"at": {}},
        "u-a": {"at": {"rank": 1}},
    }.items():
        await docs.put("tasks", mine, key, document, by=ada)

    async def keys(query: DocumentQuery) -> list[str]:
        return [d.key for d in await docs.query("tasks", mine, query)]

    # Keys compare byte by byte, so uppercase sorts before lowercase.
    assert await keys(DocumentQuery(prefix="t-")) == ["t-Z", "t-a", "t-b", "t-c", "t-d", "t-e"]
    assert await keys(DocumentQuery(start=Cursor("t-a", inclusive=False), end=Cursor("t-d"))) == [
        "t-b",
        "t-c",
        "t-d",
    ]
    # Missing first, then booleans, numbers by value (2 before 10) and strings; ties by key.
    by_rank = DocumentQuery(prefix="t-", order_by=("at", "rank"))
    assert await keys(by_rank) == ["t-e", "t-d", "t-Z", "t-a", "t-b", "t-c"]
    # Paging resumes after the last document seen, ties included, in either direction.
    page = DocumentQuery(prefix="t-", order_by=("at", "rank"), limit=4)
    assert await keys(page) == ["t-e", "t-d", "t-Z", "t-a"]
    resumed = DocumentQuery(
        prefix="t-", order_by=("at", "rank"), start=Cursor(10, "t-a", inclusive=False)
    )
    assert await keys(resumed) == ["t-b", "t-c"]
    newest = DocumentQuery(
        prefix="t-", order_by=("at", "rank"), descending=True, start=Cursor(10), end=Cursor(2)
    )
    assert await keys(newest) == ["t-b", "t-a", "t-Z"]


async def test_a_chat_is_its_persons_and_each_call_is_answered_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    installation = await _install(ada, _bundle(permissions=["agent"]))
    await PluginInstallations.share(installation, ada, ["acme/app"])

    async def readable(_user: User, _repository: str) -> bool:
        return True

    monkeypatch.setattr(User, "can_read_repository", readable)
    mine, theirs = PluginChats(installation, ada), PluginChats(installation, bob)
    chat = await mine.record("repo", "acme/app", "thread-1")
    read_page = ClientToolSpec(
        kind="function", name="docs__read_page", parameters={"type": "object", "properties": {}}
    )

    # Opening it again keeps the thread it was made with.
    assert (await mine.record("repo", "acme/app", "thread-2")).thread_id == "thread-1"
    assert await theirs.by_id(chat.id) is None
    assert not await theirs.offer(chat.id, [read_page], "")
    assert await mine.offer(chat.id, [read_page], "Read the page first.")
    assert await PluginChat.run_config("thread-1", bob) is None
    config = await PluginChat.run_config("thread-1", ada)
    assert config is not None
    assert (config.prefix, [t.name for t in config.tools]) == ("docs__", ["docs__read_page"])

    # A replayed tool call is one call; one dock claims it, and it is answered once.
    await chat.calls.record("call-1", "docs__read_page", {})
    await chat.calls.record("call-1", "docs__read_page", {})
    assert [call.call_id for call in await chat.calls.claim()] == ["call-1"]
    assert await chat.calls.claim() == []
    assert await chat.calls.answer({"call-1": "# Hi"}, by=ada) == ["call-1"]
    assert await chat.calls.answer({"call-1": "# Again"}, by=ada) == []
    # A resume that never started leaves the call to be answered again.
    await chat.calls.reopen(["call-1"])
    assert await chat.calls.answer({"call-1": "# Hi"}, by=ada) == ["call-1"]
    assert await chat.calls.pending() == []

    # The plugin's results resume the chat only so often before the person writes again,
    # and what no run delivered goes to the agent with their message, once.
    assert [await chat.calls.spend_resume(2) for _ in range(3)] == [True, True, False]
    assert [m["content"] for m in await PluginChat.person_wrote("thread-1", ada)] == ["# Hi"]
    assert await PluginChat.person_wrote("thread-1", bob) == []
    held = await PluginChat.person_wrote("thread-1", ada)
    assert [m["content"] for m in held] == ["# Hi"]
    await PluginChat.deliver_input("thread-1", bob, {"messages": held})
    assert await PluginChat.person_wrote("thread-1", ada) == held
    await PluginChat.deliver_input("thread-1", ada, {"messages": held})
    assert await PluginChat.person_wrote("thread-1", ada) == []
    assert await chat.calls.spend_resume(2)


async def test_existing_chats_lose_access_when_repository_or_agent_grants_are_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await _person("ada", "1")
    installation_id = await _install(ada, _bundle(permissions=["agent"]))
    await PluginInstallations.share(installation_id, ada, ["acme/app"])
    chats = PluginChats(installation_id, ada)
    chat = await chats.record("repo", "acme/app", "thread-1")
    await chats.offer(
        chat.id,
        [ClientToolSpec(kind="function", name="docs__read_page", parameters={"type": "object"})],
        "Read the page first.",
    )
    readable = True

    async def can_read(_user: User, _repository: str) -> bool:
        return readable

    monkeypatch.setattr(User, "can_read_repository", can_read)
    plugin = await _installed(await PluginInstallations.get(installation_id, ada), ada)
    assert (await plugin.own_chat(chat.id)).id == chat.id
    assert await PluginChat.run_config(chat.thread_id, ada) is not None

    readable = False
    with pytest.raises(RepositoryNotGranted):
        await plugin.own_chat(chat.id)
    assert await PluginChat.run_config(chat.thread_id, ada) is None

    readable = True
    await PluginInstallations.unshare(installation_id, ada, "acme/app")
    plugin = await _installed(await PluginInstallations.get(installation_id, ada), ada)
    with pytest.raises(RepositoryNotGranted):
        await plugin.own_chat(chat.id)
    assert await PluginChat.run_config(chat.thread_id, ada) is None

    await PluginInstallations.share(installation_id, ada, ["acme/app"])
    version = await PluginApps.publish(ada, _bundle(permissions=[]), origin={})
    await PluginInstallations.upgrade(installation_id, version, by=ada)
    plugin = await _installed(await PluginInstallations.get(installation_id, ada), ada)
    with pytest.raises(PluginPermissionDenied):
        await plugin.own_chat(chat.id)
    assert await PluginChat.run_config(chat.thread_id, ada) is None


async def test_a_new_preview_forgets_the_build_it_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No grace: every bundle counts as old enough that no version is about to use it.
    monkeypatch.setattr(records_module, "BUNDLE_GRACE", timedelta(0))
    ada = await _person("ada", "1")
    for body in ("<p>first</p>", "<p>second</p>"):
        version = await PluginApps.publish(
            ada, _bundle(permissions=[], body=body), origin={}, preview_of="thread-1"
        )
        assert await PluginInstallations.preview("thread-1", version, user_id=ada)

    async with postgres.session() as session:
        stored = list(await session.scalars(text("SELECT html FROM plugin_bundle")))
    assert [html.endswith("<p>second</p>") for html in stored] == [True]
    running = await PluginInstallations.previewing("thread-1", ada)
    assert running is not None
    assert (await PluginInstallations.bundle(running.id)).endswith("<p>second</p>")
    # A preview runs beside its thread, not in the sidebar.
    assert await PluginInstallations.visible_to(ada) == []


async def test_a_preview_asking_for_more_waits_for_the_person() -> None:
    ada = await _person("ada", "1")
    first = await PluginApps.publish(ada, _bundle(permissions=[]), origin={}, preview_of="t")
    assert await PluginInstallations.preview("t", first, user_id=ada)
    wider = await PluginApps.publish(
        ada, _bundle(permissions=["github:write"]), origin={}, preview_of="t"
    )

    assert not await PluginInstallations.preview("t", wider, user_id=ada)
    running = await PluginInstallations.previewing("t", ada)
    assert running is not None and running.version.id == first.id
    assert await PluginApps.newest_preview("t", ada) == wider

    assert await PluginInstallations.preview(
        "t", wider, user_id=ada, approved=[PluginPermission.GITHUB_WRITE]
    )
    running = await PluginInstallations.previewing("t", ada)
    assert running is not None and running.version.id == wider.id


async def test_a_preview_cannot_be_replaced_by_another_person_or_keep_another_apps_grants() -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    first = await PluginApps.publish(ada, _bundle(permissions=[]), origin={}, preview_of="t")
    assert await PluginInstallations.preview("t", first, user_id=ada)
    running = await PluginInstallations.previewing("t", ada)
    assert running is not None
    await PluginInstallations.share(running.id, ada, ["acme/private"])
    impostor = await PluginApps.publish(bob, _bundle(permissions=[]), origin={}, preview_of="t")
    with pytest.raises(PreviewHeldByAnother):
        await PluginInstallations.preview("t", impostor, user_id=bob)
    assert (await PluginInstallations.get(running.id, ada)).version.id == first.id
    replacement = await PluginApps.publish(
        ada, _bundle(name="other", permissions=[]), origin={}, preview_of="t"
    )
    assert await PluginInstallations.preview("t", replacement, user_id=ada)
    async with postgres.session() as session:
        assert not list(await session.scalars(text("SELECT id FROM plugin_repository_grant")))


async def test_only_listed_apps_reach_other_people_and_a_name_is_added_once() -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    version = await PluginApps.publish(ada, _bundle(), origin={})

    with pytest.raises(AppNotFound):
        await PluginApps.version(version.id, bob)
    with pytest.raises(AppNotFound):
        await PluginApps.set_listed(version.app, bob, True)
    await PluginApps.set_listed(version.app, ada, True)
    # A preview of a listed app is still only its thread's, even to its owner.
    preview = await PluginApps.publish(ada, _bundle(), origin={}, preview_of="t")
    for person in (ada, bob):
        with pytest.raises(AppNotFound):
            await PluginApps.version(preview.id, person)
    await PluginInstallations.install(await PluginApps.version(version.id, bob), user_id=bob)

    assert [app.name for app in await PluginApps.available_to(bob)] == ["docs"]
    with pytest.raises(PluginNameTaken):
        await _install(bob)


class _Admin:
    """What an instance admin turns on under Apps for everyone."""

    @staticmethod
    async def feature(*entries: tuple[AppVersion, list[str]]) -> None:
        await upsert_instance_settings(
            SettingsUpdate.model_validate(
                {
                    "featured_apps": [
                        {"app": str(v.app), "release": str(v.id), "repositories": names}
                        for v, names in entries
                    ]
                }
            )
        )


async def _people(monkeypatch: pytest.MonkeyPatch) -> tuple[User, User]:
    """Ada and Bob, who can read acme/web and acme/mine on GitHub and nothing else."""

    async def reads(self: User, name: str) -> bool:
        return name in {"acme/web", "acme/mine"}

    monkeypatch.setattr(User, "can_read_repository", reads)
    ada = await User.get(await _person("ada", "1"))
    bob = await User.get(await _person("bob", "2"))
    assert ada is not None and bob is not None
    return ada, bob


async def test_an_app_featured_for_everyone_follows_the_admins_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _people(monkeypatch)
    first = await PluginApps.publish(ada.id, _bundle(), origin={})
    await PluginApps.set_listed(first.app, ada.id, True)
    await PluginInstallations.install(first, user_id=ada.id)
    assert not await PluginInstallations.robin_added(bob.id)
    await _Admin.feature((first, []))

    for _ in range(2):
        await FeaturedApps.add_for(bob)
    [added] = await PluginInstallations.visible_to(bob.id)
    assert (added.version.id, added.added_by_robin) == (first.id, True)
    with pytest.raises(HTTPException) as refused:
        await plugin_routes.api_uninstall_plugin(await _installed(added, bob.id), bob)
    assert refused.value.status_code == 409

    # An admin approves the next release: the install nobody changed follows it, and the
    # one its owner made stays where she put it.
    second = await PluginApps.publish(ada.id, _bundle(), origin={})
    await _Admin.feature((second, []))
    for person in (ada, bob):
        await FeaturedApps.add_for(person)
    assert [i.version.id for i in await PluginInstallations.visible_to(bob.id)] == [second.id]
    assert [i.version.id for i in await PluginInstallations.visible_to(ada.id)] == [first.id]

    # Featuring another publisher's app of the same name instead replaces it in one load.
    namesake = await PluginApps.publish(bob.id, _bundle(), origin={})
    await PluginApps.set_listed(namesake.app, bob.id, True)
    await _Admin.feature((namesake, []))
    await FeaturedApps.add_for(bob)
    assert [i.plugin for i in await PluginInstallations.visible_to(bob.id)] == [namesake.app]

    # Turned off, it leaves the web UIs that never changed it.
    await _Admin.feature()
    await FeaturedApps.add_for(bob)
    assert await PluginInstallations.visible_to(bob.id) == []
    assert not await PluginInstallations.robin_added(bob.id)


async def test_an_admin_moves_everyones_installs_only_to_permissions_they_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _people(monkeypatch)
    first = await PluginApps.publish(ada.id, _bundle(), origin={})
    await PluginApps.set_listed(first.app, ada.id, True)
    await PluginInstallations.install(first, user_id=ada.id)
    await _Admin.feature((first, []))
    await FeaturedApps.add_for(bob)
    second = await PluginApps.publish(ada.id, _bundle(), origin={})
    more = await PluginApps.publish(
        ada.id, _bundle(permissions=["storage", "github:read"]), origin={}
    )

    # Ada never approved what the newest release asks for, so it waits for her.
    assert await PluginInstallations.move_all(more, by=ada.id) == InstallsMoved(0, 0, 1)
    assert await PluginInstallations.move_all(second, by=ada.id) == InstallsMoved(1, 0, 0)
    assert await PluginInstallations.move_all(second, by=ada.id) == InstallsMoved(0, 1, 0)
    # An older release never moves her back.
    assert await PluginInstallations.move_all(first, by=ada.id) == InstallsMoved(0, 1, 0)
    [hers] = await PluginInstallations.visible_to(ada.id)
    assert hers.version.id == second.id
    # Robin's install follows the featured release, which would only move it back.
    await FeaturedApps.add_for(bob)
    [robins] = await PluginInstallations.visible_to(bob.id)
    assert (robins.version.id, robins.added_by_robin) == (first.id, True)


async def test_the_apps_list_loads_when_featuring_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    ada, _ = await _people(monkeypatch)
    app = await PluginApps.publish(ada.id, _bundle(), origin={})
    await PluginApps.set_listed(app.app, ada.id, True)
    await PluginInstallations.install(app, user_id=ada.id)
    await _Admin.feature((app, []))
    monkeypatch.setattr(FeaturedApps, "add_for", AsyncMock(side_effect=RuntimeError("down")))

    listed = await plugin_routes.api_list_plugins(ada)

    # Still marked featured, as removing it is still refused.
    assert [(summary.name, summary.featured) for summary in listed] == [("docs", True)]


async def test_an_unreadable_featured_release_breaks_no_ones_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _people(monkeypatch)
    first = await PluginApps.publish(ada.id, _bundle(name="broken"), origin={})
    good = await PluginApps.publish(ada.id, _bundle(name="good"), origin={})
    for release in (first, good):
        await PluginApps.set_listed(release.app, ada.id, True)
    await _install(bob.id)
    await _Admin.feature((first, ["acme/web"]), (good, []))
    await FeaturedApps.add_for(bob)
    # The admin approves a newer release, whose manifest then stops reading.
    second = await PluginApps.publish(ada.id, _bundle(name="broken"), origin={})
    await _Admin.feature((second, ["acme/web"]), (good, []))
    async with postgres.session() as session:
        await session.execute(
            update(records_module.PluginVersionRow)
            .where(records_module.PluginVersionRow.id == second.id)
            .values(manifest={})
        )

    listed = await plugin_routes.api_list_plugins(bob)

    # Bob keeps the release he had, with its share, still featured; his other apps load.
    assert sorted(
        (summary.name, summary.featured, summary.version.number, tuple(summary.repositories))
        for summary in listed
    ) == [("broken", True, 1, ("acme/web",)), ("docs", False, 1, ()), ("good", True, 1, ())]


async def test_a_featured_app_reads_the_admins_repositories_for_everyone_who_can(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _people(monkeypatch)
    app = await PluginApps.publish(ada.id, _bundle(), origin={})
    await PluginApps.set_listed(app.app, ada.id, True)
    # Ada added it herself and shared one repository of her own.
    adas = await PluginInstallations.install(app, user_id=ada.id)
    await PluginInstallations.share(adas, ada.id, ["acme/mine"])
    await _Admin.feature((app, ["acme/web", "acme/secret"]))
    checked: list[str] = []

    async def reads(self: User, name: str) -> bool:
        checked.append(f"{self.github_login}:{name}")
        return name in {"acme/web", "acme/mine"}

    monkeypatch.setattr(User, "can_read_repository", reads)

    for _ in range(2):
        for person in (ada, bob):
            await FeaturedApps.add_for(person)
    # Asked GitHub once each, though nobody can read acme/secret and two loads ran.
    assert sorted(checked) == ["ada:acme/secret", "ada:acme/web", "bob:acme/secret", "bob:acme/web"]
    [bobs] = await PluginInstallations.visible_to(bob.id)
    [hers] = await PluginInstallations.visible_to(ada.id)
    # Only what each can read on GitHub, on Robin's install and on her own alike.
    assert bobs.repositories == ("acme/web",)
    assert hers.repositories == ("acme/mine", "acme/web")
    with pytest.raises(HTTPException) as refused:
        await plugin_routes.api_unshare_plugin_repository(
            "acme", "web", await _installed(bobs, bob.id), bob
        )
    assert refused.value.status_code == 409

    # Ada shares acme/web herself too, so it's hers now.
    await PluginInstallations.share(hers.id, ada.id, ["acme/web"])

    # The admin drops it: Robin stops sharing it, and Ada keeps what she shared.
    await _Admin.feature((app, []))
    for person in (ada, bob):
        await FeaturedApps.add_for(person)
    assert [i.repositories for i in await PluginInstallations.visible_to(bob.id)] == [()]
    assert [i.repositories for i in await PluginInstallations.visible_to(ada.id)] == [
        ("acme/mine", "acme/web")
    ]


async def test_a_featured_release_outlives_cleanup_until_everyone_has_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _people(monkeypatch)
    pinned = await PluginApps.publish(ada.id, _bundle(), origin={})
    await PluginApps.set_listed(pinned.app, ada.id, True)
    await _Admin.feature((pinned, []))
    for _ in range(6):
        await PluginApps.publish(ada.id, _bundle(), origin={})
    # Removing an install cleans up the app's versions.
    await PluginInstallations.remove(await _install(ada.id), ada.id)

    await FeaturedApps.add_for(bob)
    assert [i.version.id for i in await PluginInstallations.visible_to(bob.id)] == [pinned.id]


async def _installed(installation: Installation, user_id: UUID) -> InstalledPlugin:
    user = await User.get(user_id)
    assert user is not None
    return InstalledPlugin(installation=installation, user=user, email=None)


async def test_plugin_reaches_only_repositories_the_person_shared_and_can_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    installation_id = await _install(ada, _bundle(permissions=["storage", "github:read"]))
    await PluginInstallations.share(installation_id, ada, ["acme/app", "acme/secret"])
    plugin = await _installed(await PluginInstallations.get(installation_id, ada), ada)
    # Ada's install is hers alone.
    with pytest.raises(InstallationNotFound):
        await PluginInstallations.get(installation_id, bob)

    async def readable(_user: User, repository: str) -> bool:
        return repository != "acme/secret"

    monkeypatch.setattr(User, "can_read_repository", readable)

    assert await plugin.repository("Acme/App") == "acme/app"
    with pytest.raises(RepositoryNotGranted):
        await plugin.repository("acme/web")
    with pytest.raises(RepositoryNotGranted):
        await plugin.repository("acme/secret")
    with pytest.raises(PluginPermissionDenied):
        plugin.require(PluginPermission.GITHUB_WRITE)
    with pytest.raises(PluginPermissionDenied):
        await plugin.room("draft", "acme/app")


@pytest.mark.parametrize(
    ("permissions", "shared", "readable"),
    [
        (["github:read"], True, True),
        (["agent"], True, True),
        (["agent", "github:read"], False, True),
        (["agent", "github:read"], True, False),
    ],
)
async def test_requesting_app_reviews_requires_both_grants_and_repository_access(
    monkeypatch: pytest.MonkeyPatch, permissions: list[str], shared: bool, readable: bool
) -> None:
    ada = await _person("ada", "1")
    installation = await _install(ada, _bundle(permissions=permissions))
    if shared:
        await PluginInstallations.share(installation, ada, ["acme/app"])
    monkeypatch.setattr(User, "can_read_repository", AsyncMock(return_value=readable))
    plugin = await _installed(await PluginInstallations.get(installation, ada), ada)
    with pytest.raises(HTTPException) as refused:
        await plugin_routes.api_plugin_request_review("acme", "app", 7, plugin)
    assert refused.value.status_code == 403


async def test_review_requests_use_one_job_and_require_admin_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await _person("ada", "1")
    release = await PluginApps.publish(
        ada,
        _bundle(
            name="qa",
            permissions=["storage", "agent", "github:read"],
            collections={"captures": {"write": "app"}},
            review={"instructions": "Capture.", "writes": ["captures"], "browser": True},
        ),
        origin={},
    )
    installation = await PluginInstallations.install(release, user_id=ada)
    await PluginInstallations.share(installation, ada, ["acme/app"])
    plugin = await _installed(await PluginInstallations.get(installation, ada), ada)
    monkeypatch.setattr(User, "can_read_repository", AsyncMock(return_value=True))
    repository = Mock(info=AsyncMock(return_value={"id": 1, "private": True}))
    repository.pull_request.return_value.pull = AsyncMock(
        return_value={"state": "open", "head": {"sha": "abc"}}
    )
    github = MagicMock()
    github.__aenter__.return_value = Mock(repo=Mock(return_value=repository))
    monkeypatch.setattr(GitHubClient, "as_user", Mock(return_value=github))
    settings = AsyncMock(return_value=Settings({}))
    monkeypatch.setattr(review_requests, "cached_settings", settings)
    monkeypatch.setattr(PreviewReady, "checks", AsyncMock(return_value=frozenset({"preview"})))
    with pytest.raises(HTTPException) as refused:
        await plugin_routes.api_plugin_request_review("acme", "app", 7, plugin)
    assert refused.value.status_code == 403
    settings.return_value = Settings(
        {"review_apps": [{"app": str(release.app), "release": str(release.id)}]}
    )
    first = await plugin_routes.api_plugin_request_review("acme", "app", 7, plugin)
    second = await plugin_routes.api_plugin_request_review("acme", "app", 7, plugin)
    job = await queue.get(f"{PreviewReady.JOB}:acme/app#7@abc:preview")
    assert first.status == second.status == "queued"
    assert job is not None and job.payload["request_id"] == first.id
    outcomes = ReviewOutcomes(release.app, "acme/app", 7)
    assert await outcomes.get(first.id) is not None


def _upload(content_type: str, body: bytes) -> Request:
    """An attachment upload as it reaches the route, ``body`` its bytes."""

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "PUT",
            "headers": [(b"content-type", content_type.encode())],
            "query_string": b"",
        },
        receive,
    )


async def test_people_cannot_change_a_collection_the_app_writes_even_over_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    older = await PluginApps.publish(ada, _bundle(name="qa"), origin={})
    await PluginApps.set_listed(older.app, ada, True)
    # Bob stays on the version before the rule; Ada runs the release that declares it.
    bobs = await PluginInstallations.install(older, user_id=bob)
    ruled = _bundle(name="qa", collections={"captures": {"write": "app"}})
    adas = await PluginInstallations.install(
        await PluginApps.publish(ada, ruled, origin={}), user_id=ada
    )
    for person, installation in ((ada, adas), (bob, bobs)):
        await PluginInstallations.share(installation, person, ["acme/app"])

    monkeypatch.setattr(
        repo_access, "require_repo_access_for_user", AsyncMock(return_value="token")
    )
    shared = DocumentScope(repository="acme/app")
    docs = PluginDocuments(older.app)
    await docs.put("captures", shared, "pulls/7/c1", {"status": "complete"}, by=ada)
    await docs.attach("captures", shared, "pulls/7/c1", "a.png", "image/png", b"png", by=ada)

    for person, installation in ((ada, adas), (bob, bobs)):
        plugin = await _installed(await PluginInstallations.get(installation, person), person)
        forged = DocumentWrite(repository="acme/app", document={"status": "forged"})
        writes = [
            plugin_routes.api_put_plugin_document("review_outcomes", "pulls/7/run", forged, plugin),
            plugin_routes.api_put_plugin_document("review_triage", "pulls/7/run", forged, plugin),
            plugin_routes.api_delete_plugin_document(
                "review_outcomes", "pulls/7/run", plugin, "acme/app"
            ),
            plugin_routes.api_put_plugin_document("captures", "pulls/7/c1", forged, plugin),
            plugin_routes.api_put_plugin_document(
                "captures", "pulls/7/c2", forged, plugin, if_absent=True
            ),
            plugin_routes.api_delete_plugin_document("captures", "pulls/7/c1", plugin, "acme/app"),
            plugin_routes.api_put_plugin_attachment(
                "captures",
                "a.png",
                _upload("image/png", b"forged"),
                plugin,
                key="pulls/7/c1",
                repository="acme/app",
            ),
            plugin_routes.api_delete_plugin_attachment(
                "captures", "a.png", plugin, key="pulls/7/c1", repository="acme/app"
            ),
        ]
        for write in writes:
            with pytest.raises(HTTPException) as refused:
                await write
            assert refused.value.status_code == 403

        read = await plugin_routes.api_get_plugin_document(
            "captures", "pulls/7/c1", plugin, "acme/app"
        )
        assert read.document == {"status": "complete"}
        from fastapi import Request

        shot = await plugin_routes.api_get_plugin_attachment(
            Request({"type": "http", "method": "GET", "path": "/att", "headers": []}),
            "captures",
            "a.png",
            plugin,
            key="pulls/7/c1",
            repository="acme/app",
        )
        assert shot.body == b"png"
        # Collections without a rule stay the people's.
        note = DocumentWrite(repository="acme/app", document={"body": "hi"})
        await plugin_routes.api_put_plugin_document("notes", f"n-{person}", note, plugin)

    assert await docs.get("captures", shared, "pulls/7/c2") is None


async def test_plugin_document_writes_do_not_trust_cached_repository_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.github import repo_cache

    ada = await _person("ada", "1")
    installation_id = await _install(ada, _bundle(permissions=["storage"]))
    await PluginInstallations.share(installation_id, ada, ["acme/app"])
    plugin = await _installed(await PluginInstallations.get(installation_id, ada), ada)
    monkeypatch.setattr(
        repo_cache,
        "read_cached_repos",
        AsyncMock(return_value=({"repositories": [{"full_name": "acme/app"}]}, 0)),
    )
    github = AsyncMock(return_value="token")
    monkeypatch.setattr(repo_access, "require_repo_access_for_user", github)
    body = DocumentWrite(repository="acme/app", document={"body": "original"})
    await plugin_routes.api_put_plugin_document("notes", "first", body, plugin)
    assert await plugin.user.can_read_repository("acme/app")

    github.side_effect = HTTPException(404)
    with pytest.raises(HTTPException) as put_denied:
        await plugin_routes.api_put_plugin_document("notes", "second", body, plugin)
    assert put_denied.value.status_code == 403
    with pytest.raises(HTTPException) as delete_denied:
        await plugin_routes.api_delete_plugin_document("notes", "first", plugin, "acme/app")
    assert delete_denied.value.status_code == 403

    scope = DocumentScope(repository="acme/app")
    assert await plugin.documents.get("notes", scope, "first") is not None
    assert await plugin.documents.get("notes", scope, "second") is None


async def test_a_repository_read_is_trusted_only_while_github_says_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = User(identities=[UserIdentity(provider="github", external_id="1", login="ada")])
    answers: list[int] = []
    asked = 0

    async def github(_login: str, _repository: str) -> str:
        nonlocal asked
        asked += 1
        if answers and (status := answers.pop(0)) != 200:
            raise HTTPException(status)
        return "token"

    monkeypatch.setattr(repo_access, "require_repo_access_for_user", github)
    # A plugin checks on every keystroke, and GitHub is asked once a window.
    assert await ada.can_read_repository("acme/app")
    assert await ada.can_read_repository("acme/app")
    assert asked == 1
    # A no is never kept, so access granted on GitHub shows at once.
    ttl_cache.clear()
    answers.append(404)
    assert not await ada.can_read_repository("acme/app")
    assert await ada.can_read_repository("acme/app")
    # A yes that expired never stands in for a check that failed.
    monkeypatch.setattr(github_repos, "ACCESS_FRESH_MS", 0)
    ttl_cache.clear()
    assert await ada.can_read_repository("acme/app")
    answers.append(401)
    with pytest.raises(HTTPException):
        await ada.can_read_repository("acme/app")


async def test_can_read_repository_reuses_fresh_shared_repo_cache_bounded_by_remaining_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.github import repo_cache
    from openswe.github.repos import ACCESS_FRESH_MS

    ada = User(identities=[UserIdentity(provider="github", external_id="1", login="ada")])
    asked = 0
    now = 100.0

    async def github(_login: str, _repository: str) -> str:
        nonlocal asked
        asked += 1
        return "token"

    monkeypatch.setattr(repo_access, "require_repo_access_for_user", github)
    monkeypatch.setattr(ttl_cache, "_now", lambda: now)
    read_cache = AsyncMock(
        return_value=({"repositories": [{"full_name": "Acme/App"}]}, ACCESS_FRESH_MS - 500)
    )
    monkeypatch.setattr(repo_cache, "read_cached_repos", read_cache)
    ttl_cache.clear()

    assert await ada.can_read_repository("acme/app")
    assert asked == 0
    # Advances past the remaining 0.5s window: must re-check rather than lasting another 60s.
    now += 0.6
    read_cache.return_value = None
    assert await ada.can_read_repository("acme/app")
    assert asked == 1


async def test_bundle_route_supports_etag_304_without_loading_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import Request, Response

    version_id = uuid4()
    installation = SimpleNamespace(
        id=uuid4(),
        version=SimpleNamespace(id=version_id),
    )
    plugin = SimpleNamespace(installation=installation)
    bundle_loader = AsyncMock(return_value="<html>hi</html>")
    monkeypatch.setattr(PluginInstallations, "bundle", bundle_loader)

    def _request(if_none_match: str | None = None) -> Request:
        headers = [(b"if-none-match", if_none_match.encode())] if if_none_match is not None else []
        return Request({"type": "http", "method": "GET", "path": "/bundle", "headers": headers})

    res = Response()
    body = await plugin_routes.api_plugin_bundle(_request(), res, plugin)  # type: ignore[arg-type]
    assert isinstance(body, plugin_routes.BundleResponse)
    assert body.html == "<html>hi</html>"
    assert res.headers["etag"] == f'"{version_id}"'
    assert res.headers["cache-control"] == "private, no-cache"
    assert bundle_loader.await_count == 1

    not_modified = await plugin_routes.api_plugin_bundle(
        _request(f'"{version_id}"'),
        Response(),
        plugin,  # type: ignore[arg-type]
    )
    assert isinstance(not_modified, Response)
    assert not_modified.status_code == 304
    assert bundle_loader.await_count == 1


async def test_attachment_route_revalidates_with_etag_and_enforces_access() -> None:
    from fastapi import Request

    from openswe.plugins.installed import RepositoryNotGranted

    def _request(if_none_match: str | None = None) -> Request:
        headers = [(b"if-none-match", if_none_match.encode())] if if_none_match is not None else []
        return Request({"type": "http", "method": "GET", "path": "/att", "headers": headers})

    plugin = SimpleNamespace(
        document_scope=AsyncMock(return_value=DocumentScope(repository="acme/app")),
        documents=SimpleNamespace(
            attachment=AsyncMock(
                return_value=SimpleNamespace(
                    content=b"png-v1", content_type="image/png", etag='"etag-v1"'
                )
            )
        ),
    )
    first = await plugin_routes.api_get_plugin_attachment(
        _request(),
        "captures",
        "a.png",
        plugin,  # type: ignore[arg-type]
        key="pulls/1/r1",
        repository="acme/app",
    )
    assert first.status_code == 200
    assert first.headers["cache-control"] == "private, no-cache"
    assert first.headers["etag"] == '"etag-v1"'

    not_modified = await plugin_routes.api_get_plugin_attachment(
        _request('"etag-v1"'),
        "captures",
        "a.png",
        plugin,  # type: ignore[arg-type]
        key="pulls/1/r1",
        repository="acme/app",
    )
    assert not_modified.status_code == 304
    assert not_modified.headers["cache-control"] == "private, no-cache"

    # Replacement under the same name returns fresh bytes immediately.
    plugin.documents.attachment.return_value = SimpleNamespace(
        content=b"png-v2", content_type="image/png", etag='"etag-v2"'
    )
    replaced = await plugin_routes.api_get_plugin_attachment(
        _request('"etag-v1"'),
        "captures",
        "a.png",
        plugin,  # type: ignore[arg-type]
        key="pulls/1/r1",
        repository="acme/app",
    )
    assert replaced.status_code == 200
    assert replaced.body == b"png-v2"
    assert replaced.headers["etag"] == '"etag-v2"'

    # Unsharing/revoking repository access still fails immediately even with a matching ETag.
    plugin.document_scope = AsyncMock(side_effect=RepositoryNotGranted("acme/app"))
    with pytest.raises(HTTPException) as exc_info:
        await plugin_routes.api_get_plugin_attachment(
            _request('"etag-v2"'),
            "captures",
            "a.png",
            plugin,  # type: ignore[arg-type]
            key="pulls/1/r1",
            repository="acme/app",
        )
    assert exc_info.value.status_code == 403


async def test_a_room_stream_ends_once_its_repository_is_unshared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await _person("ada", "1")
    installation_id = await _install(ada, _bundle(permissions=["realtime"]))
    await PluginInstallations.share(installation_id, ada, ["acme/app"])

    async def readable(_user: User, _repository: str) -> bool:
        return True

    monkeypatch.setattr(User, "can_read_repository", readable)
    # Access is checked again each heartbeat.
    monkeypatch.setattr(plugin_routes, "ROOM_HEARTBEAT_SECONDS", 0.01)
    plugin = await _installed(await PluginInstallations.get(installation_id, ada), ada)
    stream = _RoomStream(plugin, [RoomJoin(room="draft", repository="acme/app")])
    await stream.join()
    frames = stream.events()
    assert (await anext(frames)).startswith("event: synced")
    assert await anext(frames) == ": keep-alive\n\n"

    await PluginInstallations.unshare(installation_id, ada, "acme/app")

    async def rest() -> list[str]:
        return [frame async for frame in frames]

    assert set(await asyncio.wait_for(rest(), 5)) <= {": keep-alive\n\n"}


async def test_compacting_a_room_keeps_what_came_after() -> None:
    ada = await _person("ada", "1")
    plugin = (await PluginInstallations.get(await _install(ada), ada)).plugin
    room = Room(plugin, DocumentScope(repository="acme/app"), "draft/page.md")
    other = Room(plugin, DocumentScope(repository="acme/web"), "draft/page.md")
    first = await room.append(b"one", by=ada)
    await room.append(b"two", by=ada)
    await other.append(b"elsewhere", by=ada)
    second = await room.compact(b"one+two", through=first + 1, by=ada)
    await room.append(b"three", by=ada)

    assert [u.payload for u in await room.since(0)] == [b"one+two", b"three"]
    assert [u.payload for u in await room.since(second)] == [b"three"]
    assert [u.payload for u in await other.since(0)] == [b"elsewhere"]


async def test_room_updates_commit_in_sequence_order(monkeypatch: pytest.MonkeyPatch) -> None:
    ada = await _person("ada", "1")
    plugin = (await PluginInstallations.get(await _install(ada), ada)).plugin
    room = Room(plugin, DocumentScope(repository="acme/app"), "draft/page.md")
    inserted, release = asyncio.Event(), asyncio.Event()
    notify = Room._notify

    async def hold_first(self, session, event):
        if not inserted.is_set():
            inserted.set()
            await release.wait()
        await notify(self, session, event)

    monkeypatch.setattr(Room, "_notify", hold_first)
    first = asyncio.create_task(room.append(b"one", by=ada))
    second = None
    try:
        await asyncio.wait_for(inserted.wait(), 2)
        second = asyncio.create_task(room.append(b"two", by=ada))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), 0.1)
        assert await room.since(0) == []
    finally:
        release.set()
        await first
        if second is not None:
            await second
    assert [update.payload for update in await room.since(0)] == [b"one", b"two"]


async def test_document_changes_reach_only_people_who_can_read_their_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada, bob = await _person("ada", "1"), await _person("bob", "2")
    plugin = (await PluginInstallations.get(await _install(ada), ada)).plugin

    async def readable(_user: User, repository: str) -> bool:
        return repository == "acme/app"

    monkeypatch.setattr(User, "can_read_repository", readable)
    keys = {
        DocumentScope(repository="acme/app").topic_key(plugin, "comments"),
        DocumentScope(repository="acme/secret").topic_key(plugin, "comments"),
        DocumentScope(user_id=ada).topic_key(plugin, "notes"),
        DocumentScope(user_id=bob).topic_key(plugin, "notes"),
    }

    allowed = await _readable_plugin_documents({"sub": "ada", "user_id": str(ada)}, keys)

    assert allowed == {
        DocumentScope(repository="acme/app").topic_key(plugin, "comments"),
        DocumentScope(user_id=ada).topic_key(plugin, "notes"),
    }
