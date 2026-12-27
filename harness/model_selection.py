"""Model selectors shared by the local CLI and Feishu. Never put credentials in this catalog."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelOption:
    provider_id: str
    name: str
    model: str
    preferred: bool = False
    limited: bool = False

    @property
    def plan(self) -> bool:
        return self.provider_id.startswith("siwc-")

    @property
    def label(self) -> str:
        name = " ".join(self.name.split())[:120]
        model = " ".join(self.model.split())[:256]
        if not model:
            return "尚未配置（请在网页设置模型）"
        label = f"{name} / {model}" if name and name != model else model
        return label + ("（已达限额）" if self.limited else "")


def api_options(config) -> list[ModelOption]:
    return [ModelOption(provider["id"], provider["name"], model)
            for provider in config.providers for model in provider.get("models", []) if model]


def plan_options(profile: dict, preferred: str | None = None, *, suffix: str = "") -> list[ModelOption]:
    if not profile["granted"] or not profile["models"]:
        return []
    models = [item["slug"] for item in profile["models"]]
    default = preferred if preferred in models else models[0]
    return [ModelOption(profile["id"], "ChatGPT 套餐" + suffix, model, model == default, profile["limited"])
            for model in models]


def resolve_model(choices: list[ModelOption], argument: str) -> ModelOption:
    selector = argument.strip().casefold()
    for number, choice in enumerate(choices, 1):
        if selector == str(number):
            return choice
    matches = []
    for choice in choices:
        model, name = choice.model.casefold(), choice.name.casefold()
        keys = {model, name + "/" + model}
        if choice.plan:
            keys.add("chatgpt/" + model)
            if choice.preferred:
                keys.update(("chatgpt", name))
        else:
            keys.update((choice.provider_id.casefold(), name))
        # Reserve the plan shortcut so signing out cannot redirect it to a similarly named paid API.
        if selector == "chatgpt" or selector.startswith("chatgpt/"):
            if not choice.plan:
                continue
        if selector in keys:
            matches.append(choice)
    if not matches:
        raise ValueError("找不到已配置的模型。")
    if len(matches) != 1:
        raise ValueError("有多个模型匹配，请按编号切换。")
    return matches[0]
