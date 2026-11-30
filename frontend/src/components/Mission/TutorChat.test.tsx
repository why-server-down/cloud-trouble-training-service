import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import TutorChat from './TutorChat'
import * as api from '../../services/api'
import { getSafeSourceHref } from '../../utils/tutorSources'

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof api>()
  return { ...actual, askTutor: vi.fn() }
})

const mocked = vi.mocked(api)

const answer = (overrides: Partial<api.ChatResponse> = {}): api.ChatResponse => ({
  response: '먼저 컨테이너 상태를 확인하세요.',
  hint_level: 0,
  // renderChat 기본 환경과 같게 둔다 — 기본 응답이 불일치 경고를 만들지 않게.
  environment: 'docker',
  mission_name: 'test',
  ...overrides,
})

beforeEach(() => {
  window.HTMLElement.prototype.scrollIntoView = vi.fn()
  mocked.askTutor.mockResolvedValue(answer())
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.useRealTimers()
})

const renderChat = (props: Partial<React.ComponentProps<typeof TutorChat>> = {}) =>
  render(
    <TutorChat
      token="t"
      missionId="mission-1"
      environment="docker"
      hintsUsed={0}
      {...props}
    />,
  )

const askOnce = async (question = '어디를 봐야 하나요') => {
  fireEvent.change(screen.getByRole('textbox'), { target: { value: question } })
  fireEvent.click(screen.getByRole('button', { name: '질문' }))
}

