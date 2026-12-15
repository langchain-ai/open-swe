"""Slack message content for prompts, independent of mention and command routing."""

from collections.abc import Mapping
from html import escape

from runtime_api.slack import SlackNotice


class SlackContent:
    @staticmethod
    def items(value: object) -> list[dict[str, object]]:
        return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []

    @classmethod
    def table(cls, rows: object) -> str:
        if not isinstance(rows, list):
            return ""
        cells = [
            [cls.render(cell).strip().replace("|", r"\|").replace("\n", "<br>") for cell in row]
            for row in rows
            if isinstance(row, list)
        ]
        width = max(map(len, cells), default=0)
        if not width:
            return ""
        cells.insert(1, ["---"] * width)
        return "\n".join("| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in cells)

    @classmethod
    def render(cls, node: object) -> str:
        if isinstance(node, (str, int, float)):
            return str(node)
        if not isinstance(node, dict):
            return ""
        kind = node.get("type")
        if kind in ("actions", "button"):
            return ""
        if kind == "table":
            return cls.table(node.get("rows"))
        if kind == "divider":
            return "---"
        if kind == "user":
            return f"<@{node.get('user_id')}>"
        if kind == "channel":
            return f"<#{node.get('channel_id')}>"
        if kind == "usergroup":
            return f"<!subteam^{node.get('usergroup_id')}>"
        if kind == "broadcast":
            return f"<!{node.get('range')}>"
        if kind == "emoji":
            return f":{node.get('name')}:"
        if kind == "date":
            return str(node.get("fallback") or node.get("timestamp", ""))
        if kind == "raw_number":
            return str(node.get("value", node.get("number", node.get("text", ""))))
        text = cls.render(node.get("text"))
        if kind in ("text", "raw_text", "plain_text"):
            text = escape(text, quote=False)
        if kind == "link":
            url = escape(str(node.get("url", "")), quote=False).replace("|", "%7C")
            text = escape(text, quote=False).replace("|", "&#124;")
            return f"<{url}|{text}>" if text and text != url else url
        style = node.get("style")
        if kind == "text" and isinstance(style, dict):
            for key, mark in [("code", "`"), ("bold", "**"), ("italic", "_"), ("strike", "~~")]:
                if style.get(key):
                    text = mark + text + mark
        children = [cls.render(child) for child in cls.items(node.get("elements"))]
        if kind == "rich_text_list":
            indent = node.get("indent", 0)
            pad = "  " * min(8, max(0, indent)) if isinstance(indent, int) else ""
            offset = node.get("offset", 0)
            start = 1 + offset if isinstance(offset, int) else 1
            return "\n".join(
                pad + (f"{i}. " if style == "ordered" else "- ") + line
                for i, line in enumerate(children, start)
            )
        if kind == "rich_text_section":
            return "".join(children)
        if kind == "rich_text_quote":
            return "> " + "".join(children).replace("\n", "\n> ")
        if kind == "rich_text_preformatted":
            return "```\n" + "".join(children).rstrip("\n") + "\n```"
        parts = [
            cls.render(node.get("title")),
            text,
            *children,
            cls.render(node.get("accessory")),
            *(cls.render(field) for field in cls.items(node.get("fields"))),
        ]
        parts.extend(
            cls.render(node.get(key))
            for key in ("alt_text", "image_url", "video_url", "external_id")
        )
        return "\n".join(filter(None, parts))

    @classmethod
    def body(cls, message: Mapping[str, object]) -> str:
        markers = SlackNotice.block_ids(message)
        blocks = [
            block
            for block in cls.items(message.get("blocks"))
            if block.get("type") != "context" or str(block.get("block_id")) not in markers
        ]
        rendered = "\n".join(filter(None, map(cls.render, blocks))).strip()
        fallback = message.get("text")
        plain = fallback.strip() if isinstance(fallback, str) else ""
        if not rendered:
            return plain
        if (
            plain
            and (
                markers
                or message.get("bot_id")
                or message.get("app_id")
                or not any(b.get("type") == "rich_text" for b in blocks)
            )
            and " ".join(plain.split()) not in " ".join(rendered.split())
        ):
            return plain + "\n" + rendered
        return rendered

    @classmethod
    def attachment(cls, item: Mapping[str, object]) -> str:
        parts = [cls.render(item.get(key)) for key in ("pretext", "title", "title_link")]
        parts.append(cls.body(item))
        for field in cls.items(item.get("fields")):
            parts.extend(cls.render(field.get(key)) for key in ("title", "value"))
        parts.extend(cls.render(item.get(key)) for key in ("image_url", "footer"))
        parts.append(cls.files(item))
        return "\n".join(filter(None, parts)) or cls.render(item.get("fallback"))

    @classmethod
    def message(cls, message: Mapping[str, object]) -> str:
        body = cls.body(message)
        parts = [body]
        for item in cls.items(message.get("attachments")):
            if any(
                item.get(key)
                for key in (
                    "is_share",
                    "is_msg_unfurl",
                    "is_reply_unfurl",
                    "is_app_unfurl",
                    "from_url",
                )
            ):
                continue
            content = cls.attachment(item)
            if content and " ".join(content.split()) not in " ".join(body.split()):
                parts.append(content)
        return "\n".join(filter(None, parts))

    @classmethod
    def files(cls, message: Mapping[str, object]) -> str:
        labels = []
        for file in cls.items(message.get("files")):
            name = file.get("name") or file.get("title")
            if (
                isinstance(name, str)
                and not file.get("is_deleted")
                and file.get("mode") != "tombstone"
            ):
                labels.append(f"[attached: {' '.join(name.split())[:256]}]")
        return " ".join(labels)
