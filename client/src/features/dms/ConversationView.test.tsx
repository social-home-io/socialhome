import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act as flushAct } from 'preact/test-utils'

// Same ceilings as DmThreadPage.test.tsx — the cold render of the thread
// (fresh ``import()`` + mocked-API microtask chain) can be slow under the
// full parallel suite.
vi.setConfig({ testTimeout: 20_000 })
const RENDER_WAIT = 15_000

const apiGet = vi.fn()
const apiPost = vi.fn()
const route = vi.fn()

vi.mock('preact-iso', () => ({
  useRoute: () => ({ params: {}, path: '/' }),
  useLocation: () => ({ url: '/', route }),
}))

vi.mock('@/api', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
    patch: vi.fn().mockResolvedValue({}),
    put: vi.fn().mockResolvedValue({}),
    delete: vi.fn().mockResolvedValue(undefined),
    upload: vi.fn().mockResolvedValue({}),
  },
}))

const openPersonSpy = vi.hoisted(() => vi.fn())
vi.mock('@/components/PersonSheet', () => ({
  openPerson: (...args: unknown[]) => openPersonSpy(...args),
  PersonSheet: () => null,
}))

vi.mock('@/components/LocationMap', () => ({
  LocationMap: () => <div data-testid="map" />,
}))

vi.mock('@/ws', () => ({
  ws: { on: vi.fn(() => () => {}), send: vi.fn() },
}))

vi.mock('@/store/auth', () => ({
  currentUser: { value: { user_id: 'u-me', username: 'me', display_name: 'Me', is_admin: false, picture_url: null, bio: null, is_new_member: false } },
  token: { value: 't' },
  isAuthed: { value: true },
  setToken: vi.fn(),
  logout: vi.fn(),
}))

const convRow = (id: string, type: 'dm' | 'group_dm' = 'dm') => ({
  id, type, name: type === 'group_dm' ? `Group ${id}` : null,
  last_message_at: '2026-05-17T13:00:42+00:00',
  members: [{ user_id: 'u-bob', username: 'bob', display_name: 'Bob', picture_url: null }],
  member_count: type === 'group_dm' ? 3 : 2,
  managed_here: true, unread: 0, last_read_at: null,
  muted_until: null, notif_level: 'all',
})

const msgRow = (
  id: string, content: string, sender = 'u-bob', type = 'text',
) => ({
  id, sender_user_id: sender, content, type,
  media_url: null, file_name: null, mime_type: null,
  file_size_bytes: null, reply_to_id: null,
  reactions: [], deleted: false,
  created_at: '2026-05-17T13:00:42+00:00',
  edited_at: null,
})

const roster = [
  { user_id: 'u-me', username: 'me', display_name: 'Me', picture_url: null, is_self: true, is_online: true, is_idle: false, last_seen_at: null },
  { user_id: 'u-bob', username: 'bob', display_name: 'Bob', picture_url: null, is_self: false, is_online: false, is_idle: false, last_seen_at: null },
  { user_id: 'u-cat', username: 'cat', display_name: 'Cat', picture_url: null, is_self: false, is_online: false, is_idle: false, last_seen_at: null },
]

/** Two threads: ``conv-a`` (a 1:1 with Bob) and ``conv-b`` (a group),
 *  each with one message from Bob and one of the viewer's own. */
function wireApi(): void {
  apiGet.mockImplementation(async (url: string) => {
    if (url === '/api/conversations') {
      throw new Error('the thread must not fetch the whole inbox')
    }
    if (url === '/api/conversations/conv-a') return convRow('conv-a')
    if (url === '/api/conversations/conv-b') return convRow('conv-b', 'group_dm')
    for (const id of ['conv-a', 'conv-b']) {
      if (url.startsWith(`/api/conversations/${id}/messages`)) {
        return [
          msgRow(`${id}-mine`, `MINE-${id}`, 'u-me'),
          msgRow(`${id}-bob`, `BOB-${id}`),
          msgRow(`${id}-call`, JSON.stringify({ event: 'missed', call_type: 'audio' }), 'u-bob', 'call_event'),
        ]
      }
      if (url === `/api/conversations/${id}/members`) {
        return id === 'conv-a' ? roster.slice(0, 2) : roster
      }
    }
    return {}
  })
}

beforeEach(() => {
  vi.resetModules()
  apiGet.mockReset()
  apiPost.mockReset()
  apiPost.mockResolvedValue({})
  route.mockReset()
  wireApi()
})

afterEach(async () => {
  const { cleanup } = await import('@testing-library/preact')
  cleanup()
  document.body.className = ''
})

async function setup() {
  const tl = await import('@testing-library/preact')
  const { ConversationView } = await import('./ConversationView')
  const { pageTitle } = await import('@/store/pageTitle')
  return { ...tl, ConversationView, pageTitle }
}

const threadOf = (root: Element, id: string): HTMLElement =>
  root.querySelector<HTMLElement>(`[data-testid="${id}"] .sh-thread`)!