describe('환경 인지형 튜터 표시 (FE-11)', () => {
  it('활성 attempt 의 환경 배지를 보여준다', () => {
    renderChat({ environment: 'docker' })
    expect(screen.getByText('Docker')).toBeTruthy()
    expect(screen.queryByText('Kubernetes')).toBeNull()
  })

  it('Kubernetes attempt 에 Docker 배지가 붙지 않는다', () => {
    renderChat({ environment: 'kubernetes' })
    expect(screen.getByText('Kubernetes')).toBeTruthy()
    expect(screen.queryByText('Docker')).toBeNull()
  })

  it('답변의 관측 정보와 참고 자료를 접기 영역으로 보여준다', async () => {
    mocked.askTutor.mockResolvedValue(
      answer({
        observations_used: ['container_status', 'restart_count'],
        sources: [{ title: 'Docker 네트워크 진단', path: 'kb/docker/network.md' }],
      }),
    )
    renderChat()
    await askOnce()

    expect(await screen.findByText('사용한 관측 정보 2건')).toBeTruthy()
    expect(screen.getByText('참고 자료 1건')).toBeTruthy()
    expect(screen.getByText('container_status')).toBeTruthy()
  })

  it('sources 가 없어도 접기 영역을 그리지 않고 답변만 보여준다', async () => {
    renderChat()
    await askOnce()

    expect(await screen.findByText(/컨테이너 상태를 확인/)).toBeTruthy()
    expect(screen.queryByText(/참고 자료/)).toBeNull()
    expect(screen.queryByText(/사용한 관측 정보/)).toBeNull()
  })

  it('내부 경로는 링크로 만들지 않는다', async () => {
    mocked.askTutor.mockResolvedValue(
      answer({ sources: [{ title: '내부 문서', path: 'kb/docker/network.md' }] }),
    )
    renderChat()
    await askOnce()

    fireEvent.click(await screen.findByText('참고 자료 1건'))
    expect(screen.queryByRole('link', { name: '내부 문서' })).toBeNull()
    expect(screen.getByText('kb/docker/network.md')).toBeTruthy()
  })

  it('fallback 응답이면 관측이 반영되지 않았음을 알린다', async () => {
    mocked.askTutor.mockResolvedValue(answer({ fallback_used: true }))
    renderChat()
    await askOnce()

    expect(await screen.findByText(/준비된 안내로 대체했습니다/)).toBeTruthy()
  })

  it('환경이 바뀌면 이전 답변이 새 대화에 남지 않는다', async () => {
    const { rerender } = renderChat({ environment: 'docker' })
    await askOnce()
    await screen.findByText(/컨테이너 상태를 확인/)

    rerender(<TutorChat token="t" missionId="mission-1" environment="linux" hintsUsed={0} />)

    expect(screen.queryByText(/컨테이너 상태를 확인/)).toBeNull()
    expect(screen.getByText('Linux')).toBeTruthy()
  })

  it('오류가 나면 질문을 버리지 않고 재전송 버튼을 준다', async () => {
    mocked.askTutor.mockRejectedValue(new Error('서버 오류'))
    renderChat()
    await askOnce('왜 죽었나요')

    const retry = await screen.findByRole('button', { name: '다시 질문' })
    expect(screen.getByText('서버 오류')).toBeTruthy()

    mocked.askTutor.mockResolvedValue(answer())
    fireEvent.click(retry)

    expect(await screen.findByText(/컨테이너 상태를 확인/)).toBeTruthy()
    expect(mocked.askTutor).toHaveBeenCalledTimes(2)
  })

  it('응답 환경이 요청 환경과 같으면 경고를 붙이지 않는다', async () => {
    mocked.askTutor.mockResolvedValue(answer({ environment: 'docker' }))
    renderChat({ environment: 'docker' })
    await askOnce()

    expect(await screen.findByText(/컨테이너 상태를 확인/)).toBeTruthy()
    expect(screen.queryByText(/기준입니다/)).toBeNull()
  })

  it('응답 환경이 요청 환경과 다르면 답변을 버리지 않고 경고를 함께 보여준다', async () => {
    mocked.askTutor.mockResolvedValue(answer({ environment: 'kubernetes' }))
    renderChat({ environment: 'linux' })
    await askOnce()

    /*
     * 답변 자체는 그대로 보여준다. 버리면 사용자가 재전송해도 같은 결과를 받아
     * 아무것도 얻지 못한다 — 오해만 막는 것이 목적이다.
     */
    expect(await screen.findByText(/컨테이너 상태를 확인/)).toBeTruthy()

    // 색이나 아이콘이 아니라 문구로 두 환경을 모두 밝힌다 (FE-17).
    const warning = screen.getByText(/Kubernetes 기준입니다/)
    expect(warning.textContent).toContain('현재 세션: Linux')
  })

  it('계약에 없는 environment 는 불일치로 단정하지 않는다', async () => {
    // 모르는 값을 불일치로 읽으면 없는 계약 위반을 사용자에게 알린다.
    mocked.askTutor.mockResolvedValue(answer({ environment: 'windows' as api.EnvironmentId }))
    renderChat({ environment: 'linux' })
    await askOnce()

    expect(await screen.findByText(/컨테이너 상태를 확인/)).toBeTruthy()
    expect(screen.queryByText(/기준입니다/)).toBeNull()
  })

  it('입력에 접근 가능한 label 이 있다', () => {
    renderChat()
    expect(screen.getByLabelText(/훈련 질문/)).toBeTruthy()
  })
})

