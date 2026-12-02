import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Terminal as XTerm } from 'xterm'
import { FitAddon } from 'xterm-addon-fit'
import ConfirmModal from '../Feedback/ConfirmModal'
import { useTerminalWebSocket } from '../../hooks/useTerminalWebSocket'
import { getEnvironmentTerminal } from '../../config/environments'
import {
  deleteBackward,
  deleteForward,
  deleteToStart,
  deleteWordBackward,
  EditResult,
  findHistoryMatch,
  historySearchLabel,
  insertText,
  moveEnd,
  moveHome,
  moveLeft,
  moveRight,
  planCompletion,
  replaceLine,
} from '../../utils/lineEditor'
import { EnvironmentId } from '../../types/training'
import {
  getOfflineCommandNotice,
  getTerminalPrompt,
  TERMINAL_COMMAND_EVENT,
  TERMINAL_INSERT_EVENT,
} from '../../utils/terminal'
import 'xterm/css/xterm.css'
import './Terminal.css'

/*
 * xterm 은 CSS 변수를 읽지 못해 팔레트를 값으로 옮긴다. 원본은 index.css 토큰이다
 * (--terminal-bg, --text, --accent, --ok/--warning/--danger/--info).
 * ANSI 색은 상태 색과 같은 계열로 채도를 낮춰 kubectl 출력이 화면과 따로 놀지 않게 한다.
 */
const TERMINAL_THEME = {
  background: '#0a0c0b',
  foreground: '#eceae4',
  cursor: '#73a9f9',
  cursorAccent: '#0a0c0b',
  selectionBackground: 'rgba(115, 169, 249, 0.28)',
  black: '#1a1f1d',
  red: '#ef6f5f',
  green: '#8cc084',
  yellow: '#e2b54f',
  blue: '#86b4d9',
  magenta: '#c39ac4',
  cyan: '#7fbfb5',
  white: '#c9ccc6',
  brightBlack: '#737d78',
  brightRed: '#f4877a',
  brightGreen: '#a5d19d',
  brightYellow: '#ecc56e',
  brightBlue: '#a2c6e4',
  brightMagenta: '#d4b0d6',
  brightCyan: '#9cd2c9',
  brightWhite: '#f4f2ec',
}

/*
 * 터미널 글꼴 (FE-28). xterm 은 한글을 두 칸에 그리는데, 한글 글리프가 영문 두 칸보다 좁은 글꼴이면
 * "명 령 을"처럼 벌어져 보인다. 한글 = 영문 × 2 로 설계된 D2Coding 의 부분 글꼴을 이름을 바꿔 쓴다
 * (Terminal.css @font-face). 라이선스 전문은 배포물에 함께 나가는 public/licenses/OFL-AfterFail-Terminal-Mono.txt.
 */
const TERMINAL_FONT_FAMILY = 'AfterFail Terminal Mono'
const TERMINAL_FONT = `"${TERMINAL_FONT_FAMILY}", "SF Mono", Menlo, Consolas, monospace`
/** 웹폰트가 아직 없을 때 쓰는 스택. 값이 달라야 로딩 후 바꿀 때 xterm 이 글자 폭을 다시 잰다. */
const TERMINAL_FALLBACK_FONT = '"SF Mono", Menlo, Consolas, "IBM Plex Sans KR", monospace'
// D2Coding 은 영문 폭이 0.5em 이라 같은 크기에서 Plex Mono 보다 좁다. 한 단계 키워 읽기 폭을 맞춘다.
const TERMINAL_FONT_SIZE = 14

/** Tab 후보 목록을 한 번에 보여 주는 최대 개수. 넘치면 "… N개 더" 로 줄인다. */
const MAX_LISTED_COMPLETIONS = 30

const CONNECTION_LABEL = {
  connected: '연결됨',
  connecting: '연결 중',
  disconnected: '연결 끊김',
} as const

interface TerminalProps {
  /** 이 터미널이 붙은 훈련 환경. 프롬프트·자동완성·안내 문구가 여기서 갈린다. */
  environment: EnvironmentId
  sessionId?: string
  token?: string
  namespace?: string
}

