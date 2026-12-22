"""Task routes — /api/tasks/* (§5.2)."""

from __future__ import annotations

from wirehawk import web

from .. import app_keys as K
from ..app_keys import media_signer_key, task_service_key
from ..domain.task import UNSET
from ..media_signer import sign_media_urls_in, strip_signature_query
from ..security import error_response
from .base import BaseView


def _task_dict(task) -> dict:
    return {
        "id": task.id,
        "list_id": task.list_id,
        "title": task.title,
        "status": task.status.value,
        "position": task.position,
        "created_by": task.created_by,
        "description": task.description,
        "due_date": task.due_date.isoformat() if task.due_date else None,
        "assignees": list(task.assignees),
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        "archived_at": task.archived_at.isoformat() if task.archived_at else None,
        "priority": task.priority.value if task.priority is not None else None,
        "labels": list(task.labels),
    }


def _roster(lists, open_counts: dict[str, int]) -> list[dict]:
    """The list roster; ``open_count`` (not done, not archived) lets the
    Organize hub show its count without fetching every list's tasks."""
    return [
        {
            "id": lst.id,
            "name": lst.name,
            "created_by": lst.created_by,
            "open_count": open_counts.get(lst.id, 0),
        }
        for lst in lists
    ]


#: Fields a task ``PATCH`` may carry. An absent key is passed as
#: :data:`UNSET` ("leave alone") so an explicit ``null`` can clear
#: ``description`` / ``due_date`` / ``priority`` / ``labels``.
_PATCH_FIELDS = (
    "title",
    "description",
    "status",
    "due_date",
    "assignees",
    "position",
    "priority",
    "labels",
)


def _patch_kwargs(body: dict) -> dict:
    return {k: body.get(k, UNSET) for k in _PATCH_FIELDS}


def _create_kwargs(body: dict) -> dict:
    """Optional create fields — ``status`` lets a board column's quick-add
    file the task straight into that column."""
    return {
        "description": body.get("description"),
        "due_date": body.get("due_date"),
        "assignees": body.get("assignees"),
        "status": body.get("status"),
        "priority": body.get("priority"),
        "labels": body.get("labels"),
    }


class TaskListCollectionView(BaseView):
    """``GET /api/tasks/lists`` — list all task lists.

    ``POST /api/tasks/lists`` — create a new task list.
    """

    async def get(self) -> web.Response:
        self.require_user()
        svc = self.svc(task_service_key)
        lists = await svc.list_lists()
        return web.json_response(_roster(lists, await svc.open_counts()))

    async def post(self) -> web.Response:
        ctx = self.user
        body = await self.body()
        svc = self.svc(task_service_key)
        task_list = await svc.create_list(
            name=body.get("name", ""),
            created_by=ctx.user_id,
        )
        return web.json_response(
            {
                "id": task_list.id,
                "name": task_list.name,
                "created_by": task_list.created_by,
            },
            status=201,
        )


class TaskListDetailView(BaseView):
    """``GET`` / ``PATCH`` / ``DELETE /api/tasks/lists/{id}``."""

    async def get(self) -> web.Response:
        self.require_user()
        list_id = self.match("id")
        svc = self.svc(task_service_key)
        task_list = await svc.get_list(list_id)
        return web.json_response(
            {
                "id": task_list.id,
                "name": task_list.name,
                "created_by": task_list.created_by,
            },
        )

    async def patch(self) -> web.Response:
        self.require_user()
        list_id = self.match("id")
        body = await self.body()
        svc = self.svc(task_service_key)
        name = str(body.get("name") or "")
        task_list = await svc.rename_list(list_id, name=name)
        return web.json_response(
            {
                "id": task_list.id,
                "name": task_list.name,
                "created_by": task_list.created_by,
            },
        )

    async def delete(self) -> web.Response:
        self.require_user()
        list_id = self.match("id")
        svc = self.svc(task_service_key)
        await svc.delete_list(list_id)
        return web.json_response({"ok": True})