describe('AI 응답 시간과 사용자 피드백 (FE-12)', () => {
  it('질문 1회에 chat API 가 정확히 1회 호출된다', async () => {
    let resolveAsk!: (value: api.ChatResponse) => void
    mocked.askTutor.mockReturnValue(
      new Promise<api.ChatResponse>((resolve) => {
        resolveAsk = resolve
      }),
    )
    renderChat()
    await askOnce()

    // 응답 대기 중 재제출 시도 — 버튼이 잠겨 있어야 한다.
    fireEvent.click(screen.getByRole('button', { name: '질문' }))
    expect(mocked.askTutor).toHaveBeenCalledTimes(1)

    await act(async () => {
      resolveAsk(answer())
    })
    expect(mocked.askTutor).toHaveBeenCalledTimes(1)
  })

  it('전송 즉시 사용자 메시지와 typing indicator 를 보여준다', async () => {
    mocked.askTutor.mockReturnValue(new Promise(() => {}))
    renderChat()
    await askOnce('디스크가 꽉 찼어요')

    expect(await screen.findByText('디스크가 꽉 찼어요')).toBeTruthy()
    expect(screen.getByText('답변을 준비하고 있습니다...')).toBeTruthy()
  })

  it('1.5초가 지나면 무엇을 하고 있는지 알린다', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mocked.askTutor.mockReturnValue(new Promise(() => {}))
    renderChat({ environment: 'linux' })
    await askOnce()

    await act(async () => {
      vi.advanceTimersByTime(1600)
    })
    expect(screen.getByText(/Linux 환경 상태와 관련 문서를 분석 중/)).toBeTruthy()
    // 자동 실패 처리하지 않는다 — 아직 취소 버튼도 없다.
    expect(screen.queryByRole('button', { name: '취소' })).toBeNull()
  })

  it('15초 이후에는 취소 버튼을 주고, 취소한 응답은 목록에 붙지 않는다', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let resolveAsk!: (value: api.ChatResponse) => void
    mocked.askTutor.mockImplementation(
      (_token, _message, _hint, signal) =>
        new Promise<api.ChatResponse>((resolve, reject) => {
          resolveAsk = resolve
          signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
        }),
    )
    renderChat()
    await askOnce()

    await act(async () => {
      vi.advanceTimersByTime(15100)
    })
    const cancel = screen.getByRole('button', { name: '취소' })
    fireEvent.click(cancel)

    expect(await screen.findByText(/질문을 취소했습니다/)).toBeTruthy()

    // 취소 뒤 늦게 도착한 응답이 목록에 들어가면 안 된다.
    await act(async () => {
      resolveAsk(answer())
    })
    expect(screen.queryByText(/컨테이너 상태를 확인/)).toBeNull()
  })

  it('취소한 뒤 다시 질문할 수 있다', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mocked.askTutor.mockImplementation(
      (_token, _message, _hint, signal) =>
        new Promise<api.ChatResponse>((_resolve, reject) => {
          signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
        }),
    )
    renderChat()
    await askOnce()

    await act(async () => {
      vi.advanceTimersByTime(15100)
    })
    fireEvent.click(screen.getByRole('button', { name: '취소' }))

    mocked.askTutor.mockResolvedValue(answer())
    await waitFor(() => expect(screen.getByRole('textbox')).not.toHaveProperty('disabled', true))
    await askOnce('다시 물어봅니다')

    expect(await screen.findByText(/컨테이너 상태를 확인/)).toBeTruthy()
  })
})

describe('근거 링크 안전성 (FE-11)', () => {
  it('http/https 절대 URL 만 링크로 허용한다', () => {
    expect(getSafeSourceHref('https://docs.docker.com/network/')).toBe(
      'https://docs.docker.com/network/',
    )
    expect(getSafeSourceHref('http://example.com/a')).toBe('http://example.com/a')
  })

  it('내부 경로와 위험한 스킴은 링크로 만들지 않는다', () => {
    expect(getSafeSourceHref('kb/docker/network.md')).toBeNull()
    expect(getSafeSourceHref('/kb/docker/network.md')).toBeNull()
    expect(getSafeSourceHref('javascript:alert(1)')).toBeNull()
    expect(getSafeSourceHref('data:text/plain,hello')).toBeNull()
    expect(getSafeSourceHref(null)).toBeNull()
    expect(getSafeSourceHref(undefined)).toBeNull()
    expect(getSafeSourceHref('')).toBeNull()
  })
})