describe('ConversationView', () => {
  it('a failed message load shows an error with Try again, not an empty thread', async () => {
    // A rate-limited (429) or failed load used to blank the thread, which
    // read as "no messages". It now says so and offers a retry.
    let fail = true
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => {
      if (fail && url.startsWith('/api/conversations/conv-a/messages')) {
        throw new Error('API 429: Too many requests')
      }
      return wired(url)
    })
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container, queryByTestId, getByText } = render(
      <ConversationView conversationId="conv-a" />,
    )
    await waitFor(() => {
      expect(queryByTestId('thread-load-error')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    expect(queryByTestId('thread-load-error')!.getAttribute('role')).toBe('alert')
    expect(container.textContent ?? '').toContain("Couldn't load this conversation.")
    fail = false
    fireEvent.click(getByText('Try again'))
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    expect(queryByTestId('thread-load-error')).toBeNull()
  })

  it('a 1:1 peer with presence reads Offline; one whose presence never reaches us shows no status', async () => {
    // A person on a household we never paired with (an Ask-the-seller
    // thread) sends us no presence: "Offline" would be a guess.
    const { render, waitFor, ConversationView } = await setup()
    const { container, unmount } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-header-status-line')?.textContent)
        .toBe('Offline')
    }, { timeout: RENDER_WAIT })
    unmount()
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/api/conversations/conv-a/members') {
        return [roster[0], { ...roster[1], presence_shared: false }]
      }
      return wired(url)
    })
    const again = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(again.container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    await waitFor(() => {
      expect(apiGet.mock.calls.filter(c => c[0] === '/api/conversations/conv-a/members').length)
        .toBeGreaterThanOrEqual(2)
    })
    expect(again.container.querySelector('.sh-thread-header-status-line')).toBeNull()
    expect(again.container.querySelector('.sh-thread-header-dot')).toBeNull()
  })

  it('loads its metadata from GET /api/conversations/{id}, never the whole list', async () => {
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-b" />)
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-group-btn')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    const urls = apiGet.mock.calls.map(c => c[0])
    expect(urls).toContain('/api/conversations/conv-b')
    expect(urls).not.toContain('/api/conversations')
  })

  it('two instances never share reply or edit state', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container } = render(
      <div>
        <div data-testid="a"><ConversationView conversationId="conv-a" embedded /></div>
        <div data-testid="b"><ConversationView conversationId="conv-b" embedded /></div>
      </div>,
    )
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
      expect(container.textContent ?? '').toContain('BOB-conv-b')
    }, { timeout: RENDER_WAIT })
    const a = threadOf(container, 'a')
    const b = threadOf(container, 'b')

    // Reply to Bob in A → only A's composer shows the reply chip.
    fireEvent.click(
      a.querySelector('[data-msg-id="conv-a-bob"] .sh-message-reply-btn')!,
    )
    await waitFor(() => {
      expect(a.querySelector('.sh-composer-reply')).not.toBeNull()
    })
    expect(b.querySelector('.sh-composer-reply')).toBeNull()

    // Edit the viewer's own message in B → only B's bubble opens the box.
    fireEvent.click(
      b.querySelector('[data-msg-id="conv-b-mine"] .sh-message-edit-btn')!,
    )
    await waitFor(() => {
      expect(b.querySelector('.sh-message-edit')).not.toBeNull()
    })
    expect(a.querySelector('.sh-message-edit')).toBeNull()
    // …and A's reply target is untouched by B.
    expect(a.querySelector('.sh-composer-reply')).not.toBeNull()
    expect(b.querySelector('.sh-composer-reply')).toBeNull()
  })

  it('a replaced routed view unmounting late keeps the thread chrome class', async () => {
    // Preact 11 runs the old view's effect cleanup after paint, i.e. after
    // the view that replaced it added the class (thread → thread swap).
    const { render, waitFor, ConversationView } = await setup()
    const first = render(<ConversationView conversationId="conv-a" />)
    const second = render(<ConversationView conversationId="conv-b" />)
    await waitFor(() => {
      expect(second.container.textContent ?? '').toContain('BOB-conv-b')
    }, { timeout: RENDER_WAIT })
    flushAct(() => { first.unmount() })
    expect(document.body.classList.contains('sh-dm-thread-open')).toBe(true)
    flushAct(() => { second.unmount() })
    expect(document.body.classList.contains('sh-dm-thread-open')).toBe(false)
  })

  it('the routed (default) view carries the page chrome', async () => {
    const { render, waitFor, ConversationView, pageTitle } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    expect(container.querySelector('.sh-thread-back')).not.toBeNull()
    expect(document.body.classList.contains('sh-dm-thread-open')).toBe(true)
    expect(container.querySelector('textarea')?.getAttribute('data-shortcut')).toBe('composer')
    await waitFor(() => { expect(pageTitle.value).toBe('Bob') })
  })

  it('embedded hides the page chrome', async () => {
    const { render, waitFor, ConversationView, pageTitle } = await setup()
    pageTitle.value = 'Feed'
    const { container } = render(<ConversationView conversationId="conv-a" embedded />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    expect(container.querySelector('.sh-thread--embedded')).not.toBeNull()
    expect(container.querySelector('.sh-thread-back')).toBeNull()
    expect(document.body.classList.contains('sh-dm-thread-open')).toBe(false)
    expect(container.querySelector('textarea')?.hasAttribute('data-shortcut')).toBe(false)
    // The host page keeps its own TopBar title.
    expect(pageTitle.value).toBe('Feed')
    // The thread itself is all there.
    expect(container.querySelector('.sh-thread-header')).not.toBeNull()
    expect(container.querySelector('form.sh-composer')).not.toBeNull()
  })

  it('showHeader={false} drops the header but keeps the thread', async () => {
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(
      <ConversationView conversationId="conv-a" embedded showHeader={false} />,
    )
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    expect(container.querySelector('.sh-thread-header')).toBeNull()
    expect(container.querySelector('form.sh-composer')).not.toBeNull()
  })

  it('shows attach, group info and call controls by default', async () => {
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-b" embedded />)
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-group-btn')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    expect(container.querySelector('.sh-dm-attach-btn')).not.toBeNull()
    expect(container.querySelector('.sh-thread-call-buttons')).not.toBeNull()
    expect(container.querySelector('.sh-thread-history')).not.toBeNull()
    expect(container.querySelector('.sh-call-event button')).not.toBeNull()
  })

  it('capability flags hide attach, group info and call controls', async () => {
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(
      <ConversationView
        conversationId="conv-b"
        embedded
        allowAttachments={false}
        showGroupInfo={false}
        allowCalls={false}
      />,
    )
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-b')
    }, { timeout: RENDER_WAIT })
    // Let the metadata + roster land so the controls would have shown.
    await waitFor(() => {
      expect(container.querySelector('[aria-label="Mute notifications"]')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    expect(container.querySelector('.sh-dm-attach-btn')).toBeNull()
    expect(container.querySelector('input[type="file"]')).toBeNull()
    expect(container.querySelector('.sh-thread-group-btn')).toBeNull()
    expect(container.querySelector('.sh-thread-call-buttons')).toBeNull()
    expect(container.querySelector('.sh-thread-history')).toBeNull()
    // The missed-call row still reads, without a "Call back" button.
    expect(container.querySelector('.sh-call-event')).not.toBeNull()
    expect(container.querySelector('.sh-call-event button')).toBeNull()
  })

  it('switching conversationId resets the thread state and loads the new one', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container, rerender } = render(
      <ConversationView conversationId="conv-a" embedded />,
    )
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    fireEvent.click(
      container.querySelector('[data-msg-id="conv-a-bob"] .sh-message-reply-btn')!,
    )
    fireEvent.click(
      container.querySelector('[data-msg-id="conv-a-mine"] .sh-message-edit-btn')!,
    )
    await waitFor(() => {
      expect(container.querySelector('.sh-composer-reply')).not.toBeNull()
      expect(container.querySelector('.sh-message-edit')).not.toBeNull()
    })

    rerender(<ConversationView conversationId="conv-b" embedded />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-b')
    }, { timeout: RENDER_WAIT })
    expect(container.textContent ?? '').not.toContain('BOB-conv-a')
    expect(container.querySelector('.sh-composer-reply')).toBeNull()
    expect(container.querySelector('.sh-message-edit')).toBeNull()
    const urls = apiGet.mock.calls.map(c => c[0])
    expect(urls).toContain('/api/conversations/conv-b')
    expect(urls.some(u => typeof u === 'string'
      && u.startsWith('/api/conversations/conv-b/messages'))).toBe(true)
    // The new thread's metadata drives the header (a group here).
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-group-btn')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
  })

  it('embedded: leaving calls onLeave instead of routing to the chat list', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const onLeave = vi.fn()
    const { container, findByRole } = render(
      <ConversationView conversationId="conv-b" embedded onLeave={onLeave} />,
    )
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-group-btn')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    fireEvent.click(container.querySelector('.sh-thread-group-btn')!)
    await waitFor(() => {
      expect(document.querySelector('.sh-groupinfo-leave button')).not.toBeNull()
    })
    fireEvent.click(document.querySelector('.sh-groupinfo-leave button')!)
    // GroupInfoDialog asks to confirm before leaving.
    fireEvent.click(await findByRole('button', { name: 'Leave' }))
    await waitFor(() => { expect(onLeave).toHaveBeenCalled() }, { timeout: RENDER_WAIT })
    expect(route).not.toHaveBeenCalled()
  })
})