const Terminal: React.FC<TerminalProps> = ({ environment, sessionId, token, namespace }) => {
  const terminalElementRef = useRef<HTMLDivElement>(null)
  const xtermRef = useRef<XTerm | null>(null)
  const currentLineRef = useRef('')
  /** 입력줄 안 커서 위치 (글자 수). ←/→ 로 줄 중간을 고칠 수 있다 (FE-28). */
  const cursorRef = useRef(0)
  /** Esc 로 터미널을 빠져나갈 때 focus 를 받을 자리. 그다음 Tab 이 다음 요소로 간다. */
  const exitTargetRef = useRef<HTMLDivElement>(null)
  /** 여러 줄 붙여넣기. 바로 실행하지 않고 확인을 받는다 (FE-28). */
  const [pendingPaste, setPendingPaste] = useState<string[] | null>(null)
  const queueCommandsRef = useRef<((commands: string[]) => void) | null>(null)
  const commandHistoryRef = useRef<string[]>([])
  const historyIndexRef = useRef(-1)
  const isConnectedRef = useRef(false)
  const commandQueueRef = useRef<{ cmd: string; wasEchoed: boolean }[]>([])
  const isExecutingRef = useRef(false)
  const onCommandCompleteRef = useRef<(() => void) | null>(null)
  const [confirmCommand, setConfirmCommand] = useState<string | null>(null)
  const [terminalReady, setTerminalReady] = useState(false)

  const terminalMeta = getEnvironmentTerminal(environment)
  const getPrompt = useCallback(
    () => getTerminalPrompt(environment, namespace),
    [environment, namespace],
  )

  /**
   * 환경이나 세션이 바뀌면 이전 입력을 물려주지 않는다. 큐에 남은 명령이
   * 그대로 실행되면 사용자가 이전 환경에서 친 명령이 새 환경으로 나간다.
   */
  useEffect(() => {
    commandQueueRef.current = []
    currentLineRef.current = ''
    cursorRef.current = 0
    isExecutingRef.current = false
    historyIndexRef.current = commandHistoryRef.current.length
  }, [environment, sessionId])

  const { isConnected, connectionStatus, error, sendCommand, requestCompletion } = useTerminalWebSocket({
    environment,
    sessionId: sessionId || '',
    token: token || '',
    terminal: terminalReady ? xtermRef.current : null,
    namespace,
    onConfirmRequired: setConfirmCommand,
    onCommandComplete: useCallback(() => {
      onCommandCompleteRef.current?.()
    }, []),
  })

  useEffect(() => {
    isConnectedRef.current = isConnected
  }, [isConnected])

  useEffect(() => {
    if (!terminalElementRef.current) return

    const fontSpec = `${TERMINAL_FONT_SIZE}px "${TERMINAL_FONT_FAMILY}"`
    const fonts = typeof document !== 'undefined' ? document.fonts : undefined
    const terminal = new XTerm({
      cursorBlink: true,
      fontSize: TERMINAL_FONT_SIZE,
      lineHeight: 1.15,
      fontFamily: fonts?.check(fontSpec) === false ? TERMINAL_FALLBACK_FONT : TERMINAL_FONT,
      theme: TERMINAL_THEME,
      /*
       * 스크린리더가 출력과 입력줄을 읽을 수 있게 접근성 트리를 함께 그린다 (FE-28).
       * 꺼 두면 캔버스만 있어 화면을 읽는 사용자에게 터미널은 빈 상자다.
       */
      screenReaderMode: true,
      rows: 30,
      cols: 100,
    })
    const fitAddon = new FitAddon()
    terminal.loadAddon(fitAddon)
    terminal.open(terminalElementRef.current)
    xtermRef.current = terminal
    setTerminalReady(true)
    // 긴 명령이 줄바꿈돼도 `\b` 로 윗줄까지 커서를 옮길 수 있게 한다 (reverse wraparound).
    terminal.write('\x1b[?45h')
    /*
     * 스크린리더가 읽을 이름과 빠져나가는 방법 (FE-28). xterm 기본 이름은 영어 "Terminal input"
     * 이고, Tab 은 자동완성에 쓰여 Tab 으로는 나갈 수 없다.
     */
    terminal.textarea?.setAttribute('aria-label', `${terminalMeta.headerLabel} 입력`)
    terminal.textarea?.setAttribute('aria-describedby', 'terminal-exit-hint')
    /*
     * xterm 은 출력 live region 을 assertive 로 만든다. kubectl 표가 나올 때마다 다른 낭독을
     * 끊고 끼어들어서 polite 로 낮춘다.
     */
    terminalElementRef.current
      .querySelectorAll('[aria-live="assertive"]')
      .forEach((region) => region.setAttribute('aria-live', 'polite'))
    /*
     * 터미널이 열리면 바로 칠 수 있게 focus 를 준다 (미션 시작 직후 focus 가 숨은 카드에 남던 문제).
     * 터치 기기는 가상 키보드가 화면 절반을 덮으므로 사용자가 눌렀을 때만 연다.
     */
    if (window.matchMedia?.('(pointer: fine)').matches) terminal.focus()

    let disposed = false
    // 숨겨진(0 크기) 상태에서 맞추면 2열로 줄었다가 다시 펴지며 스크롤백이 재배치된다.
    const fit = () => {
      const element = terminalElementRef.current
      if (disposed || !element || element.clientWidth === 0 || element.clientHeight === 0) return
      // 숨긴 채 열렸으면 글자 폭이 0 이라 맞출 수 없다. 같은 크기로 resize 하면 xterm 이 다시 잰다 (xterm #785).
      if (!fitAddon.proposeDimensions()) terminal.resize(terminal.cols, terminal.rows)
      fitAddon.fit()
    }

    // 웹폰트가 늦게 오면 대체 글꼴 폭으로 잰 칸이 어긋난다. 도착하면 글꼴을 바꿔 다시 잰다.
    fonts?.load(fontSpec).then(() => {
      if (disposed) return
      terminal.options.fontFamily = TERMINAL_FONT
      fit()
    }, () => {})

    /*
     * 숨김 해제(모바일 탭), 패널 폭 변경, 창 크기 변경을 모두 컨테이너 크기 변화로 받는다.
     * jsdom 처럼 ResizeObserver 가 없으면 창 resize 로 대신한다.
     */
    const resizeObserver = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => fit())
    resizeObserver?.observe(terminalElementRef.current)
    const handleResize = () => fit()
    if (!resizeObserver) window.addEventListener('resize', handleResize)
    const fitTimer = window.setTimeout(fit, 0)

    if (!sessionId || !token) {
      terminal.writeln('로그인이 필요합니다.')
      terminal.writeln('먼저 로그인해 주세요.')
    }

    const lineState = () => ({ line: currentLineRef.current, cursor: cursorRef.current })
    /** Tab 응답을 기다리는 중. 연타해도 요청을 겹쳐 보내지 않는다. */
    let completionPending = false
    /** 편집 결과를 입력줄 상태에 반영하고 화면에 그린다. */
    const commit = (result: EditResult) => {
      currentLineRef.current = result.line
      cursorRef.current = result.cursor
      if (result.output) terminal.write(result.output)
    }
    const resetLine = () => {
      currentLineRef.current = ''
      cursorRef.current = 0
    }

    /*
     * 이력 검색 (Ctrl+R). 검색 중에는 입력줄 자리에 "(이력 검색) '찾는 말': 명령" 을 그린다.
     * Enter 는 찾은 명령을 실행, Esc·화살표는 찾은 명령을 입력줄로 가져와 고치게 하고,
     * Ctrl+C·Ctrl+G 는 검색 전 입력으로 되돌린다 (bash 와 같은 손버릇).
     */
    const search = { active: false, query: '', index: -1, shown: '', original: '' }
    const history = commandHistoryRef.current
    const drawSearch = () => {
      const match = search.index >= 0 ? history[search.index] : null
      const next = historySearchLabel(search.query, match)
      terminal.write(replaceLine({ line: search.shown, cursor: search.shown.length }, next).output)
      search.shown = next
    }
    const startSearch = () => {
      // 명령이 실행 중이면 곧 출력과 새 프롬프트가 끼어들어 검색줄 위치가 무너진다. 끝난 뒤에 연다.
      if (isExecutingRef.current || commandQueueRef.current.length > 0) return
      search.active = true
      search.query = ''
      search.original = currentLineRef.current
      search.index = findHistoryMatch(history, '', history.length)
      search.shown = currentLineRef.current
      terminal.write(currentLineRef.current.slice(cursorRef.current))
      cursorRef.current = currentLineRef.current.length
      drawSearch()
    }
    const endSearch = (line: string) => {
      terminal.write(replaceLine({ line: search.shown, cursor: search.shown.length }, line).output)
      search.active = false
      currentLineRef.current = line
      cursorRef.current = line.length
    }
    /** 검색 중인 키를 처리했으면 true. */
    const handleSearchKey = (data: string): boolean => {
      const code = data.charCodeAt(0)
      const match = search.index >= 0 ? history[search.index] : null
      if (code === 18) {
        const older = findHistoryMatch(history, search.query, search.index >= 0 ? search.index : history.length)
        if (older >= 0) search.index = older
        drawSearch()
      } else if (code === 13) {
        endSearch(match ?? search.original)
        const command = currentLineRef.current
        resetLine()
        queueCommand(command, true)
      } else if (code === 3 || code === 7) {
        endSearch(search.original)
      } else if (data === '\x1b' || data.startsWith('\x1b[') || code === 1 || code === 5) {
        endSearch(match ?? search.original)
      } else if (code === 127) {
        search.query = search.query.slice(0, -1)
        search.index = findHistoryMatch(history, search.query, history.length)
        drawSearch()
      } else if (code >= 32) {
        search.query += data
        search.index = findHistoryMatch(history, search.query, history.length)
        drawSearch()
      }
      return true
    }

    const processNextCommand = () => {
      if (isExecutingRef.current) return
      if (commandQueueRef.current.length === 0) return

      const { cmd, wasEchoed } = commandQueueRef.current.shift()!
      isExecutingRef.current = true

      const command = cmd.trim()

      if (!wasEchoed) terminal.write(cmd + '\r\n')
      else terminal.write('\r\n')

      if (command === 'clear') {
        terminal.clear()
        terminal.write(getPrompt())
        isExecutingRef.current = false
        setTimeout(processNextCommand, 0)
        return
      }

      if (command) {
        commandHistoryRef.current.push(command)
        historyIndexRef.current = commandHistoryRef.current.length
        if (isConnectedRef.current && sessionId && token) {
          sendCommand(command)
          // 결과 시트의 "내가 실행한 명령"용. 연결이 없어 보내지 못한 명령은 알리지 않는다.
          window.dispatchEvent(new CustomEvent<string>(TERMINAL_COMMAND_EVENT, { detail: command }))
        } else {
          terminal.writeln(getOfflineCommandNotice(environment, command))
          terminal.write(getPrompt())
          isExecutingRef.current = false
          setTimeout(processNextCommand, 0)
        }
      } else {
        terminal.write(getPrompt())
        isExecutingRef.current = false
        setTimeout(processNextCommand, 0)
      }
    }

    onCommandCompleteRef.current = () => {
      isExecutingRef.current = false
      processNextCommand()
    }

    const queueCommand = (cmd: string, wasEchoed: boolean) => {
      commandQueueRef.current.push({ cmd, wasEchoed })
      processNextCommand()
    }
    /*
     * 붙여넣기 확인 시트가 확정되면 이 경로로 차례로 실행한다. 입력하던 내용은 먼저 지운다 —
     * 남겨 두면 실행 뒤 새 프롬프트에는 안 보이는데 Enter 를 누르면 실행된다.
     */
    queueCommandsRef.current = (commands) => {
      commit(replaceLine(lineState(), ''))
      commands.forEach((command) => queueCommand(command, false))
    }

    /*
     * 브리핑에서 누른 조사 명령 (FE-26). 실행하지 않고 입력줄에만 붙인다 —
     * 사용자가 확인하고 Enter 를 누른다. 입력 중이던 내용은 지우지 않는다.
     */
    const handleInsert = (event: Event) => {
      const command = (event as CustomEvent<unknown>).detail
      if (typeof command !== 'string' || !command) return
      // 검색 중이면 먼저 검색 전 입력으로 되돌린 뒤 넣는다. 안 그러면 화면과 실제 입력이 어긋난다.
      if (search.active) endSearch(search.original)
      commit(moveEnd(lineState()))
      const text = currentLineRef.current && !currentLineRef.current.endsWith(' ') ? ` ${command}` : command
      commit(insertText(lineState(), text))
      terminal.focus()
    }
    window.addEventListener(TERMINAL_INSERT_EVENT, handleInsert)

    terminal.onData((data) => {
      /*
       * 여러 줄 붙여넣기 (FE-28). 예전에는 줄마다 확인 없이 연달아 실행했다. 한 줄이면
       * 그대로 입력하고 실행하지만, 두 줄 이상이면 무엇이 실행될지 보여 주고 확인을 받는다.
       */
      if (data.length > 1 && /[\r\n]/.test(data)) {
        // 검색 중에 붙여넣으면 검색을 먼저 끝낸다. 남겨 두면 다음 Enter 가 검색 결과까지 실행한다.
        if (search.active) endSearch(search.original)
        const lines = data.replace(/\r\n?/g, '\n').split('\n').map((line) => line.trim()).filter(Boolean)
        if (lines.length === 1) {
          commit(insertText(lineState(), lines[0]))
          const command = currentLineRef.current
          commit(moveEnd(lineState()))
          resetLine()
          queueCommand(command, true)
        } else if (lines.length > 1) {
          setPendingPaste(lines)
        }
        return
      }

      if (search.active && handleSearchKey(data)) return

      // Esc: 터미널에서 빠져나간다. 그다음 Tab 이 다음 요소로 간다 (키보드 트랩 방지).
      if (data === '\x1b') {
        terminal.blur()
        exitTargetRef.current?.focus()
        return
      }

      const code = data.charCodeAt(0)

      if (code === 13) {
        const command = currentLineRef.current
        commit(moveEnd(lineState()))
        resetLine()
        queueCommand(command, true)
      } else if (code === 127) {
        commit(deleteBackward(lineState()))
      } else if (data === '\x1b[3~') {
        commit(deleteForward(lineState()))
      } else if (data === '\x1b[D') {
        commit(moveLeft(lineState()))
      } else if (data === '\x1b[C') {
        commit(moveRight(lineState()))
      } else if (code === 1 || data === '\x1b[H' || data === '\x1bOH' || data === '\x1b[1~') {
        commit(moveHome(lineState()))
      } else if (code === 5 || data === '\x1b[F' || data === '\x1bOF' || data === '\x1b[4~') {
        commit(moveEnd(lineState()))
      } else if (code === 21) {
        commit(deleteToStart(lineState()))
      } else if (code === 23) {
        commit(deleteWordBackward(lineState()))
      } else if (data === '\x1b[A') {
        if (historyIndexRef.current > 0) {
          historyIndexRef.current -= 1
          commit(replaceLine(lineState(), commandHistoryRef.current[historyIndexRef.current]))
        }
      } else if (data === '\x1b[B') {
        if (historyIndexRef.current < commandHistoryRef.current.length - 1) {
          historyIndexRef.current += 1
          commit(replaceLine(lineState(), commandHistoryRef.current[historyIndexRef.current]))
        } else {
          historyIndexRef.current = commandHistoryRef.current.length
          commit(replaceLine(lineState(), ''))
        }
      } else if (code === 18) {
        startSearch()
      } else if (code === 3) {
        /*
         * Ctrl+C 는 입력 중인 줄을 버린다. 서버에서 이미 실행 중인 명령은 멈출 수 없다 —
         * 그때는 기다리면 된다는 사실을 알린다(명령마다 시간 제한이 있다). 프롬프트는
         * 결과가 도착하면 그때 나온다.
         */
        if (isExecutingRef.current) {
          terminal.write('^C\r\n\x1b[2m실행 중인 명령은 멈추지 않습니다. 명령마다 시간 제한이 있어 곧 끝납니다.\x1b[0m\r\n')
        } else {
          terminal.write(`^C\r\n${getPrompt()}`)
        }
        resetLine()
      } else if (code === 12) {
        terminal.clear()
        terminal.write(getPrompt())
        resetLine()
      } else if (code === 9) {
        // 자동완성은 줄 끝에서, 무언가 입력했을 때만. 빈 줄에서 목록 전체를 쏟아내지 않는다.
        const line = currentLineRef.current
        if (!line.trim() || cursorRef.current !== line.length || completionPending) return
        completionPending = true
        void requestCompletion(line).then((response) => {
          completionPending = false
          // 응답을 기다리는 사이 입력이 바뀌었거나 터미널이 닫혔으면 버린다.
          if (disposed || search.active || currentLineRef.current !== line) return
          const plan = response
            ? planCompletion(line, response.start, response.candidates)
            // 서버에 닿지 못하면 예전처럼 줄 전체를 로컬 명령 목록과 맞춘다.
            : planCompletion(line, 0, terminalMeta.completions)
          if (plan.kind === 'insert') {
            commit(insertText(lineState(), plan.text))
          } else if (plan.kind === 'list' && !isExecutingRef.current) {
            // 실행 중이면 곧 출력과 새 프롬프트가 끼어들어 목록이 섞인다. 그때는 목록을 생략한다.
            const shown = plan.candidates.slice(0, MAX_LISTED_COMPLETIONS)
            const more = plan.candidates.length - shown.length
            const tail = more > 0 ? `\r\n  \x1b[2m… ${more}개 더\x1b[0m` : ''
            terminal.write(`\r\n  ${shown.join('\r\n  ')}${tail}\r\n${getPrompt()}${line}`)
          }
        })
      } else if (code >= 32 && !data.startsWith('\x1b')) {
        commit(insertText(lineState(), data))
      }
    })

    return () => {
      disposed = true
      window.removeEventListener(TERMINAL_INSERT_EVENT, handleInsert)
      window.clearTimeout(fitTimer)
      resizeObserver?.disconnect()
      window.removeEventListener('resize', handleResize)
      terminal.dispose()
      setTerminalReady(false)
    }
  }, [environment, getPrompt, requestCompletion, sendCommand, sessionId, terminalMeta, token])

  useEffect(() => {
    if (error) xtermRef.current?.write(`\r\n\x1b[33m${error}\x1b[0m\r\n${getPrompt()}`)
  }, [error, getPrompt])

  const handleConfirmCommand = () => {
    if (!confirmCommand) return
    sendCommand(confirmCommand, true)
    setConfirmCommand(null)
  }

  const confirmPaste = () => {
    const commands = pendingPaste
    setPendingPaste(null)
    if (commands) queueCommandsRef.current?.(commands)
    xtermRef.current?.focus()
  }

  const cancelPaste = () => {
    setPendingPaste(null)
    xtermRef.current?.focus()
  }

  const handleCancelCommand = () => {
    xtermRef.current?.write(`\r\n명령 실행을 취소했습니다.\r\n${getPrompt()}`)
    setConfirmCommand(null)
    // 확인 요청 시점에 isExecutingRef 가 true 로 걸려 있다. 풀지 않으면 이후 명령이
    // 큐에만 쌓이고 실행되지 않아 터미널이 멈춘다. 플래그를 풀고 큐를 이어서 처리한다.
    onCommandCompleteRef.current?.()
  }

  return (
    <div className="terminal-container">
      <div className="terminal-status">
        <span className="terminal-label">{terminalMeta.headerLabel}</span>
        <span id="terminal-exit-hint" className="terminal-exit-hint">Esc 나가기 · Ctrl+R 이력 검색</span>
        <span className={`terminal-connection status-${connectionStatus}`} role="status">
          <span className="terminal-connection-dot" aria-hidden="true" />
          {CONNECTION_LABEL[connectionStatus]}
        </span>
      </div>
      <div className="terminal-wrapper" ref={terminalElementRef}></div>
      {/*
        * Esc 로 나왔을 때 focus 가 머무는 자리. 터미널 뒤에 있어야 다음 Tab 이 터미널 안쪽이
        * 아니라 다음 요소로 간다.
        */}
      <div
        className="terminal-exit-target"
        ref={exitTargetRef}
        tabIndex={-1}
        aria-label={`${terminalMeta.headerLabel}에서 나왔습니다`}
      />
      {pendingPaste && (
        <ConfirmModal
          title={`붙여넣은 명령 ${pendingPaste.length}개 실행`}
          message={`아래 명령을 차례로 실행합니다.\n\n${pendingPaste.join('\n')}`}
          confirmLabel="차례로 실행"
          onConfirm={confirmPaste}
          onCancel={cancelPaste}
        />
      )}
      {confirmCommand && <ConfirmModal title="명령 실행 확인" message={`다음 명령을 실행하시겠습니까?\n\n${confirmCommand}`} confirmLabel="실행" danger onConfirm={handleConfirmCommand} onCancel={handleCancelCommand} />}
    </div>
  )
}

export default Terminal
