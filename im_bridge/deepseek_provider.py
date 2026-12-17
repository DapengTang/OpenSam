"""Direct DeepSeek API transport and CyberSAM's local credential."""
from __future__ import annotations

import json
import os
import time

import httpx

from . import usage_meter
from .deepseek_credentials import DeepSeekCredentials, LoopError

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
ENDPOINT = "https://api.deepseek.com/chat/completions"


class ReplyFormatError(LoopError):
    """The model returned a completion but its structured content is invalid."""


class DeepSeekProvider:
    def __init__(self, store, authorize_model=None):
        self.store = store
        self.authorize_model = authorize_model
        # A separately packaged local entry can use the same Keychain account
        # while keeping its conversations in an isolated database.
        directory = os.environ.get("CYBERSAM_DEEPSEEK_PROFILE") or store.path.parent
        self.credentials = DeepSeekCredentials(directory)

    def connection(self):
        from .component_setup import SamConnection, sam_connection
        return sam_connection(self.store) if hasattr(self.store, "connect") else SamConnection()

    def credential(self, endpoint=None):
        endpoint = endpoint or self.connection().url
        if endpoint == ENDPOINT:
            return self.credentials.read()
        from .component_setup import key_store
        secret = key_store(self.store, "sam", endpoint).read()
        if not secret:
            raise LoopError("请为当前 SAM 接口保存独立的 API Key。")
        return secret

    def save_key(self, value, *, endpoint=None):
        endpoint = endpoint or self.connection().url
        if endpoint == ENDPOINT:
            return self.credentials.save(value)
        from .component_setup import key_store
        from .deepseek_credentials import validate_key
        vault = key_store(self.store, "sam", endpoint)
        vault.write(validate_key(value))
        if vault.read() != value:
            raise LoopError("钥匙串写入后的核对失败。")

    def check(self):
        from .desktop_services import StartupError
        try:
            choice = self.connection()
            if not choice.enabled:
                raise LoopError("SAM 已在配置引导中停用。")
            key = self.credential(choice.url)
            response = httpx.get(choice.url.removesuffix("/chat/completions").rstrip("/") + "/models", headers={"Authorization": "Bearer " + key},
                                 timeout=5, follow_redirects=False)
            if response.status_code != 200:
                raise LoopError(f"DeepSeek 模型检查失败（HTTP {response.status_code}），请核对凭据和账户权限。")
            ids = {model["id"] for model in response.json()["data"]}
            accepted = {choice.profile, "deepseek-v4-flash"} if choice.profile == FLASH else {choice.profile}
            if not ids.intersection(accepted) or choice.model not in ids:
                raise LoopError("当前接口未列出所配置的接待模型和推理模型。")
            return "已通过 DeepSeek 账户与模型检查"
        except LoopError as error:
            raise StartupError(str(error)) from None
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            raise StartupError("无法完成 DeepSeek 模型检查，请核对网络后重试。") from None

    def json_reply(self, model, messages, deadline, **options):
        message = self.complete(model, messages, deadline, response_format={"type": "json_object"}, **options)
        try:
            value = json.loads(message["content"])
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (KeyError, TypeError, ValueError):
            raise ReplyFormatError(f"DeepSeek {model} 返回的数据格式无效，本轮未完成。") from None

    def complete(self, model, messages, deadline, **options):
        if self.authorize_model:
            self.authorize_model(model)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LoopError("本轮 DeepSeek 处理超时，请稍后重试。")
        choice = self.connection()
        if not choice.enabled:
            raise LoopError("SAM 已在配置引导中停用。")
        payload = {"model": {FLASH: choice.profile, PRO: choice.model}.get(model, model), "messages": messages, "max_tokens": 3500,
                   "thinking": {"type": "disabled"}, **options}
        try:
            response = usage_meter.post("deepseek", httpx.post, choice.url, json=payload, follow_redirects=False,
                headers={"Authorization": "Bearer " + self.credential(choice.url)},
                timeout=httpx.Timeout(min(90 if model == PRO else 45, remaining), connect=min(5, remaining)))
        except httpx.HTTPError:
            raise LoopError("无法连接 DeepSeek 或等待回复超时，请检查网络后重试。") from None
        if self.authorize_model:
            self.authorize_model(model)
        if response.status_code != 200:
            reasons = {401: "凭据未通过认证", 402: "账户余额不足", 403: "账户未获得模型访问权限",
                       429: "请求过于频繁，请稍后重试"}
            reason = reasons.get(response.status_code, "模型请求未完成")
            raise LoopError(f"DeepSeek {model} {reason}（HTTP {response.status_code}）。")
        try:
            choice = response.json()["choices"][0]
            if choice["finish_reason"] not in {"stop", "tool_calls"} or not isinstance(choice["message"], dict):
                raise ValueError
            return choice["message"]
        except (KeyError, IndexError, TypeError, ValueError):
            raise LoopError("DeepSeek 回复不完整，本轮修改未保存。") from None