describe('ConversationView — reaction from the household dashboard', () => {
  it('counts a ✅ by the dashboard pseudo-author (no user row) without crashing', async () => {
    // A "Got it" tapped on the wall tablet reacts as ``household-dashboard``
    // — a reactor id no member list knows. The strip only counts.
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => {
      if (url.startsWith('/api/conversations/conv-a/messages')) {
        return [{
          ...msgRow('conv-a-bob', 'BOB-conv-a'),
          reactions: [
            { user_id: 'household-dashboard', emoji: '✅' },
            { user_id: 'u-bob', emoji: '✅' },
          ],
        }]
      }
      return wired(url)
    })
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.querySelector('.sh-reaction-chip')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    const chips = container.querySelectorAll('.sh-reaction-chip')
    expect(chips.length).toBe(1)
    expect(chips[0].textContent).toContain('✅')
    expect(chips[0].querySelector('.sh-reaction-chip__count')!.textContent).toBe('2')
    expect(chips[0].getAttribute('aria-pressed')).toBe('false')
  })
})

describe('ConversationView — voice note long-press', () => {
  // Dragging the voice note's seek bar (or tapping play / speed) must
  // stay with the player: a press there never arms long-press or
  // swipe-to-reply. The bail list used to name ``.sh-audio-bubble``, a
  // class nothing renders, so a hold on the player opened the sheet.
  function wireVoiceNote(): void {
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => {
      if (url.startsWith('/api/conversations/conv-a/messages')) {
        return [{
          ...msgRow('conv-a-voice', 'the transcript', 'u-bob', 'audio'),
          media_url: 'api/media/v.webm',
        }]
      }
      return wired(url)
    })
  }

  const hold = async (el: Element) => {
    const { fireEvent } = await import('@testing-library/preact')
    fireEvent.pointerDown(el, { pointerType: 'touch', clientX: 10, clientY: 10 })
    await new Promise((r) => setTimeout(r, 550))
  }

  it('a hold on the player keeps the context sheet closed', async () => {
    wireVoiceNote()
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.querySelector('.sh-message-audio__seek')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    await hold(container.querySelector('.sh-message-audio__seek')!)
    expect(document.querySelector('.sh-context-sheet')).toBeNull()
  })

  it('a hold on the transcript still opens it', async () => {
    wireVoiceNote()
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.querySelector('.sh-message-audio__transcript')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    await hold(container.querySelector('.sh-message-audio__transcript')!)
    await waitFor(() => {
      expect(document.querySelector('.sh-context-sheet')).not.toBeNull()
    })
  })
})

