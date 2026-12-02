import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, fireEvent, waitFor } from '@testing-library/preact'

const get = vi.fn()
const post = vi.fn()
const patch = vi.fn()
const del = vi.fn()
const put = vi.fn()

vi.mock('@/api', () => ({
  api: {
    get: (...a: unknown[]) => get(...a),
    post: (...a: unknown[]) => post(...a),
    patch: (...a: unknown[]) => patch(...a),
    delete: (...a: unknown[]) => del(...a),
    put: (...a: unknown[]) => put(...a),
  },
}))
vi.mock('@/store/auth', () => ({ currentUser: { value: { user_id: 'u-me' } } }))

const openPersonSpy = vi.hoisted(() => vi.fn())
vi.mock('@/components/PersonSheet', () => ({
  openPerson: (...args: unknown[]) => openPersonSpy(...args),
}))

const MEMBERS = [
  { user_id: 'u-me', username: 'me', display_name: 'Me', picture_url: null, is_self: true, instance_id: null },
  { user_id: 'u-ana', username: 'ana', display_name: 'Ana', picture_url: null, is_self: false, instance_id: null },
  {
    user_id: 'u-bro', username: 'bob', display_name: 'Bob', picture_url: null, is_self: false,
    instance_id: 'inst-b', household_name: "Brother's house",
  },
  {
    user_id: 'u-cid', username: 'cid', display_name: 'Cid', picture_url: null, is_self: false,
    instance_id: 'inst-c', household_name: null,
  },
]

const FRIENDS = {
  instance: {
    instance_id: 'me-inst',
    display_name: 'Home',
    members: [
      { user_id: 'u-me', username: 'me', display_name: 'Me', picture_url: null },
      { user_id: 'u-ana', username: 'ana', display_name: 'Ana', picture_url: null },
      { user_id: 'u-lu', username: 'lu', display_name: 'Lu', picture_url: null },
    ],
  },
  households: [
    {
      instance_id: 'inst-g', display_name: "Gran's house", supports_group_dm: false,
      members: [{ user_id: 'u-gran', remote_username: 'gran', display_name: 'Gran', picture_url: null }],
    },
    {
      instance_id: 'inst-b', display_name: "Brother's house", supports_group_dm: true,
      members: [
        { user_id: 'u-bro', remote_username: 'bob', display_name: 'Bob', picture_url: null },
        { user_id: 'u-kim', remote_username: 'kim', display_name: 'Kim', picture_url: null },
      ],
    },
  ],
}

async function mount(props: {
  managedHere: boolean; name?: string | null; mutedUntil?: string | null
}) {
  const { GroupInfoDialog } = await import('./GroupInfoDialog')
  const onChanged = vi.fn()
  const onLeft = vi.fn()
  const onMuteChange = vi.fn()
  const view = render(
    <GroupInfoDialog
      open
      convId="g1"
      name={props.name ?? 'Crew'}
      managedHere={props.managedHere}
      mutedUntil={props.mutedUntil ?? null}
      onMuteChange={onMuteChange}
      members={MEMBERS}
      onClose={() => {}}
      onChanged={onChanged}
      onLeft={onLeft}
    />,
  )
  return { ...view, onChanged, onLeft, onMuteChange }
}

beforeEach(() => {
  get.mockReset(); post.mockReset(); patch.mockReset(); del.mockReset()
  post.mockResolvedValue({ ok: true })
  patch.mockResolvedValue({ ok: true })
  del.mockResolvedValue({ ok: true })
  put.mockReset()
  get.mockResolvedValue(FRIENDS)
})

