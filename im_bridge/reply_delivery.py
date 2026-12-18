"""Delivery formatting; never changes stored replies or asks the model again."""
from __future__ import annotations

import logging
from pathlib import Path
import re
import tempfile
from .reply_attribution import signed_text

logger = logging.getLogger(__name__)


class DeliveryUnconfirmed(RuntimeError):
    """The transport may have sent something. Never switch to another format."""


def chunks(text, byte_limit=3000):
    """UTF-8 safe pieces; prefer line boundaries without dropping characters."""
    current = ""
    for char in text:
        if len((current + char).encode("utf-8")) > byte_limit and current:
            split = current.rfind("\n")
            if split >= len(current) // 2:
                yield current[:split + 1]
                current = current[split + 1:]
            else:
                yield current
                current = ""
        current += char
    if current:
        yield current


def introduction(text, byte_limit=3000):
    # An extract, labelled as such: no invented summary and no extra LLM call.
    without_code = re.sub(r"```.*?(?:```|$)", "", text, flags=re.S)
    lines = [re.sub(r"^[#>\s*\-]+", "", line).strip() for line in without_code.splitlines()]
    # Keep the most useful lines, including the actual rows of Markdown tables.
    items = []
    for line in lines:
        if not line or line.endswith(("如下：", "如下:", "如下。")):
            continue
        if line.startswith("|"):
            cells = [v.strip() for v in line.strip("|").split("|")]
            if all(re.fullmatch(r"[: -]*", v) for v in cells):
                continue
            line = " · ".join(cells)
        line = line.replace("**", "").strip()
        if line and line not in items:
            items.append(line[:104] + ("…" if len(line) > 104 else ""))
        if len(items) >= 6:
            break
    excerpt = "\n".join(items) or "完整回复"
    excerpt = excerpt.encode()[:max(100, min(1100, byte_limit - 128))].decode("utf-8", "ignore")
    return f"内容较长，已整理为 Markdown 文件。\n内容摘录：{excerpt}\n完整正文见附件。"


def markdown_filename(text):
    title = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", text.splitlines()[0].lstrip("# "))[:36].strip("_")
    return (title or "完整回复") + ".md"


def deliver_reply(response, send_text, send_file, *, threshold=2000, byte_limit=3000):
    """Callbacks must raise or return False on failure. Temporary files are private."""
    def verify():
        if getattr(response, "before_send", None) and not response.before_send():
            raise PermissionError("群聊权限或工作空间已变化，停止投递")

    def text_send(text):
        verify()
        if send_text(text) is False:
            raise RuntimeError("文本发送失败")

    def file_send(path):
        verify()
        if send_file(path) is False:
            raise RuntimeError("附件发送失败")

    threshold = threshold if isinstance(threshold, int) and threshold > 0 else 2000
    byte_limit = byte_limit if isinstance(byte_limit, int) and byte_limit >= 512 else 3000
    footer = getattr(response, "reply_footer", "")
    full_text = signed_text(response.text, footer)
    long = len(response.text) > threshold or len(response.text.encode("utf-8")) > byte_limit
    separate_footer = bool(footer and (long or response.file_paths or len(full_text.encode("utf-8")) > byte_limit))
    if response.text and long and getattr(response, "inline_only", False) is True:
        for part in chunks(response.text, byte_limit):
            text_send(part)
    elif response.text and long:
        try:
            with tempfile.TemporaryDirectory(prefix="harness-reply-") as folder:
                path = Path(folder) / markdown_filename(response.text)
                path.write_text(full_text, encoding="utf-8")
                path.chmod(0o600)
                text_send(introduction(response.text, byte_limit))
                file_send(str(path))
        except PermissionError:
            raise
        except DeliveryUnconfirmed:
            raise
        except Exception:
            logger.warning("Markdown delivery unavailable; falling back to text", exc_info=False)
            text_send("Markdown 附件未能完成发送，以下为完整正文（分段）：")
            for part in chunks(response.text, byte_limit):
                text_send(part)
    elif response.text:
        text_send(response.text if separate_footer else full_text)
    # Existing output attachments are independent of the generated MD.
    for path in response.file_paths:
        file_send(path)
    if separate_footer:
        text_send(footer)


def delivery_options(router):
    server = getattr(getattr(router, "config", None), "server", None)
    return dict(threshold=getattr(server, "long_reply_threshold", 2000),
                byte_limit=getattr(server, "reply_chunk_bytes", 3000))
