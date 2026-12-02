import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import AdminPanel from './AdminPanel'
import * as api from '../../services/api'

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof api>()
  return {
    ...actual,
    listAdminUsers: vi.fn(),
    adminCompleteAttempt: vi.fn(),
    adminAbandonAttempt: vi.fn(),
    adminResetProgress: vi.fn(),
  }
})

const mocked = vi.mocked(api)

const USERS: api.AdminUserSummary[] = [
  {
    id: 'me',
    username: 'admin',
    created_at: '2026-12-01T00:00:00Z',
    is_admin: true,
    completed: 2,
    total_score: 180,
    active_attempt: {
      id: 'attempt-1',
      attempt_type: 'static_mission',
      environment: 'kubernetes',
      title: '터져버린 쇼핑몰',
      start_time: new Date().toISOString(),
    },
  },
  {
    id: 'other',
    username: 'player',
    created_at: '2026-12-01T00:00:00Z',
    is_admin: false,
    completed: 0,
    total_score: 0,
    active_attempt: null,
  },
]

beforeEach(() => {
  mocked.listAdminUsers.mockResolvedValue(USERS)
})

afterEach(() => {
  cleanup()
})

/** 사용자 카드. 이름은 확인 문구에도 나오므로 목록 안에서만 찾는다. */
const card = async (username: string) => {
  const list = await screen.findByRole('list')
  return within(list).getByText(username).closest('li')!
}

const renderPanel = (onChanged = vi.fn()) => {
  render(<AdminPanel token="t" currentUserId="me" onClose={vi.fn()} onChanged={onChanged} />)
  return onChanged
}

describe('어드민 패널', () => {
  it('진행 중 시도가 없는 사용자는 강제 완료·종료를 누를 수 없다', async () => {
    renderPanel()
    const player = await card('player')
    expect(within(player).getByRole('button', { name: '강제 완료' })).toHaveProperty('disabled', true)
    expect(within(player).getByRole('button', { name: '강제 종료' })).toHaveProperty('disabled', true)
    expect(within(player).getByRole('button', { name: '진행도 초기화' })).toHaveProperty('disabled', false)
  })

  it('확인을 거쳐 강제 완료하고, 자기 자신이면 화면 갱신을 알린다', async () => {
    const complete = mocked.adminCompleteAttempt.mockResolvedValue({ final_score: 90 } as never)
    const onChanged = renderPanel()

    const me = await card('admin')
    fireEvent.click(within(me).getByRole('button', { name: '강제 완료' }))
    // 확인 전에는 호출하지 않는다
    expect(complete).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '완료 처리' }))

    await waitFor(() => expect(complete).toHaveBeenCalledWith('t', 'me'))
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(true))
    expect(await screen.findByText(/완료 처리했습니다 \(90점\)/)).toBeTruthy()
  })

  it('다른 사용자 초기화는 자기 화면 갱신을 요구하지 않는다', async () => {
    mocked.adminResetProgress.mockResolvedValue({
      username: 'player', attempts_deleted: 3, scenarios_deleted: 1, active_attempt_closed: false,
    })
    const onChanged = renderPanel()

    const player = await card('player')
    fireEvent.click(within(player).getByRole('button', { name: '진행도 초기화' }))
    fireEvent.click(screen.getByRole('button', { name: '초기화' }))

    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(false))
    expect(await screen.findByText(/시도 3건, AI 시나리오 1건/)).toBeTruthy()
  })

  it('서버 거절 문구를 그대로 보여 준다', async () => {
    mocked.adminResetProgress.mockRejectedValue(new Error('되돌리지 못한 장애가 1건 남아 있어 초기화하지 않았습니다.'))
    const onChanged = renderPanel()

    const player = await card('player')
    fireEvent.click(within(player).getByRole('button', { name: '진행도 초기화' }))
    fireEvent.click(screen.getByRole('button', { name: '초기화' }))

    expect((await screen.findByRole('alert')).textContent).toContain('되돌리지 못한 장애')
    expect(onChanged).not.toHaveBeenCalled()
  })
})
