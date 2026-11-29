"""The per-request reply key of a direct file answer (v_98).

Owner 2026-11-29 ("one path, two key sources"): a direct file exchange —
``SPACE_MEDIA_WANTED`` and its binary ``SPACE_MEDIA_BLOB`` answer over the
link or the reader's web address (``docs/protocol/media.md``) — is ONE
mechanism for every household. Its frame, receipt, budget and transport
order are those of #1439; only the key the answer is sealed under has two
sources:

* a household we hold a row for (paired, or seated through a GFS): the
  pair's session key, as ever;
* a member household we hold **no** row for (reached only over the mesh):
  a **reply key** the reader made for this request. The reader's request
  carries a fresh X25519 public key (``reply_key``: ``{suite, pk, inbox}``,
  sealed inside the routed request, origin-signed); the holder answers
  under HKDF(ECDH(holder ephemeral, reader key)), naming the request
  (``reply_to``), its own ephemeral key and its identity key in the
  answer's plaintext routing fields. Forward secrecy per request.

The reader resolves such an answer — on the HTTPS inbox by the ``inbox``
id it announced (its web address is ``<base>/<inbox>``), on a link by the
``reply_to`` the frame names — to a **transient** row built here
(:meth:`ReplyKeys.instance_for`): only for a request it made, only from
the household it asked (the identity key must derive to the sender's
instance id, §4.1.2), only for a media chunk or the address probe. Every
§24.11 step after the lookup (timestamp, signature, replay cache,
decrypt, ban, gates) then runs unchanged, and the ``web_receipt`` is made
under the same key.

Bounds: :data:`MAX_PENDING` reader keys (:data:`MAX_PER_HOLDER` per
holder), :data:`MAX_ANSWER_KEYS` holder keys, each for
:data:`REPLY_KEY_TTL_S`. A full table refuses a new request's key (the
fetch keeps the mesh route) — never evicts a live one.
"""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..crypto import b64url_decode, derive_instance_id, x25519_exchange
from ..domain.federation import (
    FederationEventType,
    InstanceSource,
    PairingStatus,
    RemoteInstance,
)
from ..domain.federation_capabilities import FederationCapability
from . import routed_crypto

if TYPE_CHECKING:
    from ..infrastructure.key_manager import KeyManager

#: The one suite: X25519 between the reader's request key and the holder's
#: ephemeral, HKDF-SHA256 to a 32-byte key used as the pair session key is.
REPLY_KEY_SUITE_X25519_HKDF: str = "x25519-hkdf-sha256-v1"
SUPPORTED_REPLY_KEY_SUITES: frozenset[str] = frozenset({REPLY_KEY_SUITE_X25519_HKDF})


class UnsupportedReplyKeySuite(ValueError):
    """A ``reply_key`` naming a suite this build does not implement — never
    defaulted."""


#: The request field (inside the sealed, origin-signed routed request).
REPLY_KEY_FIELD: str = "reply_key"
#: The answer's plaintext routing fields (the signature does not cover them;
#: none needs it: a wrong one opens nothing — see the module doc).
REPLY_TO_FIELD: str = "reply_to"
REPLY_EPH_FIELD: str = "reply_eph_pk"
IDENTITY_PK_FIELD: str = "identity_pk"

#: What an answer under a reply key may be: a media chunk, or the one small
#: envelope that proves a web address (``WebAddresses.ensure_proven``).
REPLY_KEY_EVENT_TYPES: frozenset[str] = frozenset(
    {
        FederationEventType.SPACE_MEDIA_BLOB.value,
        FederationEventType.INSTANCE_CAPABILITIES_UPDATED.value,
    }
)

#: How long a request's key lives: the longest a direct answer runs (a
#: piece's send is capped at 10 min) plus a margin.
REPLY_KEY_TTL_S: float = 15 * 60.0
MAX_PENDING: int = 256
MAX_PER_HOLDER: int = 8
MAX_ANSWER_KEYS: int = 512

_INFO = b"socialhome/direct-reply/v1"
#: An inbox id: 32 hex characters (``secrets``-strength, like a pairing's).
_INBOX_HEX = 32


def derive_reply_key(*, my_priv_b64: str, peer_pub_b64: str, inbox: str) -> bytes:
    """The 32-byte key both sides derive: HKDF-SHA256 over the X25519 shared
    secret, salted with the request's inbox id (one key per request)."""
    shared = x25519_exchange(b64url_decode(my_priv_b64), b64url_decode(peer_pub_b64))
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=inbox.encode("ascii"), info=_INFO
    ).derive(shared)


def _is_inbox(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == _INBOX_HEX
        and all(c in "0123456789abcdef" for c in value)
    )


def parse_reply_key(field: object) -> tuple[str, str]:
    """``(pk_b64, inbox)`` of a request's ``reply_key``. Raises
    :class:`UnsupportedReplyKeySuite` for an unknown suite and
    :class:`ValueError` / :class:`TypeError` for anything malformed."""
    if not isinstance(field, dict):
        raise TypeError("reply_key is not an object")
    if field.get("suite") not in SUPPORTED_REPLY_KEY_SUITES:
        raise UnsupportedReplyKeySuite(f"reply_key suite {field.get('suite')!r}")
    pk = field.get("pk")
    inbox = field.get("inbox")
    if not isinstance(pk, str) or len(pk) > 64 or not _is_inbox(inbox):
        raise ValueError("malformed reply_key")
    if len(b64url_decode(pk)) != 32:
        raise ValueError("reply_key pk is not an X25519 key")
    assert isinstance(inbox, str)
    return pk, inbox


