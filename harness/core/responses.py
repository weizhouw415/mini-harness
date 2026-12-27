"""Sign in with ChatGPT uses the public, stateless Responses streaming protocol."""
from __future__ import annotations

import json
from collections.abc import Callable

import httpx

from harness.core.llm import (
    ContextOverflowError, DeltaHandler, ModelError, TransientModelError, UnsupportedImageInput,
    _ToolCall, _exceeds_context, _rejects_image_input, _sse_events,
)
from harness.siwc import Accounts, RESOURCE, UNAVAILABLE, UsageLimitError, api_error

NAMESPACE = "mini_harness"


def _content(value):
    if isinstance(value, str):
        return value
    result = []
    for part in value:
        if part["type"] == "text":
            result.append({"type": "input_text", "text": part["text"]})
        elif part["type"] == "image_url":
            image = part["image_url"]
            result.append({"type": "input_image", "image_url": image["url"], "detail": image.get("detail", "auto")})
        else:
            raise ModelError("ChatGPT 不支持此输入格式。")
    return result


def _failure(status: int, body: dict, request_id: str | None) -> ModelError:
    error = body.get("error") or body
    if _exceeds_context(error):
        return ContextOverflowError("ChatGPT 上下文超出限制。")
    if _rejects_image_input(error):
        return UnsupportedImageInput("所选 ChatGPT 模型不支持图片。")
    return api_error(status, body, request_id)


def _usage(usage):
    if not isinstance(usage, dict):
        return None
    return {"prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens"),
            "total_tokens": usage.get("total_tokens"), "prompt_tokens_details": usage.get("input_tokens_details"),
            "completion_tokens_details": usage.get("output_tokens_details")}


class ChatGPTModel:
    def __init__(self, accounts: Accounts, profile: str, model: str, *, authorize: Callable[[], None] | None = None):
        self.authorize = authorize
        self.accounts, self.profile, self.model = accounts, profile, model
        # Only replay opaque reasoning for calls still present in this run's context.
        self.reasoning: dict[str, list[dict]] = {}

    def _payload(self, messages, tools) -> dict:
        items = []
        for message in messages:
            role, content = message["role"], message.get("content")
            if role == "tool":
                items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": content})
                continue
            if content:
                if role == "system" and tools:
                    identity = json.dumps({"provider": "ChatGPT", "model": self.model}, ensure_ascii=False)
                    content = "Current configured model: " + identity + "\n\n" + content
                items.append({"role": "developer" if role == "system" else role, "content": _content(content)})
            for call in message.get("tool_calls", []):
                items.extend(self.reasoning.get(call["id"], []))
                items.append({"type": "function_call", "call_id": call["id"], "namespace": NAMESPACE,
                              "name": call["function"]["name"], "arguments": call["function"]["arguments"]})
        payload = {"model": self.model, "store": False, "stream": True, "input": items}
        if tools:
            payload["tools"] = [{"type": "namespace", "name": NAMESPACE,
                                 "description": "Run commands through Mini Harness workers.",
                                 "tools": [{"type": "function", **t["function"], "strict": False} for t in tools]}]
            payload["include"] = ["reasoning.encrypted_content"]
        return payload

    def _result(self, items, usage, deltas):
        calls, text, reasoning = [], [], []
        for item in items:
            if item["type"] == "message":
                for part in item["content"]:
                    if part["type"] == "output_text":
                        text.append(part["text"])
                    elif part["type"] == "refusal":
                        text.append(part["refusal"])
            elif item["type"] == "reasoning" and item.get("encrypted_content"):
                reasoning.append(item)
            elif item["type"] == "function_call":
                if item.get("namespace") not in (None, NAMESPACE) or item.get("status", "completed") != "completed":
                    raise ModelError("ChatGPT 工具调用无效或未完成。")
                call = _ToolCall()
                call.append({"id": item["call_id"], "function": {"name": item["name"], "arguments": item["arguments"]}})
                calls.append(call.result())
                if reasoning:
                    self.reasoning[call.identifier] = reasoning
                    reasoning = []
        content = "".join(text or deltas)
        if not calls and not content:
            raise ModelError("ChatGPT 没有返回文本或工具调用。")
        return {"role": "assistant", "content": content or None, "tool_calls": calls, "_usage": _usage(usage)}

    async def _reply(self, response: httpx.Response, on_delta: DeltaHandler | None):
        request_id = response.headers.get("x-request-id")
        if not response.is_success:
            await response.aread()
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise _failure(response.status_code, body if isinstance(body, dict) else {}, request_id)
        deltas, items = [], []
        async for event, data in _sse_events(response):
            if data.strip() == "[DONE]":
                break
            body = json.loads(data)
            kind = body.get("type", event)
            if kind in ("response.output_text.delta", "response.refusal.delta"):
                delta = body["delta"]
                if not isinstance(delta, str):
                    raise ValueError
                deltas.append(delta)
                if on_delta:
                    on_delta({"content": delta})
            elif kind == "response.output_item.done":
                items.append(body["item"])
            elif kind in ("response.failed", "error"):
                raise _failure(response.status_code, body.get("response") or body, request_id)
            elif kind == "response.incomplete":
                raise ModelError("ChatGPT 回复未完成，请缩短输入后重试。")
            elif kind == "response.completed":
                result = body["response"]
                if result.get("status", "completed") != "completed" or result.get("error"):
                    raise _failure(response.status_code, result, request_id)
                return self._result(result.get("output") or items, result.get("usage"), deltas)
        raise TransientModelError("ChatGPT 流中断，未收到 response.completed。")

    async def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        return await self.stream_complete(messages, tools)

    async def stream_complete(self, messages: list[dict], tools: list[dict], *,
                              on_delta: DeltaHandler | None = None) -> dict:
        if self.authorize:
            self.authorize()
        token = await self.accounts.access(self.profile)
        if self.authorize:
            self.authorize()  # A refresh may have yielded while the owner removed the binding.
        headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
        payload = self._payload(messages, tools)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15), follow_redirects=False) as client:
                async with client.stream("POST", RESOURCE + "/responses", headers=headers, json=payload) as response:
                    return await self._reply(response, on_delta)
        except UsageLimitError:
            self.accounts.limited.add(self.profile)
            raise
        except httpx.HTTPError:
            raise TransientModelError(UNAVAILABLE) from None
        except (KeyError, TypeError, AttributeError, ValueError):
            raise TransientModelError("ChatGPT 返回的事件格式无效。") from None
