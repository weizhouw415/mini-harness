from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from io import StringIO
from typing import Protocol

import httpx

from harness.config import ModelConfig


class LLM(Protocol):
    async def complete(self, messages: list[dict], tools: list[dict]) -> dict: ...


class ModelError(RuntimeError):
    pass


class TransientModelError(ModelError):
    """A model response was interrupted and may be retried safely."""


class UnsupportedImageInput(ModelError):
    """The provider explicitly rejected image input for this model."""


class ContextOverflowError(ModelError):
    """The provider rejected the prompt as longer than the model's context window."""


@dataclass
class ModelRetries:
    used: int = 0
    reasoning_none: bool = False

    def take(self) -> bool:
        if self.used >= 2:
            return False
        self.used += 1
        return True

    async def backoff(self) -> None:
        await asyncio.sleep(2 ** (self.used - 1))


DeltaHandler = Callable[[dict[str, str]], None]
_REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")
_TOOL_FINISH = {"tool_calls", "function_call"}
_SUCCESSFUL_FINISH = {"stop", "end_turn", *_TOOL_FINISH}


def _reasoning(delta: dict) -> str | None:
    for name in _REASONING_FIELDS:
        value = delta.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def _error_detail(error: object) -> str:
    message = error.get("message") if isinstance(error, dict) else error
    return f" {message[:500]}" if isinstance(message, str) and message else ""


def _requires_reasoning_none(error: object) -> bool:
    """Recognize a provider's explicit remedy for tools with default reasoning enabled."""
    message = error.get("message") if isinstance(error, dict) else error
    if not isinstance(message, str):
        return False
    return bool(re.search(
        r"function\s+tools\b.*?\breasoning_effort\b.*?\bnot\s+supported\b"
        r".*?\bset\s+reasoning_effort\s+to\s+['\"]?none\b['\"]?",
        message, re.IGNORECASE | re.DOTALL,
    ))


def _rejects_image_input(error: object) -> bool:
    message = error.get("message") if isinstance(error, dict) else error
    if not isinstance(message, str):
        return False
    image = (r"(?:images?(?!(?:\s+inputs?)?\s+(?:format|size|resolution|type|url)s?\b)(?:\s+inputs?)?"
             r"|image_url|vision|visual\s+inputs?|multi[- ]?modal(?:\s+inputs?)?)")
    return any(re.search(pattern, message, re.IGNORECASE) for pattern in (
        r"\bnot\s+an?\s+multi[- ]?modal\s+model\b",
        r"\btext[- ]only\s+model\b",
        r"\bmodel\b.{0,80}\b(?:only\s+supports?|supports?\s+only)\s+text(?:ual)?(?:\s+inputs?)?\b",
        r"\bonly\s+text(?:ual)?(?:\s+inputs?)?\s+(?:is|are)\s+supported\b",
        r"\b(?:does\s+not|doesn't|cannot|can't|not)\s+support\s+" + image
        + r"\b(?!\s+(?:format|size|resolution|type|url)s?\b)",
        r"\b" + image + r"\s+(?:is|are)\s+not\s+supported\b",
        r"(?:不支持|无法处理|不能处理)\s*(?:图片|图像|视觉|多模态)"
        r"(?!(?:输入|内容)?(?:格式|大小|尺寸|分辨率|类型))(?:输入|内容)?",
    ))


def _exceeds_context(error: object) -> bool:
    """Recognize a provider's explicit report that the prompt exceeds the context window."""
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, str) and re.search(
            r"(?:context[_ ]?(?:length|window)|input[_ ]length)[_ ]?exceeded", code, re.IGNORECASE):
        return True
    message = error.get("message") if isinstance(error, dict) else error
    if not isinstance(message, str):
        return False
    return any(re.search(pattern, message, re.IGNORECASE) for pattern in (
        r"\bmaximum context length\b",
        r"\bcontext[_ ](?:length|window|size)\b.{0,60}\b(?:exceed\w*|too\s+(?:long|large|big)|limit)\b",
        r"\b(?:exceed\w*|surpass\w*)\b.{0,60}\bcontext\s+(?:length|window|size)\b",
        r"\bprompt is too long\b",
        r"\b(?:input|prompt|request|messages?)\b.{0,80}\btoo\s+(?:long|large)\b",
        r"\breduce the length of the (?:input|prompt|messages?)\b",
        r"\b(?:input|prompt)\b.{0,40}\btokens?\b.{0,60}\bexceed\w*\b",
        r"(?:超出|超过).{0,16}(?:上下文|最大长度|token\s*(?:上限|限制))",
        r"上下文(?:长度|窗口).{0,16}(?:超出|超过|限制|上限)",
    ))


