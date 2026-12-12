"""Generic HTTP agent client.

Works with any agent that exposes an OpenAI-compatible API:
  - Open Code (cloud deployment)
  - vLLM / Ollama with OpenAI-compatible API
  - Any custom agent server that accepts {messages: [{role, content}]}

This makes the IM bridge fully portable to cloud environments.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from . import usage_meter
from .agent_base import AgentClient, AgentResult, SessionContext
from .config_loader import AgentHTTPConfig

logger = logging.getLogger(__name__)
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class HTTPAgentClient(AgentClient):
    """Generic agent client that talks to any HTTP API endpoint.

    Supports two response formats:
    - OpenAI-compatible: {"choices": [{"message": {"content": "..."}}]}
    - Plain text: response body is the agent's output directly
    - Custom JSON path: configurable via response_text_path
    """

    def __init__(self, config: AgentHTTPConfig):
        self.config = config

    @property
    def name(self) -> str:
        return self.config.name or "http-agent"

    def execute(self, prompt: str, file_paths: list[str] | None = None,
                session_ctx: SessionContext | None = None, sender_name: str = "", *,
                history: list[dict] | None = None, image=None) -> AgentResult:
        full_prompt = self._build_prompt(prompt, file_paths or [])
        if session_ctx and session_ctx.reply_as:
            from .agent_base import personal_reply_instructions
            full_prompt = personal_reply_instructions(session_ctx.reply_as) + "\n[群消息]\n" + full_prompt

        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        body = self._build_request_body(full_prompt, file_paths or [])
        if image is not None:
            if self.config.request_format != "openai":
                return AgentResult(False, error="当前 HTTP 接口不支持图片输入。")
            encoded = base64.b64encode(image.data).decode("ascii")
            body["messages"][-1]["content"] = [
                {"type": "text", "text": full_prompt},
                {"type": "image_url", "image_url": {"url": f"data:{image.mime};base64,{encoded}"}},
            ]
        if history and self.config.request_format == "openai":
            body["messages"] = [*history, *body["messages"]]

        if session_ctx:
            if session_ctx.native_session_id:
                body["session_id"] = session_ctx.native_session_id
            if session_ctx.working_dir:
                body["working_dir"] = session_ctx.working_dir
            if session_ctx.task_id:
                body["task_id"] = session_ctx.task_id

        url = self.config.base_url.rstrip("/") + self.config.endpoint
        if self.config.model == "archatlas-memory":
            if not session_ctx or not session_ctx.memory_envelope:
                return AgentResult(False, error="记忆桥需要 v2 私有请求。")
            url = url.removesuffix("/v1/chat/completions").removesuffix("/v2/chat/completions") + "/v2/chat/completions"
            body.update(session_ctx.memory_envelope)
        logger.info("Calling HTTP agent: %s %s", self.name, url)

        try:
            if self.config.model == "archatlas-memory":
                with httpx.Client(trust_env=False, follow_redirects=False) as client:
                    resp = usage_meter.post("http", client.post, url, json=body, headers=headers, timeout=self.config.timeout)
            else:
                resp = usage_meter.post("http", httpx.post, url, json=body, headers=headers, timeout=self.config.timeout)
            resp.raise_for_status()

            if history is not None and self.config.request_format == "openai":
                payload = resp.json()
                text = payload["choices"][0]["message"]["content"]
                if not isinstance(text, str):
                    return AgentResult(False, error="HTTP Agent response did not include text")
            else:
                text = self._extract_response(resp)
                try:
                    payload = resp.json()
                except (json.JSONDecodeError, ValueError):
                    payload = None
            native_session_id = self._extract_session_id(payload)
            meta = payload if isinstance(payload, dict) else {}
            title = meta.get("session_name") if native_session_id else None
            if not native_session_id and session_ctx and session_ctx.native_session_id:
                native_session_id = session_ctx.native_session_id
            files = self._extract_files(resp)

            return AgentResult(
                success=True,
                text=text,
                files=files,
                native_session_id=native_session_id,
                native_session_name=title if isinstance(title, str) else "",
                task_completed=meta.get("task_completed") is True and resp.status_code != 202,
            )
        except httpx.HTTPStatusError as e:
            return AgentResult(
                success=False,
                error=f"HTTP {e.response.status_code}: {e.response.text[:500]}",
            )
        except Exception as e:
            return AgentResult(success=False, error=str(e))

    def _build_request_body(self, prompt: str, file_paths: list[str]) -> dict:
        content = prompt
        if file_paths and self.config.include_file_contents:
            content += "\n\nAttached files:\n"
            for fp in file_paths:
                p = Path(fp)
                if p.exists() and p.stat().st_size < 100_000:
                    try:
                        content += f"\n--- {p.name} ---\n{p.read_text(encoding='utf-8', errors='replace')}\n"
                    except Exception:
                        content += f"\n--- {p.name} --- (binary, not included)\n"
                else:
                    content += f"\n--- {p.name} --- (path: {fp})\n"

        if self.config.request_format == "openai":
            return {
                "model": self.config.model,
                "messages": [{"role": "user", "content": content}],
                "stream": False,
                **self.config.extra_params,
            }
        elif self.config.request_format == "simple":
            return {
                "prompt": content,
                **self.config.extra_params,
            }
        else:
            return {
                "input": content,
                **self.config.extra_params,
            }

    def _extract_response(self, resp: httpx.Response) -> str:
        if self.config.response_text_path:
            data = resp.json()
            for key in self.config.response_text_path.split("."):
                data = data.get(key, {}) if isinstance(data, dict) else data
            return str(data) if data else ""

        try:
            data = resp.json()
            if isinstance(data, dict):
                if "choices" in data:
                    return (
                        data.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content", "")
                    )
                if "response" in data:
                    return data["response"]
                if "output" in data:
                    return data["output"]
                if "text" in data:
                    return data["text"]
                return json.dumps(data, ensure_ascii=False)
            return str(data)
        except (json.JSONDecodeError, ValueError):
            return resp.text

    @staticmethod
    def _extract_session_id(data: object) -> str:
        if isinstance(data, dict):
            raw = data.get("session_id")
            if isinstance(raw, str) and _SESSION_ID.fullmatch(raw.strip()):
                return raw.strip()
        return ""

    def _extract_files(self, resp: httpx.Response) -> list[str]:
        return []

    @staticmethod
    def _build_prompt(text: str, file_paths: list[str]) -> str:
        prompt = text
        if file_paths:
            prompt += "\n\nAttached files:"
            for fp in file_paths:
                prompt += f"\n  - {fp}"
        return prompt