class TaskListTasksView(BaseView):
    """``GET /api/tasks/lists/{id}/tasks`` — list tasks in a list.

    ``POST /api/tasks/lists/{id}/tasks`` — create a task in a list.
    """

    async def get(self) -> web.Response:
        self.require_user()
        list_id = self.match("id")
        q = self.request.query
        include_done = q.get("include_done", "true").lower() != "false"
        try:
            limit = int(q["limit"]) if "limit" in q else None
            offset = int(q.get("offset", "0"))
        except ValueError:
            return error_response(
                422,
                "UNPROCESSABLE",
                "limit/offset must be integers.",
            )
        svc = self.svc(task_service_key)
        tasks = await svc.list_tasks(
            list_id,
            include_done=include_done,
            status=q.get("status"),
            assignee=q.get("assignee"),
            due_from=q.get("due_from"),
            due_to=q.get("due_to"),
            limit=limit,
            offset=offset,
        )
        return web.json_response([_task_dict(t) for t in tasks])

    async def post(self) -> web.Response:
        ctx = self.user
        list_id = self.match("id")
        body = await self.body()
        svc = self.svc(task_service_key)
        task = await svc.create_task(
            list_id=list_id,
            title=str(body.get("title") or ""),
            created_by=ctx.user_id,
            **_create_kwargs(body),
        )
        return web.json_response(_task_dict(task), status=201)


