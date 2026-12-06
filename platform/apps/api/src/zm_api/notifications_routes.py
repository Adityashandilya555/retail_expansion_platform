"""`/app/notifications` (#231): the bell. The HTTP side of `zm_api.notifications`."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from zm_api import notifications
from zm_api.context import ClientCtx, UserId, client_router

routes = client_router()


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True, populate_by_name=True)


class NotificationOut(_Model):
    id: int
    title: str
    link: str
    """Where it leads in the app: the case (`/cases/<code>`), or the task."""
    case_code: str
    at: datetime
    read: bool


class UnreadOut(_Model):
    unread: int


class ReadIn(_Model):
    model_config = ConfigDict(extra="forbid")

    ids: list[int] | None = None
    """The notifications to mark read; null: every one of mine."""


@routes.get("/notifications")
async def list_notifications(
    ctx: ClientCtx, uid: UserId, unread: bool = False
) -> list[NotificationOut]:
    """My last 50 in-app notifications, newest first (`unread=true`: only the unread)."""
    return [NotificationOut(**i.__dict__) for i in await notifications.listed(ctx, uid, unread)]


@routes.get("/notifications/count")
async def unread_count(ctx: ClientCtx, uid: UserId) -> UnreadOut:
    return UnreadOut(unread=await notifications.unread_count(ctx, uid))


@routes.post("/notifications/read", status_code=204)
async def mark_read(body: ReadIn, ctx: ClientCtx, uid: UserId) -> None:
    """Mark some (or all) of my notifications read; someone else's id is ignored."""
    await notifications.mark_read(ctx, uid, body.ids)
