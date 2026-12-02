/**
 * 터미널 입력줄 편집 (FE-28).
 *
 * 서버는 한 줄 명령만 받으므로 입력줄은 브라우저가 편집한다. 예전에는 끝에 붙이기와
 * 지우기만 돼서 ←로 오타를 고칠 수 없었다(교차 리뷰 P1). 여기서는 키 하나를 받아
 * 새 줄·커서와 xterm 에 쓸 출력을 돌려주는 순수 함수만 둔다 — 화면 없이 테스트한다.
 *
 * 왼쪽 이동은 커서 이동(CSI D) 대신 `\b` 를 쓴다. 긴 명령이 줄바꿈된 상태에서 CSI D 는
 * 윗줄로 넘어가지 못하지만, reverse wraparound(DECSET 45)를 켠 `\b` 는 넘어간다.
 * 오른쪽 이동은 커서 아래 글자를 다시 써서 자연스럽게 줄을 넘긴다.
 *
 * 알려진 제한: 두 칸짜리 글자(한글)가 줄 끝 한 칸에 들어가지 못해 다음 줄로 넘어간 경우,
 * 그 빈 칸을 세지 않아 지운 뒤 커서가 한 칸 어긋날 수 있다. 명령은 대부분 ASCII 라 두었다.
 */

export interface LineState {
  line: string
  cursor: number
}

export interface EditResult extends LineState {
  /** xterm 에 쓸 문자열. 비어 있으면 아무것도 쓰지 않는다. */
  output: string
}

/** 한글·한자처럼 터미널에서 두 칸을 차지하는 글자. xterm 의 기본 폭 규칙과 맞춘다. */
const isWide = (char: string) => {
  const code = char.codePointAt(0) ?? 0
  return (
    (code >= 0x1100 && code <= 0x115f)
    || (code >= 0x2e80 && code <= 0xa4cf)
    || (code >= 0xac00 && code <= 0xd7a3)
    || (code >= 0xf900 && code <= 0xfaff)
    || (code >= 0xfe30 && code <= 0xfe4f)
    || (code >= 0xff00 && code <= 0xff60)
    || (code >= 0xffe0 && code <= 0xffe6)
  )
}

export const textWidth = (text: string) => Array.from(text).reduce((sum, char) => sum + (isWide(char) ? 2 : 1), 0)

const back = (columns: number) => '\b'.repeat(columns)

/** 커서 위치에 글자를 넣는다. 뒤에 있던 글자는 다시 그리고 커서를 제자리로 돌린다. */
export const insertText = ({ line, cursor }: LineState, text: string): EditResult => {
  const rest = line.slice(cursor)
  return {
    line: line.slice(0, cursor) + text + rest,
    cursor: cursor + text.length,
    output: text + rest + back(textWidth(rest)),
  }
}

/** 커서 앞 글자 하나를 지운다 (Backspace). */
export const deleteBackward = ({ line, cursor }: LineState): EditResult => {
  if (cursor === 0) return { line, cursor, output: '' }
  const removed = line.slice(cursor - 1, cursor)
  const rest = line.slice(cursor)
  const width = textWidth(removed)
  return {
    line: line.slice(0, cursor - 1) + rest,
    cursor: cursor - 1,
    output: back(width) + rest + ' '.repeat(width) + back(textWidth(rest) + width),
  }
}

/** 커서 위치의 글자를 지운다 (Delete). */
export const deleteForward = ({ line, cursor }: LineState): EditResult => {
  if (cursor >= line.length) return { line, cursor, output: '' }
  const removed = line.slice(cursor, cursor + 1)
  const rest = line.slice(cursor + 1)
  const width = textWidth(removed)
  return {
    line: line.slice(0, cursor) + rest,
    cursor,
    output: rest + ' '.repeat(width) + back(textWidth(rest) + width),
  }
}

export const moveLeft = ({ line, cursor }: LineState): EditResult =>
  cursor === 0
    ? { line, cursor, output: '' }
    : { line, cursor: cursor - 1, output: back(textWidth(line.slice(cursor - 1, cursor))) }

export const moveRight = ({ line, cursor }: LineState): EditResult =>
  cursor >= line.length
    ? { line, cursor, output: '' }
    : { line, cursor: cursor + 1, output: line.slice(cursor, cursor + 1) }

/** 줄 처음으로 (Home, Ctrl+A). */
export const moveHome = ({ line, cursor }: LineState): EditResult => ({
  line,
  cursor: 0,
  output: back(textWidth(line.slice(0, cursor))),
})

/** 줄 끝으로 (End, Ctrl+E). */
export const moveEnd = ({ line, cursor }: LineState): EditResult => ({
  line,
  cursor: line.length,
  output: line.slice(cursor),
})

