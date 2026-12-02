import React, { useCallback, useEffect, useState } from 'react'
import ConfirmModal from '../Feedback/ConfirmModal'
import {
  adminAbandonAttempt,
  adminCompleteAttempt,
  adminResetProgress,
  AdminUserSummary,
  listAdminUsers,
} from '../../services/api'
import { getEnvironmentMeta } from '../../config/environments'
import '../Profile/Profile.css'
import './Admin.css'

interface AdminPanelProps {
  token: string
  /** 지금 로그인한 어드민. 자기 자신을 조작했을 때 App 이 화면을 다시 읽게 알린다. */
  currentUserId: string
  onClose: () => void
  /** 조작이 끝났다. targetIsSelf 면 미션 화면·프로필을 다시 읽어야 한다. */
  onChanged: (targetIsSelf: boolean) => void
}

type AdminAction = 'complete' | 'abandon' | 'reset'

interface PendingAction {
  kind: AdminAction
  user: AdminUserSummary
}

const ACTION_COPY: Record<AdminAction, { title: string; label: string; danger: boolean; message: (u: AdminUserSummary) => string }> = {
  complete: {
    title: '진행 중 시도 강제 완료',
    label: '완료 처리',
    danger: false,
    message: (u) =>
      `${u.username} 의 진행 중 시도를 검증 없이 완료합니다.\n\n`
      + '점수는 정상 완료와 같은 식으로 계산하고, 주입된 장애는 되돌립니다. 기록에는 강제 완료로 남습니다.',
  },
  abandon: {
    title: '진행 중 시도 강제 종료',
    label: '종료',
    danger: true,
    message: (u) => `${u.username} 의 진행 중 시도를 포기 처리하고 주입된 장애를 되돌립니다. 점수는 0점입니다.`,
  },
  reset: {
    title: '진행도 초기화',
    label: '초기화',
    danger: true,
    message: (u) =>
      `${u.username} 의 모든 시도·AI 시나리오·튜터 대화를 지웁니다. 계정은 남습니다.\n\n`
      + '되돌릴 수 없습니다. 진행 중인 시도가 있으면 먼저 종료합니다.',
  },
}

const formatElapsed = (start: string) => {
  const minutes = Math.max(0, Math.floor((Date.now() - new Date(start).getTime()) / 60000))
  return minutes < 1 ? '방금 시작' : `${minutes}분째`
}

