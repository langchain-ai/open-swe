from langchain_quickjs._format import (
    render_result,
    truncate_text_blocks,
)

_IMAGE = {"type": "image", "base64": "aGk=", "mime_type": "image/png"}


def _texts(blocks: list[dict[str, str]]) -> list[str]:
    return [block["text"] for block in blocks if block["type"] == "text"]


def test_text_returned_with_an_image_shares_the_result_limit() -> None:
    _, blocks = render_result(["a" * 80, _IMAGE, "b" * 80])
    assert blocks is not None

    limited = truncate_text_blocks(blocks, 130)

    assert _texts(limited) == ["a" * 80, "b" * 27, "… [truncated 53 chars]"]
    assert limited[1] == _IMAGE


def test_text_past_the_limit_collapses_into_one_marker() -> None:
    _, blocks = render_result(["x" * 1000, _IMAGE, *["y"] * 5000])
    assert blocks is not None

    limited = truncate_text_blocks(blocks, 1000)

    assert sum(len(text) for text in _texts(limited)) <= 1000
    assert _texts(limited)[-1] == "… [truncated 5024 chars]"
    assert _IMAGE in limited


def test_text_within_the_limit_is_unchanged() -> None:
    _, blocks = render_result(["a" * 10, _IMAGE])
    assert blocks is not None

    assert truncate_text_blocks(blocks, 100) == blocks