describe('호출 제한(429) 처리', () => {
  const rateLimited = (retryAfterSeconds: number | null) =>
    new api.ApiError('요청이 너무 잦습니다. 8초 후 다시 시도해 주세요.', 429, retryAfterSeconds)

  it('429 를 받으면 남은 시간을 안내하고 재시도를 잠근다', async () => {
    mocked.askTutor.mockRejectedValue(rateLimited(8))
    renderChat()
    await askOnce()

    expect(await screen.findByText(/8초 후 다시 질문할 수 있습니다/)).toBeTruthy()
    expect(screen.getByRole('button', { name: '8초 후 재시도' }).hasAttribute('disabled')).toBe(true)
    expect(screen.getByRole('textbox').hasAttribute('disabled')).toBe(true)
  })

  it('제한 안내와 서버 detail 을 함께 띄우지 않는다 — 숫자가 두 개 보이면 안 된다', async () => {
    /*
     * 백엔드 detail 에도 "N초 후" 가 들어 있는데 그것은 응답 시점의 고정값이라
     * 줄어드는 카운트다운과 어긋난다. 라이브 확인에서 56.9초/55초가 동시에 보였다.
     */
    mocked.askTutor.mockRejectedValue(
      new api.ApiError('요청이 너무 잦습니다. 56.9초 후 다시 시도해 주세요.', 429, 57),
    )
    renderChat()
    await askOnce()

    await screen.findByText(/57초 후 다시 질문할 수 있습니다/)
    expect(screen.queryByText(/56.9초 후 다시 시도해 주세요/)).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
    // "N초" 로 끝나는 안내가 정확히 한 종류만 보인다.
    expect(screen.queryAllByText(/초 후 다시 질문할 수 있습니다/)).toHaveLength(1)
  })

  it('제한 중에는 재시도 버튼을 눌러도 chat API 를 부르지 않는다', async () => {
    mocked.askTutor.mockRejectedValue(rateLimited(8))
    renderChat()
    await askOnce()

    await screen.findByText(/8초 후 다시 질문할 수 있습니다/)
    fireEvent.click(screen.getByRole('button', { name: '8초 후 재시도' }))

    // 질문 1회 + 재시도 시도 0회 = 1회
    expect(mocked.askTutor).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: '8초 후 재시도' }).hasAttribute('disabled')).toBe(true)
  })

  it('남은 시간이 지나면 다시 질문할 수 있다', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mocked.askTutor.mockRejectedValue(rateLimited(2))
    renderChat()
    await askOnce()

    await screen.findByText(/2초 후 다시 질문할 수 있습니다/)

    await act(async () => {
      vi.advanceTimersByTime(2100)
    })

    expect(screen.queryByText(/다시 질문할 수 있습니다/)).toBeNull()
    expect(screen.getByRole('button', { name: '다시 질문' }).hasAttribute('disabled')).toBe(false)
  })

  it('Retry-After 를 읽지 못하면 초를 만들어 표시하지 않는다', async () => {
    // cross-origin 에서 expose_headers 가 없으면 헤더가 가려져 null 로 온다.
    mocked.askTutor.mockRejectedValue(rateLimited(null))
    renderChat()
    await askOnce()

    expect(await screen.findByText(/잠시 후 다시 질문할 수 있습니다/)).toBeTruthy()
    expect(screen.queryByText(/초 후 다시 질문할 수 있습니다/)).toBeNull()
    // 그래도 재시도는 잠근다 — 열어두면 429 만 계속 받는다.
    expect(screen.getByRole('button', { name: '잠시 후 재시도' }).hasAttribute('disabled')).toBe(true)
  })

  it('429 가 아닌 실패는 즉시 재시도할 수 있다', async () => {
    mocked.askTutor.mockRejectedValue(new api.ApiError('서버 오류', 500))
    renderChat()
    await askOnce()

    const retry = await screen.findByRole('button', { name: '다시 질문' })
    expect(retry.hasAttribute('disabled')).toBe(false)
    expect(screen.queryByText(/질문 횟수 제한/)).toBeNull()
  })

  it('환경이 바뀌면 제한 상태도 초기화된다', async () => {
    mocked.askTutor.mockRejectedValue(rateLimited(30))
    const { rerender } = renderChat({ environment: 'docker' })
    await askOnce()
    await screen.findByText(/30초 후 다시 질문할 수 있습니다/)

    rerender(<TutorChat token="t" missionId="mission-1" environment="linux" hintsUsed={0} />)

    expect(screen.queryByText(/질문 횟수 제한/)).toBeNull()
    expect(screen.getByRole('textbox').hasAttribute('disabled')).toBe(false)
  })
})

describe('Retry-After 파싱', () => {
  it('초 형식을 그대로 읽는다', () => {
    expect(api.parseRetryAfter('8')).toBe(8)
    expect(api.parseRetryAfter(' 12 ')).toBe(12)
    expect(api.parseRetryAfter('0')).toBe(0)
  })

  it('HTTP-date 형식은 남은 초로 환산한다', () => {
    const future = new Date(Date.now() + 30_000).toUTCString()
    const seconds = api.parseRetryAfter(future)
    expect(seconds).not.toBeNull()
    expect(seconds as number).toBeGreaterThan(25)
    expect(seconds as number).toBeLessThanOrEqual(31)
  })

  it('이미 지난 시각은 0 으로 접는다', () => {
    expect(api.parseRetryAfter(new Date(Date.now() - 60_000).toUTCString())).toBe(0)
  })

  it('헤더가 없거나 해석할 수 없으면 null 이다', () => {
    expect(api.parseRetryAfter(null)).toBeNull()
    expect(api.parseRetryAfter(undefined)).toBeNull()
    expect(api.parseRetryAfter('')).toBeNull()
    expect(api.parseRetryAfter('나중에')).toBeNull()
  })
})

