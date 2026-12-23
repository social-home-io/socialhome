"""Keeps secrets out of the access log and the server's error log.

Prevents secrets from leaking into operator log files, log shippers, or
log-aggregation services. The WebSocket endpoint uses ``?token=<raw>``
for browser auth (a browser can't set custom headers on a WebSocket).
:func:`redact_secrets` strips ``token``, ``api_key``, ``access_token``,
``password``, the household dashboard's setup token ``t`` and a signed media
URL's ``sig`` from any log text. Bearer tokens that ride in the URL *path* —
the GFS's ``/join/{token}`` invite links and ``/highlight/…/{token}``
share links, and the household's ``/api/invite-links/{token}/code``,
``/api/remote_invites/{token}/…``, ``/api/spaces/{id}/invite-tokens/{token}``
and ``/api/highlights/{id}/publish/{token}`` — are redacted too, in any
percent-encoded spelling.

Every server names :func:`redacting_access_log_formatter` in its
``ServerConfig`` (:func:`socialhome.http_server.household_server_config`,
:func:`socialhome.global_server.server.gfs_server_config`) and puts
:data:`SECRETS_LOG_FILTER` on the ``wirehawk.web`` logger: its error lines
name the route, but the traceback under them may hold the same secrets.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote_plus

from wirehawk.web import Request, StreamResponse, format_access_log

#: Query-param names whose values must be replaced with ``***`` before
#: they are written to the access log. Compared case-insensitively
#: against the *percent-decoded* parameter name.
_SENSITIVE_PARAMS: frozenset[str] = frozenset(
    {
        "token",
        "api_key",
        "access_token",
        "password",
        # The household dashboard's single-use tablet setup link
        # (``/enter?t=<token>``) — exact name only, ``tz=`` / ``at=`` untouched.
        "t",
        # The HMAC of a signed media / map-tile / app-bundle URL
        # (``?exp=…&sig=…``, :mod:`socialhome.media_signer`) — a bearer
        # credential for its TTL. ``exp`` stays readable for debugging.
        "sig",
    }
)

#: One ``?name=value`` / ``&name=value`` pair. The name is matched
#: loosely (anything up to ``=``) and checked against
#: :data:`_SENSITIVE_PARAMS` after percent-decoding, so ``%74oken=``
#: is caught the same as ``token=``.
_PARAM_RE = re.compile(r"([?&])([^=&\s#]+)=([^&\s#]*)")


def _redact_match(m: re.Match[str]) -> str:
    sep, name, value = m.group(1), m.group(2), m.group(3)
    if not value or unquote_plus(name).lower() not in _SENSITIVE_PARAMS:
        return m.group(0)
    return f"{sep}{name}=***"


def redact_query_string(line: str) -> str:
    """Replace sensitive query-param values with ``***``.

    Works on URLs, request lines, and any free-text string that may
    contain query-string fragments. Only parameters introduced by
    ``?``/``&`` whose percent-decoded name exactly equals a sensitive
    name are redacted, so lookalikes (``tokenize``, ``tz``, ``at``)
    are left untouched.
    """
    if not line:
        return line
    return _PARAM_RE.sub(_redact_match, line)


#: One path separator: ``/`` or its percent-encoded ``%2F`` (the
#: patterns compile with ``re.IGNORECASE``, so ``%2f`` too).
_SL = r"(?:/|%2f)"
#: One path segment: no separator (literal or encoded), query, fragment or
#: whitespace. Excluding ``%2F`` keeps segment boundaries unambiguous, so
#: matching stays linear on a long run of encoded slashes. A quote is an
#: ordinary path character, so it belongs to the segment: of a path quoted in
#: a traceback the closing quote is redacted along with the token.
#: A token segment has no condition on what follows: a request with a trailing
#: slash or a mistyped suffix still carries the credential.
_SEG = r"(?:(?!%2f)[^/?#\s])+"
#: Where a URL path may start in a log field: the start of the value
#: (``%{Referer}i`` relative form), after whitespace (``%r`` request
#: line ``GET /…``), after a quote or parenthesis (a path quoted in a
#: traceback), or right after a ``//authority`` (absolute Referer).
#: Anchoring here keeps ``/api/…/join/x`` or ``/static/highlight/…``
#: from matching a root-level shape.
_PATH_START = r"(^|[\s'\"(]|//[^/?#\s]*)"


def _lit(path: str) -> str:
    """Regex for a literal route prefix in any percent-encoded spelling.

    The router decodes ``/%6aoin/x`` to ``/join/x``, so every character
    may arrive as itself or as ``%XX``; ``/`` may also arrive as ``%2F``.
    """
    return "".join(
        _SL if c == "/" else f"(?:{re.escape(c)}|%{ord(c):02x})" for c in path
    )


def _token_re(*parts: str) -> re.Pattern[str]:
    """Compile ``(start)(prefix)(token)`` for a prefix of literals and segments.

    Each part is literal path text, encoded by :func:`_lit`, or the marker
    ``"{seg}"``, which stands for one non-secret path segment.
    """
    prefix = "".join(_SEG if part == "{seg}" else _lit(part) for part in parts)
    return re.compile(rf"{_PATH_START}({prefix})({_SEG})", re.IGNORECASE)


#: URL paths whose segment IS a bearer credential — anyone holding the
#: string can use it. Each pattern captures ``(start, prefix, token)``;
#: only the token is replaced. Every prefix matches in any percent-encoded
#: spelling (:func:`_lit`). GFS shapes:
#:
#: * ``/join/{gfs_token}`` — invite-link landing; the token serves the
#:   space's invite blob.
#: * ``/highlight/{instance_id}/{highlight_id}/{token}`` — public
#:   highlight share link (and the ``Referer`` its viewer's assets send).
#: * ``/gfs/highlight_tokens/{token}/revoke`` and
#:   ``/gfs/spaces/{space_id}/invite/{gfs_token}`` — the owner's signed
#:   revoke calls name the same tokens.
#:
#: Household shapes (all under ``/api/``):
#:
#: * ``/api/invite-links/{token}/code`` — unauthenticated by design; the
#:   invite-link token is the credential that redeems the link.
#: * ``/api/remote_invites/{token}/{accept|decline}`` — the remote space
#:   invitation's token.
#: * ``/api/spaces/{id}/invite-tokens/{token}`` — an admin revoking a
#:   space invite link names the live link token.
#: * ``/api/highlights/{id}/publish/{token}`` — revoking one public
#:   highlight share token (the same token the GFS ``/highlight/…`` link
#:   carries).
_PATH_TOKEN_RES: tuple[re.Pattern[str], ...] = (
    _token_re("/join/"),
    _token_re("/highlight/", "{seg}", "/", "{seg}", "/"),
    _token_re("/gfs/highlight_tokens/"),
    _token_re("/gfs/spaces/", "{seg}", "/invite/"),
    _token_re("/api/invite-links/"),
    _token_re("/api/remote_invites/"),
    _token_re("/api/spaces/", "{seg}", "/invite-tokens/"),
    _token_re("/api/highlights/", "{seg}", "/publish/"),
)


def _redact_path_match(m: re.Match[str]) -> str:
    return f"{m.group(1)}{m.group(2)}***"


def redact_secrets(line: str) -> str:
    """Redact sensitive query params AND bearer tokens carried in paths.

    Query handling is :func:`redact_query_string`; on top of it, every
    :data:`_PATH_TOKEN_RES` shape has its token segment replaced with
    ``***`` (the rest of the path stays readable for operators).
    """
    if not line:
        return line
    for pattern in _PATH_TOKEN_RES:
        line = pattern.sub(_redact_path_match, line)
    return redact_query_string(line)


class SecretsLogFilter(logging.Filter):
    """Redact bearer tokens from a log record's message and traceback.

    For wirehawk's error log (``wirehawk.web``): the message names the route
    (``Error handling GET /join/{token}``), but an exception's own text may
    quote a path or a URL with its token. The message is rendered once and redacted (:func:`redact_secrets`); a
    traceback is pre-rendered into ``exc_text``, redacted, so handlers
    print that instead of formatting the exception again. Never drops a
    record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_secrets(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        return True


#: The one shared filter instance; ``Logger.addFilter`` is idempotent for it.
SECRETS_LOG_FILTER = SecretsLogFilter()


def redacting_access_log_formatter(
    request: Request, response: StreamResponse | None, duration: float
) -> str | None:
    """wirehawk's access-log line with every secret redacted.

    The built-in line (``remote "METHOD path HTTP/x" status ms``,
    :func:`wirehawk.web.format_access_log`) logs no query string, no
    ``Referer`` and escapes the path; this only replaces the bearer tokens a
    path carries (:func:`redact_secrets`), and names the TCP peer. The
    built-in one names ``request.client_ip`` once ``trusted_proxies`` is set
    (the GFS): its log would then collect which address opened what, and
    when. Hand it to ``AccessLogConfig(formatter=...)``.
    """
    line = format_access_log(request, response, duration)
    _client, _, rest = line.partition(" ")
    return redact_secrets(f"{request.remote_address.host} {rest}")