describe('ConversationView — dm.active ownership', () => {
  const activeCalls = (send: ReturnType<typeof vi.fn>) =>
    send.mock.calls.filter(c => c[0] === 'dm.active').map(c => c[1])

  it('the last view to open claims it; an earlier one unmounting leaves the claim alone', async () => {
    const { render, ConversationView } = await setup()
    const { ws } = await import('@/ws')
    const send = ws.send as unknown as ReturnType<typeof vi.fn>
    send.mockClear()
    const first = render(<ConversationView conversationId="conv-a" embedded />)
    const second = render(<ConversationView conversationId="conv-b" embedded />)
    expect(activeCalls(send).at(-1)).toEqual({ conversation_id: 'conv-b' })

    send.mockClear()
    flushAct(() => { first.unmount() })
    // conv-b is still on screen — the backend must keep suppressing it.
    expect(activeCalls(send)).toEqual([])

    flushAct(() => { second.unmount() })
    expect(activeCalls(send)).toEqual([{ conversation_id: null }])
  })

  it('the owner unmounting clears it', async () => {
    const { render, ConversationView } = await setup()
    const { ws } = await import('@/ws')
    const send = ws.send as unknown as ReturnType<typeof vi.fn>
    send.mockClear()
    const only = render(<ConversationView conversationId="conv-a" />)
    expect(activeCalls(send)).toEqual([{ conversation_id: 'conv-a' }])
    send.mockClear()
    flushAct(() => { only.unmount() })
    expect(activeCalls(send)).toEqual([{ conversation_id: null }])
  })
})

describe('ConversationView — composer emoji picker', () => {
  const pickerOpen = (root: Element) =>
    root.querySelector('.sh-composer-emoji-inline')?.getAttribute('aria-expanded') === 'true'

  it('does not pop back open when returning to a thread', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container, rerender } = render(
      <ConversationView conversationId="conv-a" embedded />,
    )
    await waitFor(() => {
      expect(container.querySelector('.sh-composer-emoji-inline')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    fireEvent.click(container.querySelector('.sh-composer-emoji-inline')!)
    await waitFor(() => { expect(pickerOpen(container)).toBe(true) })

    rerender(<ConversationView conversationId="conv-b" embedded />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-b')
    }, { timeout: RENDER_WAIT })
    rerender(<ConversationView conversationId="conv-a" embedded />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    expect(pickerOpen(container)).toBe(false)
  })

  it('does not pop back open after the view unmounts and remounts', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const first = render(<ConversationView conversationId="conv-a" embedded />)
    await waitFor(() => {
      expect(first.container.querySelector('.sh-composer-emoji-inline')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    fireEvent.click(first.container.querySelector('.sh-composer-emoji-inline')!)
    await waitFor(() => { expect(pickerOpen(first.container)).toBe(true) })
    flushAct(() => { first.unmount() })
    const second = render(<ConversationView conversationId="conv-a" embedded />)
    await waitFor(() => {
      expect(second.container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    expect(pickerOpen(second.container)).toBe(false)
  })
})

describe('ConversationView — picked emoji at the caret', () => {
  it('replaces the selection and gives focus and the caret back to the field', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" embedded />)
    await waitFor(() => {
      expect(container.querySelector('.sh-composer-emoji-inline')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    const ta = container.querySelector('textarea') as HTMLTextAreaElement
    fireEvent.input(ta, { target: { value: 'see you soon' } })
    ta.setSelectionRange(8, 12)
    fireEvent.click(container.querySelector('.sh-composer-emoji-inline')!)
    await waitFor(() => {
      expect(container.querySelector('.sh-reaction-frequent .sh-emoji-btn')).not.toBeNull()
    })
    fireEvent.click(container.querySelector('.sh-reaction-frequent .sh-emoji-btn')!)
    expect(ta.value).toBe('see you 👍')
    await waitFor(() => { expect(document.activeElement).toBe(ta) })
    expect(ta.selectionStart).toBe('see you 👍'.length)
  })
})

describe('ConversationView — embedded, after leaving', () => {
  it('without onLeave shows a neutral note instead of a dead thread', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container, findByRole } = render(
      <ConversationView conversationId="conv-b" embedded />,
    )
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-group-btn')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    fireEvent.click(container.querySelector('.sh-thread-group-btn')!)
    await waitFor(() => {
      expect(document.querySelector('.sh-groupinfo-leave button')).not.toBeNull()
    })
    fireEvent.click(document.querySelector('.sh-groupinfo-leave button')!)
    fireEvent.click(await findByRole('button', { name: 'Leave' }))
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('You’re no longer in this conversation.')
    }, { timeout: RENDER_WAIT })
    expect(container.querySelector('form.sh-composer')).toBeNull()
    expect(container.querySelector('[data-msg-id]')).toBeNull()
    expect(route).not.toHaveBeenCalled()
  })
})

describe('ConversationView — older history across a switch', () => {
  it('an older-history page in flight when conversationId switches never lands in the new thread', async () => {
    const fullPage = (id: string) => Array.from({ length: 25 }).map(
      (_, i) => msgRow(`${id}-${24 - i}`, `${id} body ${24 - i}`),
    )
    let releaseOlderA: (rows: unknown[]) => void = () => {}
    const slowOlderA = new Promise<unknown[]>(res => { releaseOlderA = res })
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/api/conversations/conv-a') return convRow('conv-a')
      if (url === '/api/conversations/conv-b') return convRow('conv-b')
      if (url.startsWith('/api/conversations/conv-a/messages')) {
        return url.includes('before=') ? slowOlderA : fullPage('THREAD-A')
      }
      if (url.startsWith('/api/conversations/conv-b/messages')) {
        return url.includes('before=') ? [] : [msgRow('msg-b', 'THREAD-B only')]
      }
      if (url.endsWith('/members')) return roster.slice(0, 2)
      return {}
    })
    const { render, waitFor, ConversationView } = await setup()
    const { container, rerender } = render(
      <ConversationView conversationId="conv-a" embedded />,
    )
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('THREAD-A body 0')
    }, { timeout: RENDER_WAIT })
    // jsdom does no layout, so the container reads as "at the top" and
    // a scroll event arms ``loadOlder``.
    container.querySelector('.sh-messages')!.dispatchEvent(new Event('scroll'))
    await waitFor(() => {
      expect(apiGet.mock.calls.some(([u]) => typeof u === 'string'
        && u.startsWith('/api/conversations/conv-a/messages?before='))).toBe(true)
    }, { timeout: RENDER_WAIT })

    rerender(<ConversationView conversationId="conv-b" embedded />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('THREAD-B only')
    }, { timeout: RENDER_WAIT })
    releaseOlderA([msgRow('msg-a-old', 'THREAD-A-OLDER from the thread we left')])
    await new Promise(r => setTimeout(r, 50))
    expect(container.textContent ?? '').toContain('THREAD-B only')
    expect(container.textContent ?? '').not.toContain('THREAD-A')
    expect(container.querySelectorAll('[data-msg-id]').length).toBe(1)
    expect(container.querySelector('.sh-dm-load-older')).toBeNull()
  })
})