def _contains_image_input(messages: list[dict]) -> bool:
    return any(isinstance(content := message.get("content"), list) and any(
        isinstance(block, dict) and block.get("type") == "image_url" for block in content
    ) for message in messages)


def _check_finish(reason: object) -> None:
    if reason is None or isinstance(reason, str) and reason in _SUCCESSFUL_FINISH:
        return
    if reason == "length":
        raise ModelError("Model reached its output limit before completing the response.")
    if reason == "content_filter":
        raise ModelError("Model service filtered the response.")
    if isinstance(reason, str) and reason.lower().replace(" ", "_") == "malformed_tool_call":
        raise TransientModelError("Model service reported a malformed tool call.")
    raise ModelError("Model service did not finish the response successfully.")


def _primary_choice(choices: object) -> dict | None:
    if not isinstance(choices, list) or any(not isinstance(choice, dict) for choice in choices):
        raise TypeError("Invalid model choices")
    return next((choice for choice in choices if choice.get("index", 0) == 0), None)


@dataclass
class _ToolCall:
    identifier: str = ""
    name: str = ""
    arguments: StringIO = field(default_factory=StringIO)

    def append(self, chunk: dict) -> None:
        kind = chunk.get("type")
        function = chunk.get("function")
        if kind not in (None, "function"):
            raise TransientModelError("Model stream contained a malformed tool call. Unexpected tool type.")
        if function is not None and not isinstance(function, dict):
            raise TransientModelError("Model stream contained a malformed tool call. Expected a function object.")
        function = function or {}
        identifier, name, arguments = chunk.get("id"), function.get("name"), function.get("arguments")
        for field_name, value in (("id", identifier), ("name", name), ("arguments", arguments)):
            if value is not None and not isinstance(value, str):
                raise TransientModelError(f"Model stream contained a malformed tool call. Expected {field_name} to be text.")
        if identifier and identifier != self.identifier:
            self.identifier += identifier
        if name and name != self.name:
            self.name += name
        if arguments:
            self.arguments.write(arguments)
        if len(self.identifier) > 512 or len(self.name) > 512 or self.arguments.tell() > 65_536:
            raise ModelError("Model streamed an oversized tool call.")

    def result(self) -> dict:
        arguments = self.arguments.getvalue()
        if not self.identifier or not self.name:
            raise TransientModelError("Model stream contained an incomplete tool call.")
        try:
            parsed = json.loads(arguments)
        except ValueError as error:
            raise TransientModelError("Model stream contained incomplete or invalid tool arguments.") from error
        if not isinstance(parsed, dict):
            raise TransientModelError("Model tool arguments must be a JSON object.")
        return {"id": self.identifier, "type": "function", "function": {"name": self.name, "arguments": arguments}}