describe('튜터 대화 보존 (FE-25)', () => {
  it('같은 시도라면 다시 마운트돼도 대화가 남는다', async () => {
    const first = renderChat({ conversationKey: 'attempt-1:docker' })
    await askOnce('로그를 어떻게 보나요')
    expect(await screen.findByText('먼저 컨테이너 상태를 확인하세요.')).toBeTruthy()
    first.unmount()

    renderChat({ conversationKey: 'attempt-1:docker' })
    expect(screen.getByText('로그를 어떻게 보나요')).toBeTruthy()
    expect(screen.getByText('먼저 컨테이너 상태를 확인하세요.')).toBeTruthy()
  })

  it('다른 시도면 이전 대화를 보여주지 않는다', async () => {
    const first = renderChat({ conversationKey: 'attempt-2:docker' })
    await askOnce('이전 시도의 질문')
    await screen.findByText('먼저 컨테이너 상태를 확인하세요.')
    first.unmount()

    renderChat({ conversationKey: 'attempt-3:docker' })
    expect(screen.queryByText('이전 시도의 질문')).toBeNull()
  })

  it('key 가 없으면 보존하지 않는다', async () => {
    const first = renderChat()
    await askOnce('보존되면 안 되는 질문')
    await screen.findByText('먼저 컨테이너 상태를 확인하세요.')
    first.unmount()

    renderChat()
    expect(screen.queryByText('보존되면 안 되는 질문')).toBeNull()
  })
})

describe('힌트 단계를 보인다', () => {
  it('지금 단계와 힌트를 쓰면 무엇이 달라지는지 늘 보인다', () => {
    const view = renderChat({ hintsUsed: 0 })
    expect(screen.getByText('힌트 0단계 · 질문으로 방향만')).toBeTruthy()
    expect(screen.getByText('힌트를 쓰면 조사할 곳까지 알려 줍니다.')).toBeTruthy()

    view.rerender(<TutorChat token="t" missionId="mission-1" environment="docker" hintsUsed={3} />)
    expect(screen.getByText('힌트 3단계 · 원인과 복구 방법')).toBeTruthy()
    expect(screen.getByText('가장 구체적인 단계입니다.')).toBeTruthy()
  })

  it('단계 안내 옆에서 다음 단계를 열 수 있고, 3단계면 버튼이 없다', () => {
    const onRequestHint = vi.fn()
    const view = renderChat({ hintsUsed: 1, onRequestHint, hintPenalty: 5 })
    fireEvent.click(screen.getByRole('button', { name: '2단계 열기 −5점' }))
    expect(onRequestHint).toHaveBeenCalledTimes(1)

    view.rerender(<TutorChat token="t" missionId="mission-1" environment="docker" hintsUsed={3} onRequestHint={onRequestHint} />)
    expect(screen.queryByRole('button', { name: /단계 열기/ })).toBeNull()
  })

  it('답마다 어느 단계에서 나온 답인지 붙인다', async () => {
    mocked.askTutor.mockResolvedValue(answer({ response: '진단 명령을 알려 드릴게요.', hint_level: 2 }))
    renderChat({ hintsUsed: 2 })
    await askOnce()

    const bubble = (await screen.findByText('진단 명령을 알려 드릴게요.')).closest('.chat-message')
    expect(bubble?.querySelector('.chat-message-role')?.textContent).toBe('튜터 · 힌트 2단계')
  })
})