describe('ConversationView — host-given meta (system chats)', () => {
  /** The household chat: ``GET /api/conversations/{id}`` 404s for it,
   *  the rest of the per-conversation routes answer. */
  function wireSystemChat(): void {
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/api/conversations/sys-h') {
        throw Object.assign(new Error('not found'), { status: 404 })
      }
      if (url.startsWith('/api/conversations/sys-h/messages')) {
        return [msgRow('sys-bob', 'HELLO-HOUSEHOLD')]
      }
      if (url === '/api/conversations/sys-h/members') return roster
      return {}
    })
  }
  const META = {
    type: 'group_dm', name: null, managed_here: false,
    muted_until: null, notif_level: 'mentions' as const, unread: 1,
  }

  it('never fetches the conversation row and renders from meta', async () => {
    wireSystemChat()
    const { render, waitFor, ConversationView } = await setup()
    const { container, getByText } = render(
      <ConversationView conversationId="sys-h" embedded meta={META} />,
    )
    await waitFor(() => expect(getByText('HELLO-HOUSEHOLD')).toBeTruthy(),
      { timeout: RENDER_WAIT })
    // A group thread from meta: the sender's name shows, and the header
    // bell reflects the meta's level.
    await waitFor(() => expect(getByText('Bob')).toBeTruthy())
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-mute-btn--mentions')).not.toBeNull()
    })
    const urls = apiGet.mock.calls.map(c => c[0])
    expect(urls).not.toContain('/api/conversations/sys-h')
    expect(urls).toContain('/api/conversations/sys-h/members')
  })

  it('meta unread + last_read_at anchor the "New messages" divider', async () => {
    apiGet.mockImplementation(async (url: string) => {
      if (url.startsWith('/api/conversations/sys-h/messages')) {
        // Newest first, as the route answers.
        return [
          { ...msgRow('new-2', 'NEW-TWO'), created_at: '2026-10-08T12:05:00+00:00' },
          { ...msgRow('new-1', 'NEW-ONE'), created_at: '2026-10-08T12:04:00+00:00' },
          { ...msgRow('old-1', 'OLD-ONE'), created_at: '2026-10-08T11:00:00+00:00' },
        ]
      }
      if (url === '/api/conversations/sys-h/members') return roster
      return {}
    })
    // jsdom has no layout: the entry scroll just needs the method.
    Element.prototype.scrollIntoView = vi.fn()
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(
      <ConversationView conversationId="sys-h" embedded
        meta={{ ...META, unread: 2, last_read_at: '2026-10-08 12:00:00' }} />,
    )
    // A text message is the first unread: the divider follows its row
    // in DOM order (= sits visually above it in the column-reverse list).
    await waitFor(() => {
      const divider = container.querySelector('.sh-dm-unread-divider')
      expect(divider).not.toBeNull()
      expect(divider!.previousElementSibling?.getAttribute('data-msg-id')).toBe('new-1')
    }, { timeout: RENDER_WAIT })
    // Deferred read: nothing is marked read until the user scrolls past.
    expect(apiPost).not.toHaveBeenCalledWith('/api/conversations/sys-h/read')
  })

  it('follows a later meta change without refetching', async () => {
    wireSystemChat()
    const { render, waitFor, ConversationView } = await setup()
    const { container, rerender } = render(
      <ConversationView conversationId="sys-h" embedded meta={META} />,
    )
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-mute-btn--mentions')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    rerender(
      <ConversationView conversationId="sys-h" embedded
        meta={{ ...META, muted_until: '9999-12-31T23:59:59+00:00' }} />,
    )
    await waitFor(() => {
      expect(container.querySelector('.sh-thread-mute-btn--muted')).not.toBeNull()
    })
    expect(apiGet.mock.calls.map(c => c[0])).not.toContain('/api/conversations/sys-h')
  })
})