describe('GroupInfoDialog', () => {
  it('lists every member with their household', async () => {
    const { container } = await mount({ managedHere: true })
    const text = container.ownerDocument.body.textContent ?? ''
    expect(text).toContain('4 people')
    expect(text).toContain('Me (you)')
    expect(text).toContain("at Brother's house")
    expect(text).toContain('at another household')
    expect(text).toContain('Home')
  })

  it('on another household’s group: no rename / add / remove, only leave', async () => {
    const { queryByText, queryByLabelText, getByText } = await mount({ managedHere: false })
    expect(getByText(/Only people in the household that started this group/)).toBeTruthy()
    expect(queryByText('Add people')).toBeNull()
    expect(queryByLabelText(/Remove Ana/)).toBeNull()
    expect(getByText('Leave group')).toBeTruthy()
  })

  it('adds a local and a remote person; a too-old household is greyed with the reason', async () => {
    const { getByText, findByText, onChanged } = await mount({ managedHere: true })
    fireEvent.click(getByText('Add people'))
    await findByText('Kim')
    // People already in the group are not offered again.
    const body = document.body.textContent ?? ''
    expect(body.match(/Ana/g)?.length).toBe(1)
    const gran = (await findByText('Gran')).closest('button') as HTMLButtonElement
    expect(gran.disabled).toBe(true)
    expect(gran.textContent).toContain("Gran's house needs a Social Home update")
    fireEvent.click((await findByText('Lu')).closest('button') as HTMLElement)
    fireEvent.click((await findByText('Kim')).closest('button') as HTMLElement)
    fireEvent.click(getByText('Add (2)'))
    await waitFor(() => expect(post).toHaveBeenCalled())
    expect(post).toHaveBeenCalledWith('/api/conversations/g1/members', {
      usernames: ['lu'],
      user_ids: ['u-kim'],
    })
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
  })

  it("a person she can't message is greyed with the server's reason, never added", async () => {
    get.mockResolvedValue({
      ...FRIENDS,
      households: [
        FRIENDS.households[1],
        {
          instance_id: 'inst-o', display_name: 'The Okafors', supports_group_dm: true,
          members: [{
            user_id: 'u-ada', remote_username: 'ada', display_name: 'Ada', picture_url: null,
            can_message: false, message_refused: 'DM_NEEDS_GUARDIAN',
          }],
        },
      ],
    })
    const { getByText, findByText } = await mount({ managedHere: true })
    fireEvent.click(getByText('Add people'))
    const ada = (await findByText('Ada')).closest('button') as HTMLButtonElement
    expect(ada.disabled).toBe(true)
    expect(ada.textContent).toContain("This household can't see you. A grown-up decides who can.")
    const kim = (await findByText('Kim')).closest('button') as HTMLButtonElement
    expect(kim.disabled).toBe(false)
  })

  it('shows a way forward when people can’t be loaded', async () => {
    get.mockRejectedValue(new Error('offline'))
    const { getByText, findByRole } = await mount({ managedHere: true })
    fireEvent.click(getByText('Add people'))
    expect((await findByRole('alert')).textContent).toContain('try again')
  })

  it('removes a member only after confirming', async () => {
    const { getByLabelText, findByText } = await mount({ managedHere: true })
    fireEvent.click(getByLabelText('Remove Bob from the group'))
    expect(del).not.toHaveBeenCalled()
    await findByText('Remove from group?')
    const confirm = [...document.querySelectorAll('button')].find(
      b => b.textContent === 'Remove' && !b.getAttribute('aria-label'),
    ) as HTMLButtonElement
    fireEvent.click(confirm)
    await waitFor(() => expect(del).toHaveBeenCalledWith('/api/conversations/g1/members/u-bro'))
  })

  it('renames the group', async () => {
    const { container, getByText } = await mount({ managedHere: true })
    const input = container.ownerDocument.querySelector('.sh-groupinfo-name input') as HTMLInputElement
    fireEvent.input(input, { target: { value: '  Lunch  ' } })
    fireEvent.click(getByText('Save'))
    await waitFor(() => expect(patch).toHaveBeenCalledWith('/api/conversations/g1', { name: 'Lunch' }))
  })

  it('leaving asks first, then leaves', async () => {
    const { getByText, findByText, onLeft } = await mount({ managedHere: false })
    fireEvent.click(getByText('Leave group'))
    await findByText('Leave this group?')
    fireEvent.click(getByText('Leave'))
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/conversations/g1/leave'))
    await waitFor(() => expect(onLeft).toHaveBeenCalled())
  })

  it('mutes the group for a chosen length from the Notifications section', async () => {
    put.mockResolvedValue({ muted_until: '2026-09-29T18:00:00+00:00' })
    const { getByText, getByRole, onMuteChange } = await mount({ managedHere: false })
    expect(getByRole('heading', { name: 'Notifications' })).toBeTruthy()
    fireEvent.click(getByRole('radio', { name: /^Nothing/ }))
    fireEvent.click(getByText('8 hours'))
    await waitFor(() => expect(onMuteChange).toHaveBeenCalledWith('2026-09-29T18:00:00+00:00'))
    expect(put).toHaveBeenCalledWith('/api/conversations/g1/mute', { duration: '8h' })
  })

  it('a muted group says until when, and unmutes in one click', async () => {
    const { getByText, queryByText, onMuteChange } = await mount({
      managedHere: true, mutedUntil: '9999-12-31T23:59:59+00:00',
    })
    expect(getByText(/Quiet until you turn it back on/)).toBeTruthy()
    expect(queryByText('1 hour')).toBeNull()
    fireEvent.click(getByText('Undo'))
    await waitFor(() => expect(onMuteChange).toHaveBeenCalledWith(null))
    expect(del).toHaveBeenCalledWith('/api/conversations/g1/mute')
  })
})

describe('GroupInfoDialog — members open the person sheet', () => {
  it('closes group info, then opens the member with the roster hint', async () => {
    openPersonSpy.mockReset()
    const order: string[] = []
    const onClose = vi.fn(() => { order.push('close') })
    openPersonSpy.mockImplementation(() => { order.push('open') })
    const { GroupInfoDialog } = await import('./GroupInfoDialog')
    const view = render(
      <GroupInfoDialog open convId="g1" name="Crew" managedHere={false}
        mutedUntil={null} onMuteChange={vi.fn()} members={MEMBERS}
        onClose={onClose} onChanged={vi.fn()} onLeft={vi.fn()} />,
    )
    const people = view.getAllByTestId('groupinfo-person')
    expect(people).toHaveLength(MEMBERS.length)
    const bob = people.find(b => b.getAttribute('data-person-id') === 'u-bro')!
    fireEvent.click(bob)
    expect(order).toEqual(['close', 'open'])
    expect(openPersonSpy).toHaveBeenCalledWith('u-bro', {
      person: {
        display_name: 'Bob',
        household: { instance_id: 'inst-b', display_name: "Brother's house", is_own: false },
      },
    })
    const ana = people.find(b => b.getAttribute('data-person-id') === 'u-ana')!
    fireEvent.click(ana)
    expect(openPersonSpy).toHaveBeenLastCalledWith('u-ana', {
      person: { display_name: 'Ana', is_local: true, username: 'ana' },
    })
  })
})