describe('힌트를 사면 튜터가 바로 답한다 (FE-28)', () => {
  it('힌트 신호가 바뀌면 올라간 단계의 힌트를 한 번 묻는다', async () => {
    const view = renderChat({ hintsUsed: 0, autoHintKey: 0 })
    expect(mocked.askTutor).not.toHaveBeenCalled()

    view.rerender(<TutorChat token="t" missionId="mission-1" environment="docker" hintsUsed={1} autoHintKey={1} />)
    await waitFor(() => expect(mocked.askTutor).toHaveBeenCalledTimes(1))
    expect(mocked.askTutor.mock.calls[0][1]).toBe('힌트 1단계를 주세요.')
    expect(mocked.askTutor.mock.calls[0][2]).toBe(1)
    expect(await screen.findByText('먼저 컨테이너 상태를 확인하세요.')).toBeTruthy()
  })

  it('다시 마운트돼도 이미 처리한 힌트를 또 묻지 않는다', async () => {
    renderChat({ hintsUsed: 1, autoHintKey: 3 })
    await act(async () => {})
    expect(mocked.askTutor).not.toHaveBeenCalled()
  })
})

describe('힌트 질문은 버리지 않는다 (FE-28)', () => {
  it('다른 질문에 답하는 중에 힌트를 사면 답이 끝난 뒤 힌트를 묻는다', async () => {
    let finishFirst: (value: api.ChatResponse) => void = () => {}
    mocked.askTutor.mockImplementationOnce(() => new Promise((resolve) => { finishFirst = resolve }))
    const view = renderChat({ hintsUsed: 0, autoHintKey: 0 })
    await askOnce('먼저 묻는 질문')
    expect(mocked.askTutor).toHaveBeenCalledTimes(1)

    view.rerender(<TutorChat token="t" missionId="mission-1" environment="docker" hintsUsed={1} autoHintKey={1} />)
    await act(async () => {})
    expect(mocked.askTutor).toHaveBeenCalledTimes(1)

    await act(async () => finishFirst(answer()))
    await waitFor(() => expect(mocked.askTutor).toHaveBeenCalledTimes(2))
    expect(mocked.askTutor.mock.calls[1][1]).toBe('힌트 1단계를 주세요.')
  })
})


describe('튜터 답변 서식 (FE-11)', () => {
  it('강조, 제목, 중첩 목록, 명령어와 표를 웹 요소로 표시한다', async () => {
    mocked.askTutor.mockResolvedValue(answer({ response: [
      '### 진단 순서',
      '',
      '**상태**를 확인하세요.',
      '',
      '1. Pod 확인',
      '   - 이벤트 확인',
      '2. 이미지 확인',
      '',
      '```sh',
      'kubectl get pods',
      'kubectl describe pod nginx',
      '```',
      '',
      '| 상태 | 의미 |',
      '| --- | --- |',
      '| Pending | 대기 |',
    ].join('\n') }))
    const { container } = renderChat()
    await askOnce()
    expect(await screen.findByRole('heading', { name: '진단 순서' })).toBeTruthy()
    expect(container.querySelector('.chat-message-content strong')?.textContent).toBe('상태')
    expect(container.querySelector('ol > li > ul > li')?.textContent).toBe('이벤트 확인')
    expect(container.querySelector('pre code')?.textContent).toBe('kubectl get pods\nkubectl describe pod nginx\n')
    expect(screen.getByRole('table')).toBeTruthy()
    expect(container.querySelector('.chat-message.assistant')?.textContent).not.toContain('###')
  })

  it('HTML과 위험한 링크를 실행하지 않고 사용자의 문법은 그대로 보존한다', async () => {
    mocked.askTutor.mockResolvedValue(answer({ response:
      '**안내** [위험 링크](javascript:alert%281%29) [공식 문서](https://kubernetes.io/docs/)\n\n<script>alert(1)</script>\n\n![외부 이미지](https://example.com/tracker.png)',
    }))
    const { container } = renderChat()
    await askOnce('**내 질문**')
    expect(await screen.findByText('안내')).toBeTruthy()
    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('img')).toBeNull()
    expect(screen.queryByRole('link', { name: '위험 링크' })).toBeNull()
    expect(screen.getByRole('link', { name: '공식 문서' }).getAttribute('rel')).toBe('noopener noreferrer')
    expect(screen.getByText('**내 질문**')).toBeTruthy()
  })
})
