/**
 * CommentThread — threaded comment display (§23.46).
 *
 * Renders a nested comment tree with inline reply / edit / delete
 * affordances. The two draft surfaces — the inline "Reply to {author}…"
 * form and the always-visible "Add a comment…" field at the bottom —
 * each keep their own draft per post (``textDraft``): the comment sheet
 * is reused from post to post, and text typed under one post must never
 * show up, or go out, under another. A send in flight blocks only its
 * own draft. Edit uses local component state (multiple can coexist).
 */
import { canModerate } from '@/features/spaces/spaceRoles'
import type { Signal } from '@preact/signals'
import type { RefObject, TextareaHTMLAttributes } from 'preact'
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks'
import { Avatar } from './Avatar'
import { Button } from './Button'
import {
  EmojiAutocomplete,
  checkForEmojiTrigger,
  closeEmojiAutocomplete,
  handleEmojiAutocompleteKey,
} from './EmojiAutocomplete'
import { EmojiPickButton } from './EmojiPickButton'
import {
  MentionAutocomplete,
  checkForMentionTrigger,
  closeMentionAutocomplete,
  handleMentionAutocompleteKey,
  mentionInputAria,
} from './MentionAutocomplete'
import { TypingIndicator, sendTyping } from './TypingIndicator'
import { currentUser } from '@/store/auth'
import { clearTextDraft, textDraft } from '@/store/textDrafts'
import { spaceMentionRender, viewerMayComment, viewerSpaceRole } from '@/store/spaceMembers'
import { MentionText } from './MentionText'
import { PersonButton, openSpaceMention } from './PersonButton'
import { personHint } from '@/utils/personHint'
import { resolveAvatar, resolveDisplayName } from '@/utils/avatar'
import type { Comment } from '@/types'
import { confirmDialog } from '@/components/confirm'
import { openReport } from './ReportDialog'
import { t, formatLocale } from '@/i18n/i18n'
import { growTextarea, isSendKey } from '@/utils/autoGrow'
import { visibleArea } from '@/utils/popoverPlacement'

interface CommentThreadProps {
  comments: Comment[]
  /** When set, the thread lives inside a space — drives avatar + display-name
   *  resolution through the per-space override cache AND scopes the
   *  ``comment.user_typing`` fan-out to space members. */
  spaceId?: string | null
  /** Post the thread belongs to. Required for typing indicators; left
   *  optional only so existing test fixtures keep working. */
  postId?: string
  /** Rejects when the comment wasn't sent (after telling the user): the
   *  text then stays in the field. */
  onReply: (parentId: string | null, content: string) => Promise<void>
  onDelete?: (commentId: string) => Promise<void> | void
  /** Rejects when the edit wasn't saved: the editor stays open. */
  onEdit?: (commentId: string, content: string) => Promise<void>
  /** The comment a link pointed at (``?comment=``): picked out. Every
   *  comment carries ``id="comment-{id}"`` so the page can scroll to it. */
  pickedId?: string | null
}

/** Draft key of a post's "Add a comment…" field; a reply's adds
 *  ``:reply:{commentId}``. */
function commentDraftKey(postId: string | undefined, replyTo: string | null): string {
  const base = `comment:${postId ?? ''}`
  return replyTo ? `${base}:reply:${replyTo}` : base
}

/** The server's comment limit (``MAX_COMMENT_LENGTH``). */
const MAX_COMMENT_LENGTH = 2000
/** Show a ``n/2000`` count once a comment gets this long. */
const COUNT_FROM = 1800
/** Share of the visible height a growing comment may take… */
const COMMENT_FIELD_SHARE = 0.4
/** …but never less than ~3 lines. */
const MIN_COMMENT_FIELD_PX = 72

/** Height cap for a growing comment field, given the visible height
 *  (the visual viewport: a phone keyboard shrinks it). */
export function commentFieldCap(visibleHeight: number): number {
  return Math.max(MIN_COMMENT_FIELD_PX, Math.floor(visibleHeight * COMMENT_FIELD_SHARE))
}

type CommentFieldProps = Omit<TextareaHTMLAttributes<HTMLTextAreaElement>, 'value' | 'onKeyDown'> & {
  value: string
  /** The send key (``isSendKey``: Enter with a keyboard; on a touch
   *  screen Return is a new line and the button sends). */
  onSend: () => void
  /** Other keys — return ``true`` when consumed (autocomplete). */
  onKey?: (e: KeyboardEvent) => boolean
  /** The field element, for an owner that needs it (the emoji button
   *  inserts at its caret). */
  fieldRef?: RefObject<HTMLTextAreaElement | null>
}