class TaskListReorderView(BaseView):
    """``POST /api/tasks/lists/{id}/reorder`` — bulk position update.

    Body ``{"order": [ids], "moved_id": id}``: ``moved_id`` is the task the
    user dragged and must be editable by the caller (creator, assignee or
    admin) — otherwise 403 and nothing moves. Neighbours whose positions
    shift as a side effect need no rights.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        list_id = self.match("id")
        body = await self.body()
        ordered = body.get("order") or body.get("ordered_ids") or []
        if not isinstance(ordered, list):
            return error_response(
                422,
                "UNPROCESSABLE",
                "'order' must be an array of task ids.",
            )
        svc = self.svc(task_service_key)
        try:
            updated = await svc.reorder_tasks(
                list_id,
                ordered_ids=[str(x) for x in ordered],
                moved_id=str(body.get("moved_id") or ""),
                actor_user_id=ctx.user_id,
            )
        except KeyError:
            return error_response(404, "NOT_FOUND", "Task list not found.")
        return web.json_response(
            {
                "ok": True,
                "count": len(updated),
            }
        )


class TaskDetailView(BaseView):
    """``PATCH /api/tasks/{id}`` — update a task.

    ``DELETE /api/tasks/{id}`` — delete a task.
    """

    async def patch(self) -> web.Response:
        ctx = self.user
        task_id = self.match("id")
        body = await self.body()
        svc = self.svc(task_service_key)
        task = await svc.update_task(
            task_id,
            actor_user_id=ctx.user_id,
            **_patch_kwargs(body),
        )
        return web.json_response(_task_dict(task))

    async def delete(self) -> web.Response:
        ctx = self.user
        task_id = self.match("id")
        svc = self.svc(task_service_key)
        await svc.delete_task(task_id, actor_user_id=ctx.user_id)
        return web.json_response({"ok": True})


class TaskArchiveView(BaseView):
    """``POST /api/tasks/{id}/archive`` — archive (soft-hide) a task.

    ``DELETE /api/tasks/{id}/archive`` — unarchive.
    """

    async def post(self) -> web.Response:
        ctx = self.user
        task_id = self.match("id")
        svc = self.svc(task_service_key)
        task = await svc.archive_task(task_id, actor_user_id=ctx.user_id)
        return web.json_response(_task_dict(task))

    async def delete(self) -> web.Response:
        ctx = self.user
        task_id = self.match("id")
        svc = self.svc(task_service_key)
        task = await svc.unarchive_task(task_id, actor_user_id=ctx.user_id)
        return web.json_response(_task_dict(task))


class TaskCommentCollectionView(BaseView):
    """``GET /api/tasks/{id}/comments`` + ``POST /api/tasks/{id}/comments`` (§23.68)."""

    async def get(self) -> web.Response:
        self.require_user()
        svc = self.svc(task_service_key)
        comments = await svc.list_comments(self.match("id"))
        return web.json_response(
            [
                {
                    "id": c.id,
                    "task_id": c.task_id,
                    "author": c.author,
                    "content": c.content,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                }
                for c in comments
            ]
        )

    async def post(self) -> web.Response:
        ctx = self.user
        body = await self.body()
        svc = self.svc(task_service_key)
        comment = await svc.add_comment(
            self.match("id"),
            author_user_id=ctx.user_id,
            content=str(body.get("content") or ""),
        )
        return web.json_response(
            {
                "id": comment.id,
                "task_id": comment.task_id,
                "author": comment.author,
                "content": comment.content,
                "created_at": comment.created_at.isoformat(),
            },
            status=201,
        )


class TaskCommentDetailView(BaseView):
    """``DELETE /api/tasks/{id}/comments/{comment_id}`` — author/admin only."""

    async def delete(self) -> web.Response:
        ctx = self.user
        svc = self.svc(task_service_key)
        await svc.delete_comment(
            self.match("comment_id"),
            actor_user_id=ctx.user_id,
        )
        return web.json_response({"ok": True})


class TaskAttachmentCollectionView(BaseView):
    """``GET /api/tasks/{id}/attachments`` + ``POST /api/tasks/{id}/attachments``.

    Uploads are already handled by ``POST /api/media/upload``; this route
    just records the resulting ``url`` + metadata on the task row.
    """

    async def get(self) -> web.Response:
        self.require_user()
        svc = self.svc(task_service_key)
        atts = await svc.list_attachments(self.match("id"))
        signer = self.request.app.state.get(media_signer_key)
        payload = [
            {
                "id": a.id,
                "task_id": a.task_id,
                "uploaded_by": a.uploaded_by,
                "url": a.url,
                "filename": a.filename,
                "mime": a.mime,
                "size_bytes": a.size_bytes,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in atts
        ]
        if signer is not None:
            sign_media_urls_in(payload, signer, extra_fields=("url",))
        return web.json_response(payload)

    async def post(self) -> web.Response:
        ctx = self.user
        body = await self.body()
        svc = self.svc(task_service_key)
        attachment = await svc.add_attachment(
            self.match("id"),
            uploaded_by=ctx.user_id,
            url=strip_signature_query(str(body.get("url") or "")),
            filename=str(body.get("filename") or ""),
            mime=str(body.get("mime") or "application/octet-stream"),
            size_bytes=int(body.get("size_bytes") or 0),
        )
        payload = {
            "id": attachment.id,
            "task_id": attachment.task_id,
            "uploaded_by": attachment.uploaded_by,
            "url": attachment.url,
            "filename": attachment.filename,
            "mime": attachment.mime,
            "size_bytes": attachment.size_bytes,
            "created_at": attachment.created_at.isoformat(),
        }
        signer = self.request.app.state.get(media_signer_key)
        if signer is not None:
            sign_media_urls_in(payload, signer, extra_fields=("url",))
        return web.json_response(payload, status=201)


class TaskAttachmentDetailView(BaseView):
    """``DELETE /api/tasks/{id}/attachments/{attachment_id}``."""

    async def delete(self) -> web.Response:
        self.require_user()
        svc = self.svc(task_service_key)
        await svc.delete_attachment(self.match("attachment_id"))
        return web.json_response({"ok": True})


# ─── Space-scoped task routes (§15) ──────────────────────────────────────
#
# Every handler passes the PATH ``space_id`` into the service, which
# refuses (KeyError → 404) a list/task id that lives in another space —
# membership of space A must never reach space B's rows by id. Write
# handlers additionally reject read-only subscribers and archived
# spaces (403).


class _SpaceTasksBase(BaseView):
    """Shared membership-check helper for every space-task view."""

    async def _require_member(
        self, space_id: str, user_id: str, *, write: bool = False
    ) -> bool:
        space_repo = self.svc(K.space_repo_key)
        member = await space_repo.get_member(space_id, user_id)
        if member is None:
            return False
        # The admin's per-space ``todo`` toggle drives the tasks tab in
        # the SPA; mirror that here so a direct API call returns 403
        # FEATURE_DISABLED when the feature is off.
        await self.require_space_feature(space_id, "todo")
        if write:
            # Subscribers read space tasks and an archived space is
            # read-only — the service owns that rule (→ 403).
            await self.svc(K.space_task_service_key).require_writer(space_id, user_id)
        return True


class SpaceTaskListCollectionView(_SpaceTasksBase):
    """``GET`` / ``POST /api/spaces/{id}/tasks/lists``."""

    async def get(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        svc = self.svc(K.space_task_service_key)
        lists = await svc.list_lists(space_id)
        return web.json_response(_roster(lists, await svc.open_counts(space_id)))

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        body = await self.body()
        svc = self.svc(K.space_task_service_key)
        lst = await svc.create_list(
            space_id=space_id,
            name=str(body.get("name") or ""),
            created_by=ctx.user_id,
        )
        return web.json_response(
            {"id": lst.id, "name": lst.name, "created_by": lst.created_by},
            status=201,
        )


class SpaceTaskListDetailView(_SpaceTasksBase):
    """``PATCH`` / ``DELETE /api/spaces/{id}/tasks/lists/{lid}``."""

    async def patch(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        body = await self.body()
        svc = self.svc(K.space_task_service_key)
        lst = await svc.rename_list(
            self.match("lid"),
            space_id=space_id,
            name=str(body.get("name") or ""),
            actor_user_id=ctx.user_id,
        )
        return web.json_response(
            {"id": lst.id, "name": lst.name, "created_by": lst.created_by},
        )

    async def delete(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        svc = self.svc(K.space_task_service_key)
        await svc.delete_list(
            self.match("lid"), space_id=space_id, actor_user_id=ctx.user_id
        )
        return web.json_response({"ok": True})


class SpaceTaskListTasksView(_SpaceTasksBase):
    """``GET`` / ``POST /api/spaces/{id}/tasks/lists/{lid}/tasks``."""

    async def get(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        svc = self.svc(K.space_task_service_key)
        rows = await svc.list_tasks_by_list(self.match("lid"), space_id=space_id)
        return web.json_response([_task_dict(t) for t in rows])

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        body = await self.body()
        svc = self.svc(K.space_task_service_key)
        # The repo only inserts when ``lid`` belongs to ``space_id``;
        # otherwise the service raises KeyError (→ 404).
        task = await svc.create_task(
            space_id=space_id,
            list_id=self.match("lid"),
            title=str(body.get("title") or ""),
            created_by=ctx.user_id,
            **_create_kwargs(body),
        )
        return web.json_response(_task_dict(task), status=201)


class SpaceTaskListReorderView(_SpaceTasksBase):
    """``POST /api/spaces/{id}/tasks/lists/{lid}/reorder`` — bulk position
    update for one space list (writable members; ``lid`` must belong to
    the path space → 404 otherwise)."""

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        body = await self.body()
        ordered = body.get("order") or body.get("ordered_ids") or []
        if not isinstance(ordered, list):
            return error_response(
                422,
                "UNPROCESSABLE",
                "'order' must be an array of task ids.",
            )
        svc = self.svc(K.space_task_service_key)
        updated = await svc.reorder_tasks(
            space_id,
            self.match("lid"),
            ordered_ids=[str(x) for x in ordered],
            moved_id=str(body.get("moved_id") or ""),
            actor_user_id=ctx.user_id,
        )
        return web.json_response({"ok": True, "count": len(updated)})


class SpaceTaskDetailView(_SpaceTasksBase):
    """``PATCH`` / ``DELETE /api/spaces/{id}/tasks/{tid}``."""

    async def patch(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        body = await self.body()
        svc = self.svc(K.space_task_service_key)
        task = await svc.update_task(
            self.match("tid"),
            space_id=space_id,
            actor_user_id=ctx.user_id,
            **_patch_kwargs(body),
        )
        return web.json_response(_task_dict(task))

    async def delete(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        svc = self.svc(K.space_task_service_key)
        await svc.delete_task(
            self.match("tid"), space_id=space_id, actor_user_id=ctx.user_id
        )
        return web.json_response({"ok": True})


class SpaceTaskArchiveView(_SpaceTasksBase):
    """``POST`` / ``DELETE /api/spaces/{id}/tasks/{tid}/archive``."""

    async def post(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        svc = self.svc(K.space_task_service_key)
        task = await svc.archive_task(
            self.match("tid"), space_id=space_id, actor_user_id=ctx.user_id
        )
        return web.json_response(_task_dict(task))

    async def delete(self) -> web.Response:
        ctx = self.user
        space_id = self.match("id")
        if not await self._require_member(space_id, ctx.user_id, write=True):
            return error_response(403, "FORBIDDEN", "Not a space member.")
        svc = self.svc(K.space_task_service_key)
        task = await svc.unarchive_task(
            self.match("tid"), space_id=space_id, actor_user_id=ctx.user_id
        )
        return web.json_response(_task_dict(task))