/** 커서 앞을 지운다 (Ctrl+U). */
export const deleteToStart = ({ line, cursor }: LineState): EditResult => {
  if (cursor === 0) return { line, cursor, output: '' }
  const removedWidth = textWidth(line.slice(0, cursor))
  const rest = line.slice(cursor)
  return {
    line: rest,
    cursor: 0,
    output: back(removedWidth) + rest + ' '.repeat(removedWidth) + back(textWidth(rest) + removedWidth),
  }
}

/** 커서 앞 단어 하나를 지운다 (Ctrl+W). 앞쪽 공백과 단어를 함께 지운다. */
export const deleteWordBackward = ({ line, cursor }: LineState): EditResult => {
  const before = line.slice(0, cursor)
  const start = before.replace(/\S+\s*$/, '').length
  if (start === cursor) {
    // 커서 앞이 공백뿐이면 그 공백과 앞 단어를 지운다.
    const trimmed = before.replace(/\s+$/, '')
    const wordStart = trimmed.replace(/\S+$/, '').length
    if (wordStart === cursor) return { line, cursor, output: '' }
    return removeRange({ line, cursor }, wordStart)
  }
  return removeRange({ line, cursor }, start)
}

const removeRange = ({ line, cursor }: LineState, start: number): EditResult => {
  const removedWidth = textWidth(line.slice(start, cursor))
  const rest = line.slice(cursor)
  return {
    line: line.slice(0, start) + rest,
    cursor: start,
    output: back(removedWidth) + rest + ' '.repeat(removedWidth) + back(textWidth(rest) + removedWidth),
  }
}

/** 지금 줄을 화면에서 지우고 다른 줄로 바꾼다 (명령 이력 ↑/↓). */
export const replaceLine = ({ line, cursor }: LineState, next: string): EditResult => {
  const toEnd = line.slice(cursor)
  const width = textWidth(line)
  return {
    line: next,
    cursor: next.length,
    output: toEnd + back(width) + ' '.repeat(width) + back(width) + next,
  }
}

/**
 * 이력 검색 (Ctrl+R, FE-28). `before` 보다 앞(오래된 쪽)에서 query 를 포함하는 가장 최근 명령의
 * 위치를 돌려준다. 없으면 -1. query 가 비어 있으면 바로 앞 명령을 고른다.
 */
export const findHistoryMatch = (history: readonly string[], query: string, before: number): number => {
  for (let index = Math.min(before, history.length) - 1; index >= 0; index -= 1) {
    if (history[index].includes(query)) return index
  }
  return -1
}

/** 이력 검색 중 입력줄 자리에 보여 줄 문구. */
export const historySearchLabel = (query: string, match: string | null) =>
  match === null ? `(이력 검색 · 없음) '${query}': ` : `(이력 검색) '${query}': ${match}`

/** 후보들의 공통 접두사. */
export const commonPrefix = (items: readonly string[]): string => {
  if (items.length === 0) return ''
  let prefix = items[0]
  for (const item of items.slice(1)) {
    let length = 0
    while (length < prefix.length && length < item.length && prefix[length] === item[length]) length += 1
    prefix = prefix.slice(0, length)
  }
  return prefix
}

/**
 * Tab 자동완성 결과를 입력줄에 어떻게 반영할지 정한다 (bash 와 같은 손버릇).
 *
 * - 후보가 하나면 끝까지 채우고 공백을 붙인다. `deployment/` 처럼 `/` 로 끝나면 이어 칠 것이라 붙이지 않는다.
 * - 여럿이면 공통 접두사만큼 채운다. 더 채울 게 없으면 후보 목록을 보여 준다.
 *
 * `start` 는 서버가 알려준 바꿀 토큰의 시작 위치다. 그 뒤 글자로 시작하지 않는 후보는 버린다 —
 * 응답이 오는 사이 입력이 바뀌었으면 엉뚱한 글자를 끼워 넣지 않기 위해서다.
 */
export type CompletionPlan =
  | { kind: 'none' }
  | { kind: 'insert'; text: string }
  | { kind: 'list'; candidates: string[] }

export const planCompletion = (line: string, start: number, candidates: readonly string[]): CompletionPlan => {
  if (start < 0 || start > line.length) return { kind: 'none' }
  const token = line.slice(start)
  const matches = Array.from(new Set(candidates.filter((candidate) => candidate.startsWith(token))))
  if (matches.length === 0) return { kind: 'none' }
  if (matches.length === 1) {
    const [only] = matches
    const text = only.slice(token.length) + (only.endsWith('/') ? '' : ' ')
    return text ? { kind: 'insert', text } : { kind: 'none' }
  }
  const prefix = commonPrefix(matches)
  if (prefix.length > token.length) return { kind: 'insert', text: prefix.slice(token.length) }
  return { kind: 'list', candidates: matches }
}
