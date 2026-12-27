"""Local-only editor for the installation's shared and Web memory files."""

from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from harness.memory.owners import WEB_OWNER
from harness.storage.sqlite import Conflict, NotFound


class DocumentChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    content: str | None = Field(default=None, max_length=65536)
    reset: bool = False
    restore_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def one_action(self):
        if sum((self.content is not None, self.reset, self.restore_version is not None)) != 1:
            raise ValueError("Choose one document action.")
        return self


@contextmanager
def document_errors():
    try:
        yield
    except (Conflict, NotFound):
        raise
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except OSError as error:
        raise HTTPException(503, "无法访问记忆文件，请检查目录及文件权限。") from error


def document_router(documents, require_local_access):
    router = APIRouter(prefix="/ui/memory/documents", include_in_schema=False,
                       dependencies=[Depends(require_local_access)])

    def detail(item):
        return {key: item[key] for key in ("name", "version", "content", "source", "updated_at")} | {
            "versions": documents.versions(WEB_OWNER, item["name"])
        }

    @router.get("")
    def names(response: Response):
        response.headers["Cache-Control"] = "no-store"
        with document_errors():
            return documents.list(WEB_OWNER)

    @router.get("/{name:path}")
    def read(name: str, response: Response, version: int | None = Query(default=None, ge=1)):
        response.headers["Cache-Control"] = "no-store"
        with document_errors():
            return detail(documents.read(WEB_OWNER, name, version=version))

    @router.put("/{name:path}")
    def update(name: str, body: DocumentChange, response: Response):
        response.headers["Cache-Control"] = "no-store"
        with document_errors():
            if body.reset:
                item = documents.reset(WEB_OWNER, name, body.expected_version)
            elif body.restore_version is not None:
                item = documents.restore(WEB_OWNER, name, body.restore_version, body.expected_version)
            else:
                item = documents.save(WEB_OWNER, name, body.content, body.expected_version)
            return detail(item)

    return router