class _StreamedReply:
    def __init__(self, on_delta: DeltaHandler | None):
        self.on_delta = on_delta
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.calls: dict[int, _ToolCall] = {}
        self.finish: str | None = None
        self.usage = None
        self.saw_choice = False

    def add(self, body: dict) -> None:
        if body.get("usage") is not None:
            self.usage = body["usage"]
        choice = _primary_choice(body.get("choices", []))
        if choice is None:
            return
        self.saw_choice = True
        delta = choice.get("delta")
        if delta is None:
            delta = {}
        if not isinstance(delta, dict) or self.finish is not None and any(value for value in delta.values()):
            raise ModelError("Model stream contained an invalid assistant delta.")
        content = delta.get("content")
        if content is not None and not isinstance(content, str):
            raise ModelError("Model stream contained invalid assistant content.")
        reasoning = _reasoning(delta)
        updates = {}
        if reasoning:
            self.reasoning.append(reasoning)
            updates["reasoning_content"] = reasoning
        if content:
            self.content.append(content)
            updates["content"] = content
        calls = delta.get("tool_calls")
        if calls is not None:
            if not isinstance(calls, list) or len(calls) > 8:
                raise ModelError("Model streamed an invalid number of tool calls.")
            for call in calls:
                index = call.get("index") if isinstance(call, dict) else None
                if type(index) is not int or not 0 <= index < 8:
                    raise TransientModelError("Model stream contained an invalid tool-call index.")
                if index not in self.calls:
                    self.calls[index] = _ToolCall()
                self.calls[index].append(call)
        if self.on_delta is not None and updates:
            self.on_delta(updates)
        finish = choice.get("finish_reason")
        _check_finish(finish)
        if finish is not None:
            if self.finish is not None and self.finish != finish:
                raise ModelError("Model stream contained conflicting finish reasons.")
            self.finish = finish

    def result(self, done: bool) -> dict:
        if not self.saw_choice or not done and self.finish is None:
            raise TransientModelError("Model stream ended before the response completed.")
        if self.calls and self.finish is None or self.finish in _TOOL_FINISH and not self.calls:
            raise TransientModelError("Model stream ended before the tool calls completed.")
        message = {"role": "assistant", "content": "".join(self.content) or None, "_usage": self.usage}
        if self.reasoning:
            message["reasoning_content"] = "".join(self.reasoning)
        if self.calls:
            if set(self.calls) != set(range(len(self.calls))):
                raise TransientModelError("Model stream omitted part of the tool-call list.")
            calls = [self.calls[index].result() for index in range(len(self.calls))]
            if len({call["id"] for call in calls}) != len(calls):
                raise TransientModelError("Model stream repeated a tool-call ID.")
            message["tool_calls"] = calls
        return message


async def _sse_events(response: httpx.Response) -> AsyncIterator[tuple[str, str]]:
    response.encoding = "utf-8"
    first = True
    event = ""
    data: list[str] = []
    async for line in response.aiter_lines():
        if first:
            line = line.removeprefix("\ufeff")
            first = False
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "", []
            continue
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "data":
            data.append(value)
        elif name == "event":
            event = value
    if data:
        raise TransientModelError("Model stream ended inside an event.")


def _provider_failure(prefix: str, error: object) -> ModelError:
    detail = _error_detail(error)
    code = error.get("code") if isinstance(error, dict) else None
    if _exceeds_context(error):
        return ContextOverflowError(prefix + detail)
    if any(re.search(r"malformed[ _-]+tool[ _-]+call", value, re.I)
           for value in (detail, str(code))):
        return TransientModelError(prefix + detail)
    return ModelError(prefix + detail)


async def _sse_reply(response: httpx.Response, on_delta: DeltaHandler | None) -> dict:
    streamed = _StreamedReply(on_delta)
    async for event, data in _sse_events(response):
        if event == "error":
            try:
                body = json.loads(data)
            except ValueError:
                body = None
            raise _provider_failure("Model service reported a stream error.",
                                    body.get("error", body) if isinstance(body, dict) else data)
        if data.strip() == "[DONE]":
            return streamed.result(done=True)
        if not data.strip():
            continue
        body = json.loads(data)
        if not isinstance(body, dict):
            raise TypeError("Invalid model stream chunk")
        if body.get("error") is not None:
            raise _provider_failure("Model service reported a stream error.", body["error"])
        streamed.add(body)
    return streamed.result(done=False)


async def _json_reply(response: httpx.Response, on_delta: DeltaHandler | None) -> dict:
    await response.aread()
    body = response.json()
    if not isinstance(body, dict):
        raise TypeError("Invalid model response")
    if body.get("error") is not None:
        raise _provider_failure("Model service returned an error.", body["error"])
    choice = _primary_choice(body.get("choices"))
    if choice is None or not isinstance(message := choice.get("message"), dict):
        raise TypeError("Invalid assistant message")
    result = {**message, "_usage": body.get("usage")}
    progress = {}
    if reasoning := _reasoning(message):
        result["reasoning_content"] = reasoning
        progress["reasoning_content"] = reasoning
    content = message.get("content")
    if isinstance(content, str) and content:
        progress["content"] = content
    if on_delta is not None and progress:
        on_delta(progress)
    _check_finish(choice.get("finish_reason"))
    return result