/** A comment's text field: one line to start, grows with the text up to
 *  ~40 % of the visible height, then scrolls inside; shrinks back when
 *  the text is sent or deleted. */
function CommentField({ value, onSend, onKey, autoFocus, fieldRef, ...rest }: CommentFieldProps) {
  const ownRef = useRef<HTMLTextAreaElement | null>(null)
  const ref = fieldRef ?? ownRef
  // ``autofocus`` only works once per page load; focus on mount so
  // "Reply" / "Edit" leave the caret in the field, ready to type.
  // The caret goes to the end, after the text being edited.
  useEffect(() => {
    const el = ref.current
    if (!autoFocus || !el) return
    el.focus()
    el.setSelectionRange(el.value.length, el.value.length)
  }, [autoFocus])
  // Fit the text, and again when the visible height changes (the phone
  // keyboard opens or closes, the phone turns): the cap follows it.
  useLayoutEffect(() => {
    const grow = () => {
      const el = ref.current
      if (!el) return
      const area = visibleArea()
      growTextarea(el, commentFieldCap(area.bottom - area.top))
    }
    grow()
    const vv = window.visualViewport
    window.addEventListener('resize', grow)
    vv?.addEventListener('resize', grow)
    return () => {
      window.removeEventListener('resize', grow)
      vv?.removeEventListener('resize', grow)
    }
  }, [value])
  return (
    <textarea
      {...rest}
      ref={ref}
      rows={1}
      maxLength={MAX_COMMENT_LENGTH}
      value={value}
      onKeyDown={(e) => {
        if (onKey?.(e)) return
        if (isSendKey(e)) {
          e.preventDefault()
          onSend()
        }
      }}
    />
  )
}

/** ``n/2000`` once a comment nears the limit. */
function CommentCount({ text }: { text: string }) {
  if (text.length < COUNT_FROM) return null
  return (
    <span class="sh-char-count sh-comment-count">
      {text.length}/{MAX_COMMENT_LENGTH}
    </span>
  )
}

/** Splice an emoji into a Signal-bound text input at ``[start, end]``.
 *  Used by the ``:foo`` autocomplete to replace the typed token with
 *  the picked glyph. */
function spliceIntoSignal(
  target: Signal<string>,
  emoji: string,
  range: [number, number],
): void {
  const [start, end] = range
  const before = target.value.slice(0, start)
  const after = target.value.slice(end)
  target.value = before + emoji + after
}

/** Generic ``onInput`` handler that syncs the input value into a
 *  signal AND fires the ``:foo`` autocomplete check. The autocomplete
 *  needs a splice callback so a single ``<EmojiAutocomplete>`` mount
 *  can route picks back to whichever input started the trigger. */
function bindEmojiAwareInput(target: Signal<string>, spaceId?: string | null) {
  const splice = (emoji: string, range: [number, number]) =>
    spliceIntoSignal(target, emoji, range)
  return (e: Event) => {
    const t = e.target as HTMLTextAreaElement
    target.value = t.value
    checkForEmojiTrigger(t.value, t.selectionStart ?? 0, t, splice)
    // Space threads only (``spaceId`` null → never opens): ``@`` picks a
    // member of the space.
    checkForMentionTrigger(t.value, t.selectionStart ?? 0, t, spaceId, splice)
  }
}

/** Autocomplete keys first (mention, then emoji); ``true`` = consumed.
 *  An Escape that closes a list stops there: the comment sheet around
 *  the field (which closes on Escape) stays open. */
function autocompleteKey(e: KeyboardEvent): boolean {
  if (handleMentionAutocompleteKey(e) || handleEmojiAutocompleteKey(e)) {
    e.preventDefault()
    if (e.key === 'Escape') e.stopPropagation()
    return true
  }
  return false
}

function closeAutocompletes(): void {
  closeEmojiAutocomplete()
  closeMentionAutocomplete()
}

/** Spread onto a comment input: live combobox ARIA while the mention
 *  picker is anchored to that input (looked up by its id, so each input
 *  only claims the picker it opened). */
function mentionAria(id: string, spaceId?: string | null) {
  if (!spaceId) return {}
  return mentionInputAria(document.getElementById(id), 'textarea')
}

