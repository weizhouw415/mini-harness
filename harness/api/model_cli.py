"""Global model selection for the authenticated, loopback-only Mini Harness CLI."""
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from harness.config import ModelConfig
from harness.model_selection import ModelOption, api_options, plan_options, resolve_model
from harness.siwc import Accounts


class SwitchModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selector: str = Field(min_length=1, max_length=600)


def catalog(config: ModelConfig, accounts: Accounts):
    choices = api_options(config)
    status = accounts.status()
    selected = status["selected"]
    profiles = [p for p in status["profiles"] if p["granted"] and p["models"]]
    for profile in profiles:
        preferred = selected["model"] if selected and selected["id"] == profile["id"] else None
        suffix = " · " + profile["id"][-6:] if len(profiles) > 1 else ""
        choices.extend(plan_options(profile, preferred, suffix=suffix))
    return choices, selected


def model_state(config: ModelConfig, accounts: Accounts) -> dict:
    choices, selected = catalog(config, accounts)
    api = config.values
    api_default = ModelOption(config.active_provider_id or "", api.get("name", ""), api["model"])
    current = (selected or {"id": api_default.provider_id, "model": api_default.model})
    rows = []
    for number, option in enumerate(choices, 1):
        # Do not expose API keys, base URLs, email, tokens or registration identifiers.
        rows.append({"number": number, "label": option.label, "model": option.model,
                     "source": "chatgpt" if option.plan else "api", "limited": option.limited,
                     "active": option.provider_id == current["id"] and option.model == current["model"]})
    active = next((row for row in rows if row["active"]), None)
    default = active["label"] if active else ("ChatGPT 套餐不可用，请在本机重新授权或手动切回 API。"
                                              if selected else api_default.label)
    return {"current": default, "source": "chatgpt" if selected else "api",
            "api_default": api_default.label, "models": rows}


def cli_model_router(config: ModelConfig, accounts: Accounts, dependencies) -> APIRouter:
    router = APIRouter(prefix="/cli", dependencies=dependencies, include_in_schema=False)

    @router.get("/model")
    async def current(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return model_state(config, accounts)

    @router.put("/model")
    async def switch(body: SwitchModel, response: Response):
        response.headers["Cache-Control"] = "no-store"
        selector = body.selector.strip()
        if selector.casefold() == "default":
            if not config.values["model"]:
                raise HTTPException(409, "尚未配置 API 默认模型。")
            accounts.use_api()
        else:
            choices, _ = catalog(config, accounts)
            try:
                option = resolve_model(choices, selector)
            except ValueError as error:
                if selector.casefold() == "chatgpt" and not any(c.plan for c in choices):
                    raise HTTPException(409, "请先在本机模型设置中登录 ChatGPT 并获取可用模型。") from None
                raise HTTPException(422, f"{error}运行 mini-harness model list 查看可选模型。") from None
            if option.plan:
                accounts.select(option.provider_id, option.model)
            else:
                config.activate(option.provider_id, model=option.model)
                accounts.use_api()
        return model_state(config, accounts)

    return router
