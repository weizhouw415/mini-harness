"""Local UI only. These routes never return bearer credentials to JavaScript."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from harness.channels.feishu import AppID, OpenID, FeishuService
from harness.core.responses import ChatGPTModel
from harness.siwc import Accounts

Profile = Annotated[str, Field(pattern=r"^siwc-[0-9a-f]{32}$")]


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: Profile | None = None


class ModelChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(min_length=1, max_length=256)


class Selection(ModelChoice):
    id: Profile


class FeishuBinding(ModelChoice):
    app_id: AppID
    open_id: OpenID


def chatgpt_router(accounts: Accounts, require_local_model_access, feishu: FeishuService) -> APIRouter:
    async def no_cache(response: Response):
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(prefix="/ui/chatgpt", include_in_schema=False,
                       dependencies=[Depends(require_local_model_access), Depends(no_cache)])

    @router.post("/login")
    async def login(config: LoginRequest):
        return await accounts.start(config.profile)

    def attempt(ticket: str):
        login = accounts.login
        if not login or ticket != login.id:
            raise HTTPException(404, "登录请求已失效。")
        return login

    @router.get("/login/{ticket}")
    async def progress(ticket: str):
        login = attempt(ticket)
        return {"status": login.status, "error": login.error, "profile": login.profile,
                "granted": login.granted, "welcome": login.welcome}

    @router.delete("/login/{ticket}")
    async def cancel(ticket: str):
        await attempt(ticket).stop()
        return {"ok": True}

    @router.post("/accounts/{profile}/retry")
    async def retry(profile: Profile):
        accounts.limited.discard(profile)
        return {"ok": True}

    @router.post("/accounts/{profile}/models")
    async def models(profile: Profile):
        return {"models": await accounts.catalog(profile)}

    @router.put("/accounts/{profile}/activate")
    async def activate(profile: Profile, config: ModelChoice):
        accounts.select(profile, config.model)
        return {"ok": True}

    @router.put("/accounts/{profile}/feishu")
    async def bind_feishu(profile: Profile, config: FeishuBinding):
        current = feishu.config
        if (not current.enabled or config.app_id != current.app_id
                or config.open_id not in current.allowed_open_ids):
            raise HTTPException(409, "请先启用飞书并确认本人的 Open ID 在允许名单中。")
        accounts.bind_feishu(config.app_id, config.open_id, profile, config.model)
        return {"ok": True}

    @router.delete("/accounts/{profile}/feishu")
    async def unbind_feishu(profile: Profile):
        accounts.unbind_feishu(profile)
        return {"ok": True}

    @router.post("/accounts/{profile}/test")
    async def test(profile: Profile, config: ModelChoice):
        accounts.check_model(profile, config.model)
        model = ChatGPTModel(accounts, profile, config.model)
        await model.complete([{"role": "user", "content": "Reply with OK."}], [])
        return {"ok": True}

    @router.delete("/accounts/{profile}")
    async def logout(profile: Profile):
        return {"revoked": await accounts.logout(profile)}

    return router