const AdminPanel: React.FC<AdminPanelProps> = ({ token, currentUserId, onClose, onChanged }) => {
  const [users, setUsers] = useState<AdminUserSummary[] | null>(null)
  /** 목록을 못 읽었다. 조작 오류와 따로 둔다 — 조작 뒤 목록을 다시 읽을 때 조작 오류를 지우면 안 된다. */
  const [listError, setListError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [pending, setPending] = useState<PendingAction | null>(null)
  const [runningUserId, setRunningUserId] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setListError(null)
    try {
      setUsers(await listAdminUsers(token))
    } catch (err) {
      setListError(err instanceof Error ? err.message : '사용자 목록을 불러오지 못했습니다')
    } finally {
      setLoading(false)
    }
  }, [token])

  useEffect(() => {
    void load()
  }, [load])

  const run = async ({ kind, user }: PendingAction) => {
    setPending(null)
    setRunningUserId(user.id)
    setError(null)
    setNotice(null)
    try {
      if (kind === 'complete') {
        const attempt = await adminCompleteAttempt(token, user.id)
        setNotice(`${user.username}: 완료 처리했습니다 (${attempt.final_score ?? 0}점).`)
      } else if (kind === 'abandon') {
        await adminAbandonAttempt(token, user.id)
        setNotice(`${user.username}: 진행 중 시도를 종료했습니다.`)
      } else {
        const result = await adminResetProgress(token, user.id)
        setNotice(`${user.username}: 시도 ${result.attempts_deleted}건, AI 시나리오 ${result.scenarios_deleted}건을 지웠습니다.`)
      }
      onChanged(user.id === currentUserId)
    } catch (err) {
      setError(err instanceof Error ? err.message : '요청에 실패했습니다')
    } finally {
      setRunningUserId(null)
      void load()
    }
  }

  return (
    <div className="profile-sheet admin-sheet">
      <header className="profile-sheet-header">
        <div>
          <h2 id="admin-sheet-title">어드민</h2>
          <p>시연용 도구. 막힌 시도를 넘기거나 리허설을 위해 진행도를 초기화합니다.</p>
        </div>
        <div className="profile-sheet-actions">
          <button className="ui-button small" type="button" onClick={() => void load()} disabled={loading}>
            {loading ? '갱신 중...' : '새로고침'}
          </button>
          <button className="ui-button plain small profile-close-button" type="button" onClick={onClose} aria-label="어드민 닫기">
            <svg viewBox="0 0 16 16" aria-hidden="true">
              <path d="m4 4 8 8M12 4l-8 8" />
            </svg>
          </button>
        </div>
      </header>
      <section className="profile-page admin-page" aria-labelledby="admin-sheet-title">
        <p className="admin-note">어드민 계정은 모든 미션과 AI 모드가 잠금 없이 열려 있습니다.</p>
        {notice && <p className="admin-notice" role="status">{notice}</p>}
        {error && <p className="admin-error" role="alert">{error}</p>}
        {listError && <p className="admin-error" role="alert">{listError}</p>}
        {users === null && !listError && <p className="admin-empty">불러오는 중...</p>}
        {users?.length === 0 && <p className="admin-empty">가입한 사용자가 없습니다.</p>}
        {users && users.length > 0 && (
          <ul className="admin-user-list">
            {users.map((user) => {
              const busy = runningUserId === user.id
              const active = user.active_attempt
              return (
                <li key={user.id} className="admin-user">
                  <div className="admin-user-head">
                    <span className="admin-user-name">
                      {user.username}
                      {user.id === currentUserId && <span className="ui-chip admin-chip">나</span>}
                      {user.is_admin && <span className="ui-chip admin-chip">어드민</span>}
                    </span>
                    <span className="admin-user-stats">
                      완료 {user.completed} · {user.total_score}점
                    </span>
                  </div>
                  {active ? (
                    <p className="admin-attempt">
                      <span className="admin-attempt-live" aria-hidden="true" />
                      {active.attempt_type === 'ai_scenario' ? 'AI 시나리오' : '고정 미션'} ·{' '}
                      {getEnvironmentMeta(active.environment).label} · {active.title ?? '제목 없음'} ·{' '}
                      {formatElapsed(active.start_time)}
                    </p>
                  ) : (
                    <p className="admin-attempt is-idle">진행 중인 시도 없음</p>
                  )}
                  <div className="admin-actions">
                    <button
                      className="ui-button small primary"
                      type="button"
                      disabled={!active || busy}
                      onClick={() => setPending({ kind: 'complete', user })}
                    >
                      강제 완료
                    </button>
                    <button
                      className="ui-button small"
                      type="button"
                      disabled={!active || busy}
                      onClick={() => setPending({ kind: 'abandon', user })}
                    >
                      강제 종료
                    </button>
                    <button
                      className="ui-button small danger"
                      type="button"
                      disabled={busy}
                      onClick={() => setPending({ kind: 'reset', user })}
                    >
                      {busy ? '처리 중...' : '진행도 초기화'}
                    </button>
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </section>
      {pending && (
        <ConfirmModal
          title={ACTION_COPY[pending.kind].title}
          message={ACTION_COPY[pending.kind].message(pending.user)}
          confirmLabel={ACTION_COPY[pending.kind].label}
          danger={ACTION_COPY[pending.kind].danger}
          onConfirm={() => void run(pending)}
          onCancel={() => setPending(null)}
        />
      )}
    </div>
  )
}

export default AdminPanel
