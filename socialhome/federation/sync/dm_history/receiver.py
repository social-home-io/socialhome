"""Requester side of the DM history sync."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ....domain.conversation import (
    MESSAGE_TYPES,
    ConversationMessage,
    ConversationType,
)
from ....domain.dm_location import normalise_location_content
from ....domain.events import DmHistorySyncComplete
from ....domain.federation import FederationEventType
from ....domain.media_constraints import local_media_ref
from ....services.protection_gate import ProtectionGateMixin
from ...dm_scope import DmScope, refuse

if TYPE_CHECKING:
    from ....domain.federation import FederationEvent
    from ....federation.federation_service import FederationService
    from ....infrastructure.event_bus import EventBus
    from ....repositories.conversation_repo import AbstractConversationRepo
    from ....repositories.user_repo import AbstractUserRepo


log = logging.getLogger(__name__)


class DmHistoryReceiver(ProtectionGateMixin):
    """Persists inbound DM history chunks and emits the sync-complete event.

    History only fills gaps: a chunk is taken from a household seated in
    the conversation, each message must be its own seated user's — or, for
    a group, any member's on another household when the chunk comes from
    the group's authority (a newly added household catches up from it) —
    and it is inserted when absent (:meth:`insert_message_if_absent`). A message
    already here is updated from the chunk (its sender's later edit or
    delete) only when the stored row has that same sender in that same
    conversation — never anyone else's message.

    Guardian blocks (§CP.F2) hold here as on a live ``DM_MESSAGE``: a
    blocked sender's message is not stored when a protected account that
    blocked them is its only local audience (a 1:1, or a group of only such
    accounts); in a group with others it is stored, and hidden from them.
    """

    __slots__ = (
        "_bus",
        "_child_protection",
        "_conversation_repo",
        "_counts",
        "_dm_scope",
        "_federation",
        "_user_repo",
    )

    def __init__(
        self,
        *,
        conversation_repo: AbstractConversationRepo,
        user_repo: AbstractUserRepo,
        bus: EventBus,
        federation_service: FederationService | None = None,
    ) -> None:
        self._conversation_repo = conversation_repo
        self._user_repo = user_repo
        self._child_protection = None
        self._bus = bus
        self._federation = federation_service
        self._dm_scope = DmScope(
            conversation_repo=conversation_repo,
            user_repo=user_repo,
        )
        # (from_instance, conversation_id) → chunks seen so far
        self._counts: dict[tuple[str, str], int] = {}

    def attach_federation(self, federation_service) -> None:
        """Wire :class:`FederationService` so the receiver can send
        :data:`DM_HISTORY_CHUNK_ACK` frames (§12)."""
        self._federation = federation_service

    async def handle_chunk(self, event: FederationEvent) -> int:
        """Persist every message in the chunk. Returns the count saved."""
        payload = event.payload or {}
        conversation_id = str(payload.get("conversation_id") or "")
        raw_messages = payload.get("messages") or []
        if not conversation_id or not isinstance(raw_messages, list):
            log.debug("DM_HISTORY_CHUNK malformed: %s", payload)
            return 0
        if not await self._dm_scope.seated(event, conversation_id):
            refuse(
                event,
                "sender holds no seat in the conversation",
                conversation=conversation_id,
            )
            return 0

        saved = 0
        for raw in raw_messages:
            msg = _dict_to_message(raw, conversation_id)
            if msg is None:
                continue
            own = await self._dm_scope.speaks_for(
                event, conversation_id, msg.sender_user_id
            )
            if not own and not await self._dm_scope.relayed_by_authority(
                event, conversation_id, msg.sender_user_id
            ):
                refuse(
                    event,
                    "message is not a seated user's of the sending household",
                    conversation=conversation_id,
                    message=msg.id,
                )
                continue
            if await self._guardian_blocked_here(
                conversation_id, msg.sender_user_id, event.from_instance
            ):
                refuse(
                    event,
                    "guardian block or DM rule",
                    conversation=conversation_id,
                    message=msg.id,
                )
                continue
            if await self._personally_blocked_here(conversation_id, msg.sender_user_id):
                refuse(
                    event,
                    "personal block",
                    conversation=conversation_id,
                    message=msg.id,
                )
                continue
            if await self._conversation_repo.insert_message_if_absent(msg):
                saved += 1
                continue
            if not own:
                # A row the authority relays for another household's member
                # only fills a gap: it never overwrites, un-deletes or rolls
                # back what that member's own household delivered.
                continue
            # Already here: the catch-up copy may carry the sender's own later
            # edit or delete — applied only onto that same sender's row in
            # that same conversation, never onto anyone else's message.
            stored = await self._conversation_repo.get_message(msg.id)
            if (
                stored is not None
                and stored.sender_user_id == msg.sender_user_id
                and stored.conversation_id == conversation_id
            ):
                await self._conversation_repo.save_message(msg)
                saved += 1

        key = (event.from_instance, conversation_id)
        self._counts[key] = self._counts.get(key, 0) + 1

        # Ack the chunk so the provider knows we persisted it (§12).
        chunk_index = payload.get("chunk_index")
        if (
            self._federation is not None
            and isinstance(chunk_index, int)
            and chunk_index >= 0
        ):
            try:
                await self._federation.send_event(
                    to_instance_id=event.from_instance,
                    event_type=FederationEventType.DM_HISTORY_CHUNK_ACK,
                    payload={
                        "conversation_id": conversation_id,
                        "chunk_index": chunk_index,
                    },
                )
            except Exception as exc:  # pragma: no cover
                log.debug("DM_HISTORY_CHUNK_ACK send failed: %s", exc, exc_info=True)
        return saved

    async def _guardian_blocked_here(
        self, conversation_id: str, sender_user_id: str, from_instance: str = ""
    ) -> bool:
        """Whether nobody here may receive *sender_user_id*'s messages in
        this conversation — a guardian block (§CP.F2), or the DM rule
        (§CP.F3: a protected account takes nothing from a household it may
        not message, keyed on the sender's own household since the group
        authority relays others') — see the class docstring. A system chat
        is exempt from the DM rule, as on every other path."""
        blocked = set(await self._guardian_block_counterparts(sender_user_id))
        conv = await self._conversation_repo.get(conversation_id)
        sender_home = (
            None
            if (conv is not None and conv.is_system)
            # One of our own people: the DM rule is about other households.
            or await self._user_repo.get_by_user_id(sender_user_id) is not None
            # A sender we know no home for: the household that sent it.
            else await self._user_repo.get_instance_for_user(sender_user_id)
            or from_instance
            or None
        )
        if not blocked and (not sender_home or self._child_protection is None):
            return False
        audience: set[str] = set()
        for m in await self._conversation_repo.list_members(conversation_id):
            if m.deleted_at is not None:
                continue
            user = await self._user_repo.get(m.username)
            if user is not None:
                audience.add(user.user_id)
        held = audience & blocked
        if sender_home:
            for uid in audience - held:
                if await self._is_protected(uid) and not (
                    await self._may_message_household(uid, sender_home)
                ):
                    held.add(uid)
        if not held:
            return False
        return (
            conv is None
            or conv.type is not ConversationType.GROUP_DM
            or audience <= held
        )

    async def _personally_blocked_here(
        self, conversation_id: str, sender_user_id: str
    ) -> bool:
        """§Privacy: whether this is a 1:1 whose local party blocked
        *sender_user_id* — history sync never puts back what the live
        ``DM_MESSAGE`` gate refused. Groups ignore personal blocks."""
        conv = await self._conversation_repo.get(conversation_id)
        if conv is None or conv.type is not ConversationType.DM:
            return False
        for m in await self._conversation_repo.list_members(conversation_id):
            user = await self._user_repo.get(m.username)
            if (
                user is not None
                and user.user_id != sender_user_id
                and await self._user_repo.is_blocked(user.user_id, sender_user_id)
            ):
                return True
        return False

    async def handle_complete(self, event: FederationEvent) -> None:
        """Publish :class:`DmHistorySyncComplete` — for a seated sender only."""
        payload = event.payload or {}
        conversation_id = str(payload.get("conversation_id") or "")
        if not conversation_id:
            return
        if not await self._dm_scope.seated(event, conversation_id):
            refuse(
                event,
                "sender holds no seat in the conversation",
                conversation=conversation_id,
            )
            return
        key = (event.from_instance, conversation_id)
        chunks = self._counts.pop(key, int(payload.get("chunks_sent") or 0))
        await self._bus.publish(
            DmHistorySyncComplete(
                conversation_id=conversation_id,
                from_instance=event.from_instance,
                chunks_received=chunks,
            )
        )


def _dict_to_message(raw: dict, conversation_id: str) -> ConversationMessage | None:
    msg_id = str(raw.get("id") or "")
    sender_user_id = str(raw.get("sender_user_id") or "")
    if not msg_id or not sender_user_id:
        return None
    msg_type = str(raw.get("type") or "text")
    if msg_type not in MESSAGE_TYPES:
        msg_type = "text"
    content = str(raw.get("content") or "")
    deleted = bool(raw.get("deleted") or False)
    if msg_type == "location" and not deleted:
        # Same rule as a live ``DM_MESSAGE``: re-round the pin, and skip a
        # malformed one rather than store raw or unparseable coordinates.
        try:
            content = normalise_location_content(content)
        except ValueError as exc:
            log.warning(
                "DM_HISTORY_CHUNK: malformed location %s skipped: %s", msg_id, exc
            )
            return None
    # Same rule as a live ``DM_MESSAGE``: the SPA puts ``media_url`` in an
    # ``href`` / ``src``, so only the local upload shape survives.
    raw_media = raw.get("media_url")
    media_url = local_media_ref(raw_media)
    if raw_media is not None and media_url is None:
        log.warning(
            "DM_HISTORY_CHUNK %s: dropped non-local media_url from peer", msg_id
        )
    return ConversationMessage(
        id=msg_id,
        conversation_id=conversation_id,
        sender_user_id=sender_user_id,
        content=content,
        created_at=_parse_iso(raw.get("created_at")),
        type=msg_type,
        media_url=media_url,
        reply_to_id=raw.get("reply_to_id"),
        deleted=deleted,
        edited_at=_parse_iso(raw.get("edited_at")) if raw.get("edited_at") else None,
    )


def _parse_iso(value) -> datetime:
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now(UTC)
