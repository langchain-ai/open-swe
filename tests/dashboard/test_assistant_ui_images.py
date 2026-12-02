import pytest
from fastapi import HTTPException

from openswe.slack.staged_files import SlackFileEntry, StagedSlackFile
from openswe.threads import runs
from openswe.threads.runs import _dashboard_images_from_content
from tests.support.models import TestModels


@pytest.mark.parametrize(
    "url", ["data:image/png;base64,aGVsbG8=", {"url": "data:image/png;base64,aGVsbG8="}]
)
def test_native_image_blocks_are_validated_against_the_model(
    text_only_model: str, url: str | dict[str, str]
) -> None:
    content = [{"type": "image_url", "image_url": url}]
    images = _dashboard_images_from_content(content)
    assert len(images) == 1
    assert images[0].mime_type == "image/png"
    assert images[0].base64 == "aGVsbG8="
    with pytest.raises(HTTPException) as failure:
        runs._image_blocks(images, model_id=text_only_model)
    assert failure.value.status_code == 422


@pytest.mark.parametrize(
    "url", ["https://example.com/image.png", "data:image/png,hello", "not an image"]
)
def test_native_image_blocks_reject_unsupported_sources(url: str) -> None:
    with pytest.raises(HTTPException) as failure:
        _dashboard_images_from_content([{"type": "image_url", "image_url": {"url": url}}])
    assert failure.value.status_code == 422


@pytest.mark.parametrize(
    "image",
    [
        {"type": "image", "base64": "aGk=", "mime_type": "image/png", "file_name": "a.png"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}},
    ],
)
async def test_mixed_attachments_stage_the_same_bytes_they_are_stored_as(
    monkeypatch: pytest.MonkeyPatch, image: dict[str, object]
) -> None:
    queued: list[SlackFileEntry] = []

    async def queue(
        thread_id: str, entries: list[SlackFileEntry], *, directory: str
    ) -> list[StagedSlackFile]:
        queued.extend(entries)
        return [StagedSlackFile(e.name, f"{directory}/{e.name}") for e in entries]

    monkeypatch.setattr(runs, "queue_slack_files", queue)
    pdf = {"type": "file", "base64": "cGRm", "mime_type": "application/pdf", "file_name": "a.pdf"}
    content = [image] * 6 + [pdf] * 11
    images = _dashboard_images_from_content(content)
    assert len(runs._image_blocks(images, model_id=TestModels.DEFAULT)) == 6
    files = [*images, *runs.DashboardImageBody.files_in(content)]

    paths = await runs.DashboardImageBody.stage_files("t1", files, message_id="m1")
    pending = runs._pending_attachments(files, "m1")

    assert len(queued) == len(pending) == 17
    assert len({entry.attachment_id for entry in queued}) == 17
    assert [entry.attachment_id for entry in queued] == [file.attachment_id for file in pending]
    assert [file.data for file in pending] == [b"hi"] * 6 + [b"pdf"] * 11
    assert paths == [f"/workspace/.open-swe/attachments/{entry.name}" for entry in queued]
    assert all(entry.name.endswith(".png") for entry in queued[:6])
    assert all(entry.name == "a.pdf" for entry in queued[6:])
    if image["type"] == "image":
        assert queued[0].name == "a.png"


def test_attachment_batches_reject_excessive_total_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runs, "_MAX_DASHBOARD_IMAGES_BASE64", 20)
    monkeypatch.setattr(runs, "_MAX_DASHBOARD_FILES_BASE64", 40)
    image = runs.DashboardImageBody(base64="aGk=", mimeType="image/png")
    with pytest.raises(HTTPException) as failure:
        runs._image_blocks([image] * 6, model_id=TestModels.DEFAULT)
    assert failure.value.status_code == 413
    with pytest.raises(HTTPException) as failure:
        runs.DashboardImageBody.files_in(
            [{"type": "file", "base64": "aGk=", "mime_type": "text/plain"}] * 11
        )
    assert failure.value.status_code == 413


def test_unsupported_file_types_are_stored_as_opaque_bytes() -> None:
    files = runs.DashboardImageBody.files_in(
        [{"type": "file", "base64": "aGk=", "mime_type": "text/html", "file_name": "a.html"}]
    )
    pending = runs._pending_attachments(files, "m1")

    assert pending[0].mime_type == "application/octet-stream"
    assert pending[0].data == b"hi"


async def test_retried_run_start_stages_files_under_the_same_attachment_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def queue(
        thread_id: str, entries: list[SlackFileEntry], *, directory: str
    ) -> list[StagedSlackFile]:
        return [StagedSlackFile(e.name, f"{directory}/{e.name}") for e in entries]

    monkeypatch.setattr(runs, "queue_slack_files", queue)

    async def stage() -> tuple[list[runs.DashboardImageBody], list[str]]:
        pdf = {
            "type": "file",
            "base64": "aGk=",
            "mime_type": "application/pdf",
            "file_name": "a.pdf",
        }
        files = [
            *_dashboard_images_from_content(
                [{"type": "image_url", "image_url": "data:image/png;base64,aGk="}]
            ),
            *runs.DashboardImageBody.files_in([pdf]),
        ]
        paths = await runs.DashboardImageBody.stage_files("t1", files, message_id="m1")
        return files, paths

    (first, first_paths), (retry, retry_paths) = await stage(), await stage()
    assert [file.attachment_id for file in first] == [file.attachment_id for file in retry]
    assert first_paths == retry_paths