export function CommentThread(
  { comments, spaceId, postId, onReply, onDelete, onEdit, pickedId = null }: CommentThreadProps,
) {
  // Same 2-second cooldown the DM thread uses (DmThreadPage). The
  // server already throttles to 1 emit / sec internally; the client
  // throttle just trims keystroke chatter on the WS pipe.
  const typingTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const fireTyping = () => {
    if (!postId) return
    if (typingTimer.current) return
    sendTyping({ postId, spaceId: spaceId ?? null })
    typingTimer.current = setTimeout(() => {
      typingTimer.current = null
    }, 2000)
  }
  const topLevel = comments.filter(c => !c.parent_id)
  const replies = (parentId: string) =>
    comments.filter(c => c.parent_id === parentId)
  // The comment whose "Reply to …" form is open (at most one).
  const [replyTo, setReplyTo] = useState<string | null>(null)
  const newDraft = textDraft(commentDraftKey(postId, null))
  const replyDraft = replyTo ? textDraft(commentDraftKey(postId, replyTo)) : null
  const newField = useRef<HTMLTextAreaElement | null>(null)
  const replyField = useRef<HTMLTextAreaElement | null>(null)

  const handleSubmit = async (parentId: string | null) => {
    // Bound to this post (and comment) now: whatever the sheet shows by
    // the time the server answers, only this draft is cleared.
    const key = commentDraftKey(postId, parentId)
    const draft = textDraft(key)
    const text = draft.text.value
    if (!text.trim() || draft.sending.value) return
    draft.sending.value = true
    try {
      await onReply(parentId, text)
      clearTextDraft(key, text)
      if (parentId) setReplyTo(cur => (cur === parentId ? null : cur))
    } catch {
      // The owner showed the error; the text stays to send again.
    } finally {
      draft.sending.value = false
    }
  }

  // A follower writes only while the space lets followers comment; it
  // still reads the thread and deletes its own comments.
  const mayComment = viewerMayComment(spaceId)

  // The "Add a comment…" row at the bottom, on an empty thread as on a
  // full one — or, for a follower who may not comment, why not.
  const newCommentRow = !mayComment ? (
    <p class="sh-comment-new sh-muted" data-testid="comments-read-only">
      {t('comments.followers_read_only')}
    </p>
  ) : (
    <div class="sh-comment-new">
      <CommentField placeholder={t('comments.placeholder')} value={newDraft.text.value}
        id="sh-comment-new-input"
        fieldRef={newField}
        {...mentionAria('sh-comment-new-input', spaceId)}
        onInput={(e) => {
          bindEmojiAwareInput(newDraft.text, spaceId)(e)
          fireTyping()
        }}
        onKey={autocompleteKey}
        onSend={() => void handleSubmit(null)}
        onBlur={closeAutocompletes}
        aria-label={t('comments.new_aria')} />
      <CommentCount text={newDraft.text.value} />
      <EmojiPickButton target={newDraft.text} field={newField} openKey={`comment-new-${postId ?? ''}`} />
      <Button onClick={() => handleSubmit(null)} loading={newDraft.sending.value}
              disabled={!newDraft.text.value.trim()}>
        {t('comments.post')}
      </Button>
    </div>
  )

  if (topLevel.length === 0) {
    return (
      <div class="sh-comments">
        <div class="sh-comment-empty sh-muted">
          {t('comments.empty')}
        </div>
        {postId && (
          <TypingIndicator scope={`post:${postId}`} />
        )}
        {newCommentRow}
        <EmojiAutocomplete />
        {spaceId && <MentionAutocomplete />}
      </div>
    )
  }

  return (
    <div class="sh-comments">
      {topLevel.map(c => (
        <div key={c.id} class="sh-comment">
          <CommentItem comment={c} spaceId={spaceId}
            onDelete={onDelete} onEdit={onEdit} picked={c.id === pickedId}
            onReplyClick={mayComment
              ? () => setReplyTo(cur => (cur === c.id ? null : c.id))
              : undefined} />
          {replies(c.id).length > 0 && (
            <div class="sh-comment-replies">
              {replies(c.id).map(r => (
                <CommentItem key={r.id} comment={r} spaceId={spaceId}
                  onDelete={onDelete} onEdit={onEdit} indent picked={r.id === pickedId} />
              ))}
            </div>
          )}
          {mayComment && replyTo === c.id && replyDraft && (
            <div class="sh-comment-reply-form">
              <CommentField placeholder={t('comments.reply_placeholder', { name: c.author })}
                id="sh-comment-reply-input"
                {...mentionAria('sh-comment-reply-input', spaceId)}
                fieldRef={replyField}
                value={replyDraft.text.value} autoFocus
                aria-label={t('comments.reply_aria', { name: c.author })}
                onInput={(e) => {
                  bindEmojiAwareInput(replyDraft.text, spaceId)(e)
                  fireTyping()
                }}
                onKey={autocompleteKey}
                onSend={() => void handleSubmit(c.id)}
                onBlur={closeAutocompletes} />
              <CommentCount text={replyDraft.text.value} />
              <EmojiPickButton target={replyDraft.text} field={replyField}
                openKey={`reply-${postId ?? ''}-${c.id}`} />
              <Button variant="secondary"
                      onClick={() => {
                        // Cancel discards this reply's text.
                        clearTextDraft(commentDraftKey(postId, c.id))
                        setReplyTo(null)
                      }}>
                {t('common.cancel')}
              </Button>
              <Button onClick={() => handleSubmit(c.id)}
                      loading={replyDraft.sending.value}
                      disabled={!replyDraft.text.value.trim()}>
                {t('comments.reply')}
              </Button>
            </div>
          )}
        </div>
      ))}
      {postId && (
        <TypingIndicator scope={`post:${postId}`} />
      )}
      {newCommentRow}
      {/* Mounted once for the whole thread; module-level state keeps it
          singleton across both input surfaces. Each input
          registers its own splice target via :func:`checkForEmojiTrigger`
          / :func:`checkForMentionTrigger`. */}
      <EmojiAutocomplete />
      {spaceId && <MentionAutocomplete />}
    </div>
  )
}