class OpenAICompatible:
    def __init__(self, config: ModelConfig, *, provider_id: str | None = None, session_id: str | None = None, model_id: str | None = None):
        self.config = config
        self.provider_id = provider_id
        self.session_id = session_id
        self.model_id = model_id

    async def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        retries = ModelRetries()
        while True:
            try:
                return await self.stream_complete(messages, tools, retries=retries)
            except TransientModelError:
                if not retries.take():
                    raise
            await retries.backoff()

    async def stream_complete(self, messages: list[dict], tools: list[dict], *,
                              on_delta: DeltaHandler | None = None, retries: ModelRetries | None = None,
                              include_model_info: bool = False) -> dict:
        pinned = self.config.provider(self.provider_id) if self.provider_id is not None else None
        config = pinned if pinned is not None else self.config.values
        if not config["model"]:
            raise ModelError("Set HARNESS_MODEL to configure the model.")
        model = self.model_id if pinned is not None and self.model_id in pinned.get("models", []) else config["model"]
        if include_model_info and messages and messages[0].get("role") == "system":
            identity = json.dumps({"provider": config.get("name") or "Unknown", "model": model}, ensure_ascii=False)
            messages = [{**messages[0], "content": "Current configured model: " + identity + "\n\n" + messages[0]["content"]},
                        *messages[1:]]
        payload = {"model": model, "messages": messages, "stream": True,
                   "stream_options": {"include_usage": True}}
        retries = ModelRetries() if retries is None else retries
        if tools:
            payload["tools"] = tools
            if retries.reasoning_none:
                payload["reasoning_effort"] = "none"
        headers = {"Accept": "text/event-stream, application/json"}
        if self.session_id:
            headers["x-harness-session-id"] = self.session_id
        if config["api_key"]:
            headers["Authorization"] = "Bearer " + config["api_key"]
        url = config["base_url"].rstrip("/") + "/chat/completions"
        try:
            timeout = httpx.Timeout(90, read=15 * 60)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                while True:
                    async with client.stream("POST", url, headers=headers, json=payload) as response:
                        if not response.is_success:
                            detail = ""
                            provider_error = None
                            try:
                                error_payload = bytearray()
                                async for chunk in response.aiter_bytes():
                                    if len(error_payload) + len(chunk) > 64 * 1024:
                                        break
                                    error_payload.extend(chunk)
                                body = json.loads(error_payload)
                                if isinstance(body, dict):
                                    provider_error = body.get("error")
                                    if provider_error is None:
                                        provider_error = body if "message" in body else body.get("detail")
                                    detail = _error_detail(provider_error)
                            except (ValueError, httpx.RequestError):
                                pass
                            status = response.status_code
                            if (tools and status == 400 and not retries.reasoning_none
                                    and _requires_reasoning_none(provider_error) and retries.take()):
                                retries.reasoning_none = True
                                payload["reasoning_effort"] = "none"
                                continue
                            if (status in {400, 422} and _contains_image_input(messages)
                                    and _rejects_image_input(provider_error)):
                                raise UnsupportedImageInput(f"Model service returned HTTP {status}.{detail}")
                            if status in {400, 413} and _exceeds_context(provider_error):
                                raise ContextOverflowError(f"Model service returned HTTP {status}.{detail}")
                            if status in {408, 429} or 500 <= status < 600:
                                raise TransientModelError(f"Model service returned HTTP {status}.{detail}")
                            raise ModelError(f"Model service returned HTTP {status}.{detail}")
                        content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                        try:
                            if content_type == "text/event-stream":
                                result = await _sse_reply(response, on_delta)
                            else:
                                result = await _json_reply(response, on_delta)
                        except ModelError as error:
                            if (type(error) is ModelError and _contains_image_input(messages)
                                    and _rejects_image_input(str(error))):
                                raise UnsupportedImageInput(str(error)) from error
                            raise
                        if retries.reasoning_none:
                            result["_compatibility"] = {"reasoning_effort": "none"}
                        return result
        except httpx.RequestError as error:
            raise TransientModelError(f"Model request failed ({type(error).__name__}).") from error
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise TransientModelError("Model response did not contain a valid assistant message.") from error


def llm_for_provider(llm: LLM, provider_id: str | None, *, session_id: str | None = None, model_id: str | None = None) -> LLM:
    if (provider_id or "").startswith("siwc-"):
        raise ModelError("ChatGPT 套餐不可用于后台模型请求。")
    if isinstance(llm, OpenAICompatible) and (provider_id or session_id):
        return OpenAICompatible(llm.config, provider_id=provider_id or llm.provider_id,
                                session_id=session_id or llm.session_id, model_id=model_id or llm.model_id)
    return llm
