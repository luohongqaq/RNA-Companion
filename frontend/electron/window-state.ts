/**
 * 窗口状态持久化 — 保存/恢复窗口位置、尺寸
 *
 * 使用 JSON 文件存储在 Electron userData 目录下，
 * 独立于 Python 后端的 app.yaml，避免读写冲突。
 *
 * 持久化内容：
 * - chatWindow: { x, y, width, height }
 */
import { app, screen } from 'electron'
import path from 'node:path'
import fs from 'node:fs'

/** 窗口状态数据结构 */
export interface WindowState {
  x: number
  y: number
  width: number
  height: number
}

/** 所有窗口的状态集合 */
export interface AllWindowState {
  chat: WindowState
  console: WindowState
}

/** 首次启动按工作区居中。给任务栏和窗口边缘留出空间，聊天场景保持 16:9。 */
function defaultWindows(): AllWindowState {
  const area = screen.getPrimaryDisplay().workArea
  function centered(width: number, height: number): WindowState {
    const scale = Math.min(1, area.width * 0.94 / width, area.height * 0.94 / height)
    width = Math.round(width * scale)
    height = Math.round(height * scale)
    return {
      x: area.x + Math.floor((area.width - width) / 2),
      y: area.y + Math.floor((area.height - height) / 2),
      width, height,
    }
  }
  return { chat: centered(1280, 720), console: centered(1180, 780) }
}

/** 状态文件路径 */
function getStatePath(): string {
  return path.join(app.getPath('userData'), 'window-state.json')
}

/** 当前缓存的完整状态 */
let cachedState: AllWindowState | null = null

/** 防抖定时器 */
let saveTimer: NodeJS.Timeout | null = null

/** 保存防抖延迟 */
const SAVE_DEBOUNCE_MS = 500

/**
 * 加载窗口状态（启动时调用）
 * 读取失败时返回默认值
 */
export function loadWindowState(): AllWindowState {
  // 另一窗口可能在防抖写盘前打开，优先读内存中的最新尺寸。
  if (cachedState) return cachedState
  const defaults = defaultWindows()
  try {
    const filePath = getStatePath()
    if (!fs.existsSync(filePath)) {
      return defaults
    }

    const raw = fs.readFileSync(filePath, 'utf-8')
    const parsed = JSON.parse(raw) as Partial<AllWindowState>

    // 合并默认值，确保字段完整
    const state: AllWindowState = {
      chat: { ...defaults.chat, ...parsed.chat },
      console: { ...defaults.console, ...parsed.console },
    }

    cachedState = state
    return state
  } catch (err) {
    console.error('[window-state] 加载失败:', err)
    return defaults
  }
}

/**
 * 更新单个窗口的状态（触发防抖保存）
 * @param key 窗口标识
 * @param partial 新的状态字段
 */
export function updateWindowState(
  key: keyof AllWindowState,
  partial: Partial<WindowState>
): void {
  if (!cachedState) {
    cachedState = loadWindowState()
  }
  cachedState[key] = { ...cachedState[key], ...partial }
  scheduleSave()
}

/**
 * 立即保存当前状态到磁盘
 * 退出时调用
 */
export function saveWindowStateNow(): void {
  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
  }
  if (!cachedState) return
  doSave()
}

/**
 * 防抖保存
 */
function scheduleSave(): void {
  if (saveTimer) clearTimeout(saveTimer)
  saveTimer = setTimeout(() => {
    saveTimer = null
    doSave()
  }, SAVE_DEBOUNCE_MS)
}

/** 实际写入文件 */
function doSave(): void {
  if (!cachedState) return
  try {
    const filePath = getStatePath()
    const dir = path.dirname(filePath)
    if (!fs.existsSync(dir)) {
      fs.mkdirSync(dir, { recursive: true })
    }
    fs.writeFileSync(filePath, JSON.stringify(cachedState, null, 2), 'utf-8')
  } catch (err) {
    console.error('[window-state] 保存失败:', err)
  }
}