@dataclass(slots=True)
class _Pending:
    priv: str
    holder: str
    expires: float


@dataclass(slots=True, frozen=True)
class AnswerKey:
    """What a holder seals a direct answer to one requester under."""

    key: bytes
    inbox: str
    eph_pk: str
    expires: float


class ReplyKeys:
    """Both sides' bounded, in-memory reply-key tables (never stored)."""

    __slots__ = ("_answers", "_key_manager", "_pending")

    def __init__(self, key_manager: KeyManager) -> None:
        self._key_manager = key_manager
        self._pending: OrderedDict[str, _Pending] = OrderedDict()
        self._answers: OrderedDict[str, AnswerKey] = OrderedDict()

    # ── Reader side ────────────────────────────────────────────────────

    def mint(self, holder: str) -> dict | None:
        """A fresh ``reply_key`` field for a request to *holder*, or
        ``None`` when the table is full (overall or for that holder) — the
        request then goes without one and the answer keeps the mesh
        route."""
        now = time.monotonic()
        self._prune(now)
        if len(self._pending) >= MAX_PENDING or (
            sum(1 for p in self._pending.values() if p.holder == holder)
            >= MAX_PER_HOLDER
        ):
            return None
        priv, pub = routed_crypto.generate_ephemeral_keypair()
        inbox = secrets.token_hex(_INBOX_HEX // 2)
        self._pending[inbox] = _Pending(priv, holder, now + REPLY_KEY_TTL_S)
        return {"suite": REPLY_KEY_SUITE_X25519_HKDF, "pk": pub, "inbox": inbox}

    def instance_for(self, inbox: str, envelope: dict) -> RemoteInstance | None:
        """The transient row an answer under the request *inbox* is checked
        against — only when that request is live, the answer comes from the
        holder it was made for, the identity key it ships derives to that
        holder and the event is a media chunk or the address probe. Its keys
        are the reply key, wrapped as a row's are (:class:`KeyManager`).
        ``None`` otherwise."""
        now = time.monotonic()
        self._prune(now)
        pending = self._pending.get(inbox) if _is_inbox(inbox) else None
        if pending is None or not isinstance(envelope, dict):
            return None
        sender = envelope.get("from_instance")
        if sender != pending.holder:
            return None
        if envelope.get("event_type") not in REPLY_KEY_EVENT_TYPES:
            return None
        if envelope.get(REPLY_TO_FIELD) != inbox:
            return None
        try:
            identity = bytes.fromhex(str(envelope.get(IDENTITY_PK_FIELD) or ""))
            if derive_instance_id(identity) != sender:
                return None
            key = derive_reply_key(
                my_priv_b64=pending.priv,
                peer_pub_b64=str(envelope.get(REPLY_EPH_FIELD) or ""),
                inbox=inbox,
            )
        except ValueError, TypeError:
            return None
        wrapped = self._key_manager.encrypt(key)
        return RemoteInstance(
            id=pending.holder,
            display_name="",
            remote_identity_pk=identity.hex(),
            key_self_to_remote=wrapped,
            key_remote_to_self=wrapped,
            remote_inbox_url="",
            local_inbox_id=inbox,
            status=PairingStatus.CONFIRMED,
            source=InstanceSource.SPACE_SESSION,
            proto_version=FederationCapability.MIN_FOR_MESH_DIRECT,
            sig_suite="ed25519",
            share_home=False,
        )

    def inbox_for_frame(self, holder: str, envelope: dict) -> str | None:
        """The request a link frame from *holder* answers: the ``reply_to``
        it names, when that is a live request made to *holder*."""
        inbox = envelope.get(REPLY_TO_FIELD) if isinstance(envelope, dict) else None
        if not _is_inbox(inbox):
            return None
        assert isinstance(inbox, str)
        pending = self._pending.get(inbox)
        return inbox if pending is not None and pending.holder == holder else None

    # ── Holder side ────────────────────────────────────────────────────

    def note(self, requester: str, field: object) -> AnswerKey | None:
        """Keep the reply key *requester* sent in a request that came from
        it (routed, origin-signed). Raises :class:`UnsupportedReplyKeySuite`
        / :class:`ValueError` for one this build does not take; ``None``
        when the table is full of live keys."""
        pk, inbox = parse_reply_key(field)
        now = time.monotonic()
        self._prune(now)
        self._answers.pop(requester, None)
        if len(self._answers) >= MAX_ANSWER_KEYS:
            return None
        priv, eph = routed_crypto.generate_ephemeral_keypair()
        answer = AnswerKey(
            key=derive_reply_key(my_priv_b64=priv, peer_pub_b64=pk, inbox=inbox),
            inbox=inbox,
            eph_pk=eph,
            expires=now + REPLY_KEY_TTL_S,
        )
        self._answers[requester] = answer
        return answer

    def answer_key(self, requester: str) -> AnswerKey | None:
        """The live key a direct answer to *requester* is sealed under."""
        self._prune(time.monotonic())
        return self._answers.get(requester)

    def routing_fields(self, answer: AnswerKey, own_identity_pk: bytes) -> dict:
        """The plaintext fields an answer under *answer* carries."""
        return {
            REPLY_TO_FIELD: answer.inbox,
            REPLY_EPH_FIELD: answer.eph_pk,
            IDENTITY_PK_FIELD: own_identity_pk.hex(),
        }

    def _prune(self, now: float) -> None:
        for table in (self._pending, self._answers):
            for k in [k for k, v in table.items() if v.expires <= now]:
                del table[k]