describe('markThreadRead — read receipts', () => {
  it('always posts the watermark; receipts off asks for no receipt', async () => {
    const { markThreadRead } = await import('./ConversationView')
    const { readReceiptsEnabled } = await import('@/components/ReadReceipts')
    readReceiptsEnabled.value = true
    markThreadRead('conv-a')
    expect(apiPost).toHaveBeenLastCalledWith('/api/conversations/conv-a/read')
    readReceiptsEnabled.value = false
    try {
      markThreadRead('conv-r')
      expect(apiPost).toHaveBeenLastCalledWith(
        '/api/conversations/conv-r/read', { receipt: false },
      )
      // A failed post stays silent.
      apiPost.mockRejectedValueOnce(new Error('offline'))
      markThreadRead('conv-s')
      await new Promise(res => setTimeout(res, 0))
    } finally {
      readReceiptsEnabled.value = true
    }
  })

  it('posts at most once per 2 s per thread, with one trailing post for a burst', async () => {
    vi.useFakeTimers()
    try {
      const { markThreadRead, READ_MIN_GAP_MS } = await import('./ConversationView')
      expect(READ_MIN_GAP_MS).toBe(2_000)
      const reads = () => apiPost.mock.calls.filter(c => c[0] === '/api/conversations/conv-t/read').length
      // A busy chat: a message every 200 ms for 3 s, each marking read.
      for (let i = 0; i < 15; i++) {
        markThreadRead('conv-t')
        vi.advanceTimersByTime(200)
      }
      // The first right away, one at 2 s; the burst's last one trails.
      expect(reads()).toBe(2)
      vi.advanceTimersByTime(2_000)
      expect(reads()).toBe(3)
      vi.advanceTimersByTime(10_000)
      expect(reads()).toBe(3)
      // Another thread has its own budget.
      markThreadRead('conv-u')
      expect(apiPost).toHaveBeenLastCalledWith('/api/conversations/conv-u/read')
    } finally {
      vi.useRealTimers()
    }
  })

  it('flushThreadRead sends a pending trailing read now (leaving the thread)', async () => {
    vi.useFakeTimers()
    try {
      const { markThreadRead, flushThreadRead } = await import('./ConversationView')
      const reads = () => apiPost.mock.calls.filter(c => c[0] === '/api/conversations/conv-f/read').length
      markThreadRead('conv-f')
      markThreadRead('conv-f')
      expect(reads()).toBe(1)
      flushThreadRead('conv-f')
      expect(reads()).toBe(2)
      vi.advanceTimersByTime(10_000)
      expect(reads()).toBe(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('zeroes the thread\'s unread count in the Chats badge right away', async () => {
    const { markThreadRead } = await import('./ConversationView')
    const dms = await import('@/store/dms')
    dms.applyConversationRows([
      { id: 'conv-z', unread: 4, muted_until: null },
      { id: 'conv-y', unread: 1, muted_until: null },
    ])
    expect(dms.dmUnreadTotal.value).toBe(5)
    markThreadRead('conv-z')
    expect(dms.dmUnreadTotal.value).toBe(1)
  })
})

describe('ConversationView — delivery acks', () => {
  type Frame = { data: Record<string, unknown> }
  async function dmMessageHandler(): Promise<(e: Frame) => void> {
    const { ws } = await import('@/ws')
    const calls = (ws.on as unknown as { mock: { calls: [string, (e: Frame) => void][] } }).mock.calls
    const hit = [...calls].reverse().find(c => c[0] === 'dm.message')
    if (!hit) throw new Error('no dm.message handler')
    return hit[1]
  }
  const delivered = () => apiPost.mock.calls.filter(c => String(c[0]).endsWith('/delivered'))

  it('a 1:1 DM acks delivery of an incoming message', async () => {
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => expect(container.textContent ?? '').toContain('BOB-conv-a'),
      { timeout: RENDER_WAIT })
    const on = await dmMessageHandler()
    on({ data: { conversation_id: 'conv-a', message: msgRow('new-1', 'HI') } })
    expect(delivered().map(c => c[0])).toEqual([
      '/api/conversations/conv-a/messages/new-1/delivered',
    ])
  })

  it('a space or household chat never acks delivery per message', async () => {
    apiGet.mockImplementation(async (url: string) => {
      if (url.startsWith('/api/conversations/sys-h/messages')) return [msgRow('sys-bob', 'HELLO')]
      if (url === '/api/conversations/sys-h/members') return roster
      return {}
    })
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(
      <ConversationView conversationId="sys-h" embedded meta={{
        type: 'group_dm', name: null, managed_here: false,
        muted_until: null, notif_level: 'all',
      }} />,
    )
    await waitFor(() => expect(container.textContent ?? '').toContain('HELLO'),
      { timeout: RENDER_WAIT })
    const on = await dmMessageHandler()
    for (let i = 0; i < 5; i++) {
      on({ data: {
        conversation_id: 'sys-h', system_scope: 'space', space_id: 's1',
        message: msgRow(`m-${i}`, `MSG-${i}`),
      } })
    }
    await waitFor(() => expect(container.textContent ?? '').toContain('MSG-4'))
    expect(delivered()).toEqual([])
  })
})

describe('ConversationView — typing on a phone', () => {
  it('composerHeightCap keeps most of a short visible area for the conversation', async () => {
    const { composerHeightCap } = await import('./ConversationView')
    // Roomy screens (desktop, phone without keyboard): the 160 px cap.
    expect(composerHeightCap(720)).toBe(160)
    expect(composerHeightCap(844)).toBe(160)
    // 390×844 with the keyboard up (~508 px visible): 30 %.
    expect(composerHeightCap(508)).toBe(152)
    // 360×640 with the keyboard up (~304 px visible).
    expect(composerHeightCap(304)).toBe(91)
    // Never below ~3 lines.
    expect(composerHeightCap(150)).toBe(72)
  })

  it('tapping Send keeps focus in the composer so the keyboard stays up', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    apiPost.mockResolvedValue({ id: 'srv-1' })
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    const ta = container.querySelector('textarea') as HTMLTextAreaElement
    ta.focus()
    ta.value = 'hello'
    fireEvent.input(ta)
    const send = await waitFor(() => {
      const b = container.querySelector<HTMLButtonElement>('form.sh-composer button[type=submit]')
      expect(b).not.toBeNull()
      return b!
    })
    // The pointer-down default (moving focus to the button) is cancelled.
    const down = new MouseEvent('mousedown', { bubbles: true, cancelable: true })
    send.dispatchEvent(down)
    expect(down.defaultPrevented).toBe(true)
    fireEvent.click(send)
    await waitFor(() => { expect(apiPost).toHaveBeenCalled() })
    expect(document.activeElement).toBe(ta)
  })

  it('a conversation she may not send into reads, with the reason in place of the composer', async () => {
    // ``can_send: false`` on the row (a 1:1 from before protection with a
    // household not allowed to see her): history stays, nothing to type.
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => (url === '/api/conversations/conv-a'
      ? { ...convRow('conv-a'), can_send: false, send_refused: 'DM_NEEDS_GUARDIAN' }
      : wired(url)))
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
      expect(container.querySelector('.sh-composer-readonly')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    const note = container.querySelector('.sh-composer-readonly')!
    expect(note.getAttribute('role')).toBe('note')
    expect(note.textContent).toBe("This household can't see you. A grown-up decides who can.")
    expect(container.querySelector('form.sh-composer')).toBeNull()
    expect(container.querySelector('textarea')).toBeNull()
    // Calls are refused by the same rule: no call button.
    expect(container.querySelector('.sh-thread-call-buttons')).toBeNull()
  })

  it('a guardian-block refusal (DM_NOT_ALLOWED) reads the same way, in its own words', async () => {
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => (url === '/api/conversations/conv-b'
      ? { ...convRow('conv-b', 'group_dm'), can_send: false, send_refused: 'DM_NOT_ALLOWED' }
      : wired(url)))
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-b" />)
    await waitFor(() => {
      expect(container.querySelector('.sh-composer-readonly')?.textContent)
        .toBe("You can't message this person.")
    }, { timeout: RENDER_WAIT })
  })

  it('a refused composer comes back once she is allowed: on a protection change, or back on the page', async () => {
    let allowed = false
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => (url === '/api/conversations/conv-a' && !allowed
      ? { ...convRow('conv-a'), can_send: false, send_refused: 'DM_NEEDS_GUARDIAN' }
      : wired(url)))
    const { render, waitFor, ConversationView } = await setup()
    const { ws } = await import('@/ws')
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.querySelector('.sh-composer-readonly')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    // An admin allowed her there: no frame reaches her, so coming back to
    // the tab (focus / visibilitychange) re-reads the row.
    allowed = true
    window.dispatchEvent(new Event('focus'))
    await waitFor(() => {
      expect(container.querySelector('form.sh-composer')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    // A protection change (``me.protection_changed``) re-reads it too.
    allowed = false
    const calls = vi.mocked(ws.on).mock.calls.filter(c => c[0] === 'me.protection_changed')
    expect(calls.length).toBeGreaterThan(0)
    for (const c of calls) (c[1] as (e: unknown) => void)({ type: 'me.protection_changed', data: {} })
    await waitFor(() => {
      expect(container.querySelector('.sh-composer-readonly')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    allowed = true
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
    await waitFor(() => {
      expect(container.querySelector('form.sh-composer')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
  })

  it('a row that may send (or an older server without can_send) keeps the composer', async () => {
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.querySelector('form.sh-composer')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    expect(container.querySelector('.sh-composer-readonly')).toBeNull()
  })

  it('a send refused by the DM rule re-reads the row, so the composer gives way', async () => {
    let refusedNow = false
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => (url === '/api/conversations/conv-a' && refusedNow
      ? { ...convRow('conv-a'), can_send: false, send_refused: 'DM_NEEDS_GUARDIAN' }
      : wired(url)))
    apiPost.mockImplementation(async () => {
      refusedNow = true
      throw Object.assign(new Error('refused'), { code: 'DM_NEEDS_GUARDIAN', status: 403 })
    })
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    const ta = container.querySelector('textarea') as HTMLTextAreaElement
    ta.value = 'hello'
    fireEvent.input(ta)
    fireEvent.click(container.querySelector('form.sh-composer button[type=submit]')!)
    await waitFor(() => {
      expect(container.querySelector('.sh-composer-readonly')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
  })

  it('a send the DM rule refuses says what helps, never "try again"', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const refused = Object.assign(
      new Error("This household can't see you. A grown-up decides who can."),
      { code: 'DM_NEEDS_GUARDIAN', status: 403 },
    )
    apiPost.mockRejectedValue(refused)
    const { container } = render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-a')
    }, { timeout: RENDER_WAIT })
    const ta = container.querySelector('textarea') as HTMLTextAreaElement
    ta.value = 'hello'
    fireEvent.input(ta)
    fireEvent.click(container.querySelector('form.sh-composer button[type=submit]')!)
    const failed = await waitFor(() => {
      const el = container.querySelector<HTMLElement>('.sh-message-send-failed')
      expect(el).not.toBeNull()
      return el!
    })
    expect(failed.getAttribute('aria-label')).toBe(
      "This household can't see you. A grown-up decides who can.",
    )
    const { toasts } = await import('@/components/Toast')
    expect(toasts.value.map(x => x.message)).toContain(
      "This household can't see you. A grown-up decides who can.",
    )
  })
})

describe('ConversationView — people open the person sheet', () => {
  beforeEach(() => { openPersonSpy.mockReset() })

  it('a group chat sender name opens their sheet with the roster hint', async () => {
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-b" />)
    await waitFor(() => {
      expect(container.querySelector('[data-testid="message-sender"]')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    const sender = container.querySelector<HTMLButtonElement>('[data-testid="message-sender"]')!
    expect(sender.tagName).toBe('BUTTON')
    expect(sender.textContent).toBe('Bob')
    fireEvent.click(sender)
    expect(openPersonSpy).toHaveBeenCalledWith('u-bob', {
      person: {
        display_name: 'Bob', is_local: true, username: 'bob',
        is_online: false, is_idle: false,
      },
    })
  })

  it('a sender who left the group is plain text — nobody to open', async () => {
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => (
      url === '/api/conversations/conv-b/members'
        ? roster.filter(r => r.user_id !== 'u-bob')
        : wired(url)
    ))
    const { render, waitFor, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-b" />)
    await waitFor(() => {
      expect(container.textContent ?? '').toContain('BOB-conv-b')
    }, { timeout: RENDER_WAIT })
    await waitFor(() => {
      expect(container.querySelector('[data-msg-id="conv-b-bob"] strong')).not.toBeNull()
    })
    expect(container.querySelector('[data-testid="message-sender"]')).toBeNull()
  })

  it('an @mention in a bubble is a button that opens that member', async () => {
    const wired = apiGet.getMockImplementation()!
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/api/conversations/conv-b/members') {
        return roster.map(r => ({ ...r, mention: r.username }))
      }
      if (url.startsWith('/api/conversations/conv-b/messages')) {
        return [msgRow('conv-b-m', 'ask @cat about it')]
      }
      return wired(url)
    })
    const { render, waitFor, fireEvent, ConversationView } = await setup()
    const { container } = render(<ConversationView conversationId="conv-b" />)
    await waitFor(() => {
      expect(container.querySelector('button[data-mention="cat"]')).not.toBeNull()
    }, { timeout: RENDER_WAIT })
    fireEvent.click(container.querySelector('button[data-mention="cat"]')!)
    expect(openPersonSpy).toHaveBeenCalledWith('u-cat', {
      person: expect.objectContaining({ display_name: 'Cat', username: 'cat', is_local: true }),
    })
  })

  it('a 1:1 thread names its peer in the TopBar as a person link', async () => {
    const { render, waitFor, ConversationView } = await setup()
    const { pageTitleAvatar } = await import('@/store/pageTitle')
    render(<ConversationView conversationId="conv-a" />)
    await waitFor(() => {
      expect(pageTitleAvatar.value?.personId).toBe('u-bob')
    }, { timeout: RENDER_WAIT })
    expect(pageTitleAvatar.value?.personHint).toEqual(expect.objectContaining({
      display_name: 'Bob', username: 'bob', is_local: true,
    }))
  })

  it('a group thread sets no person on the TopBar', async () => {
    const { render, waitFor, ConversationView, pageTitle } = await setup()
    const { pageTitleAvatar } = await import('@/store/pageTitle')
    render(<ConversationView conversationId="conv-b" />)
    await waitFor(() => { expect(pageTitle.value).toBe('Group conv-b') }, { timeout: RENDER_WAIT })
    expect(pageTitleAvatar.value).toBeNull()
  })
})