function CommentItem({ comment, spaceId, onDelete, onEdit, onReplyClick, indent, picked }: {
  comment: Comment
  spaceId?: string | null
  onDelete?: (id: string) => Promise<void> | void
  onEdit?: (id: string, content: string) => Promise<void>
  onReplyClick?: () => void
  indent?: boolean
  picked?: boolean
}) {
  // The row's anchor: ``id`` to scroll to, focusable for the jump, and
  // marked when a link pointed at it.
  const rowProps = {
    id: `comment-${comment.id}`,
    tabIndex: -1,
    class: `sh-comment-item ${indent ? 'sh-comment--indent' : ''}${picked ? ' sh-comment-item--picked' : ''}`,
  }
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(comment.content ?? '')
  const [saving, setSaving] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  // Closing the editor (save, cancel, Escape) hands focus back to the
  // ··· button that opened it, instead of dropping it on the page.
  const overflowBtn = useRef<HTMLButtonElement | null>(null)
  const wasEditing = useRef(false)
  useEffect(() => {
    if (editing) {
      wasEditing.current = true
    } else if (wasEditing.current) {
      wasEditing.current = false
      overflowBtn.current?.focus()
    }
  }, [editing])

  const isMine = currentUser.value?.user_id === comment.author
  // In a space, acting on somebody else's comment is content authority
  // (owner / admin / moderator, from the viewer's SPACE role); on the
  // household feed it stays the household admin's delete.
  const moderates = spaceId
    ? canModerate(viewerSpaceRole(spaceId))
    : !!currentUser.value?.is_admin
  // Editing or deleting one's own comment is writing: a follower needs the
  // comment switch (the server refuses it otherwise; owner 2026-11-28:
  // with comments off for followers they can't remove one either).
  const ownLocked = isMine && !moderates && !viewerMayComment(spaceId)
  const canDelete = !!onDelete && ((isMine && !ownLocked) || moderates)
  const deleteLocked = !!onDelete && ownLocked
  const lockedHintId = `sh-comment-locked-${comment.id}`
  const canEdit = !!onEdit && comment.type === 'text'
    && ((isMine && viewerMayComment(spaceId)) || (!!spaceId && moderates))

  const authorName = resolveDisplayName(spaceId, comment.author)
  const avatarUrl = resolveAvatar(spaceId, comment.author, null)

  if (comment.content === null || comment.deleted) {
    return (
      <div {...rowProps}>
        <em class="sh-muted">(deleted)</em>
      </div>
    )
  }

  if (editing) {
    const save = async () => {
      // A held Enter must not save twice.
      if (!draft.trim() || !onEdit || saving) return
      setSaving(true)
      try {
        await onEdit(comment.id, draft)
        setEditing(false)
      } catch {
        // The owner showed the error; the editor stays open with the text.
      } finally {
        setSaving(false)
      }
    }
    return (
      <div {...rowProps}>
        <Avatar name={authorName} src={avatarUrl} size={28} />
        <div class="sh-comment-body">
          <div class="sh-comment-bubble sh-comment-bubble--editing">
            <span class="sh-comment-author">{authorName}</span>
            <CommentField value={draft} autoFocus
              aria-label={t('common.edit')}
              onInput={(e) => setDraft((e.target as HTMLTextAreaElement).value)}
              onSend={() => void save()}
              onKey={(e) => {
                if (e.key !== 'Escape') return false
                // Closes the editor, not the comment sheet around it.
                e.stopPropagation()
                setEditing(false)
                return true
              }} />
          </div>
          <div class="sh-comment-actions">
            <button type="button" class="sh-link"
                    disabled={saving}
                    onClick={() => void save()}>
              {t('common.save')}
            </button>
            <button type="button" class="sh-link sh-link--muted"
                    onClick={() => {
                      setEditing(false)
                      setDraft(comment.content ?? '')
                    }}>
              {t('common.cancel')}
            </button>
          </div>
        </div>
      </div>
    )
  }

  const closeMenu = () => setMenuOpen(false)
  // Anyone may report someone else's comment — in a space it goes to the
  // space's moderators (``ReportDialog``).
  const canReport = !isMine
  const hasMenu = canEdit || canDelete || deleteLocked || canReport

  const hint = () => personHint(spaceId, comment.author)
  return (
    <div {...rowProps}>
      <PersonButton userId={comment.author} hint={hint}
        class="sh-person-btn--avatar" decorative>
        <Avatar name={authorName} src={avatarUrl} size={28} />
      </PersonButton>
      <div class="sh-comment-body">
        <div class="sh-comment-bubble">
          <PersonButton userId={comment.author} hint={hint}
            class="sh-person-btn--name sh-comment-author"
            data-testid="comment-author">
            {authorName}
          </PersonButton>
          <span class="sh-comment-text">
            <MentionText text={comment.content ?? ''}
              {...spaceMentionRender(spaceId, comment.author)}
              onMention={spaceId
                ? (token) => openSpaceMention(spaceId, token)
                : undefined} />
          </span>
        </div>
        <div class="sh-comment-actions">
          {onReplyClick && (
            <button class="sh-link" type="button"
                    onClick={onReplyClick}>{t('comments.reply')}</button>
          )}
          <time title={new Date(comment.created_at).toLocaleString(formatLocale())}>
            {formatRelative(comment.created_at)}
          </time>
          {comment.edited_at && (
            <span class="sh-comment-edited">{t('comments.edited')}</span>
          )}
          {hasMenu && (
            <div class="sh-comment-overflow-wrap">
              <button
                ref={overflowBtn}
                type="button"
                class="sh-comment-overflow"
                aria-haspopup="menu"
                aria-expanded={menuOpen}
                aria-label={t('comments.options_aria')}
                onClick={() => setMenuOpen((v) => !v)}
                onBlur={() => setTimeout(closeMenu, 100)}>
                ···
              </button>
              {menuOpen && (
                <div class="sh-post-menu" role="menu">
                  {canEdit && (
                    <button
                      role="menuitem"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => {
                        closeMenu()
                        setDraft(comment.content ?? '')
                        setEditing(true)
                      }}>
                      {t('common.edit')}
                    </button>
                  )}
                  {canDelete && (
                    <button
                      role="menuitem"
                      class="sh-post-menu-danger"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={async () => {
                        closeMenu()
                        if (await confirmDialog(t('comments.confirm_delete'), { destructive: true })) {
                          void onDelete!(comment.id)
                        }
                      }}>
                      {t('common.delete')}
                    </button>
                  )}
                  {deleteLocked && (
                    <>
                      <button
                        role="menuitem"
                        class="sh-post-menu-danger"
                        disabled
                        aria-describedby={lockedHintId}>
                        {t('common.delete')}
                      </button>
                      <p id={lockedHintId} class="sh-post-menu-hint">
                        {t('comments.follower_delete_off')}
                      </p>
                    </>
                  )}
                  {canReport && (
                    <button
                      role="menuitem"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => {
                        closeMenu()
                        openReport('comment', comment.id, spaceId)
                      }}>
                      {t('report.action')}
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

function formatRelative(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime()
  const mins = Math.floor(diff / 60000)
  if (mins < 1) return t('time.just_now')
  if (mins < 60) return t('time.minutes_ago', { n: String(mins) })
  const hours = Math.floor(mins / 60)
  if (hours < 24) return t('time.hours_ago_short', { n: String(hours) })
  const days = Math.floor(hours / 24)
  return t('time.days_ago', { n: String(days) })
}
