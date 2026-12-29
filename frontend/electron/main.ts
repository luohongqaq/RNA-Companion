/**
 * Electron 主进程入口
 *
 * 职责：
 * 1. 启动 Python 后端子进程（python-bridge）
 * 2. 创建主界面 BrowserWindow（左场景 + 右聊天），启动显示
 * 3. 窗口控制 IPC（最小化/最大化/关闭）
 * 4. 系统托盘：图标 + 菜单（显示/隐藏、退出），双击切换显隐
 * 5. 退出时优雅终止 Python 进程并销毁托盘
 */
import { app, BrowserWindow, dialog, ipcMain, nativeImage, net, protocol, session, shell } from 'electron'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { backendOrigin } from './backend-address'
import { PythonBridge, getBackendDirectory } from './python-bridge'
import { LocalTtsManager, type LocalTtsConfig } from './local-tts'
import { createTray, destroyTray } from './tray'
import {
  loadWindowState,
  updateWindowState,
  saveWindowStateNow,
} from './window-state'

/** 生产环境页面来源：app://rna；file:// 页面的 Origin 是 null，后端 CORS 无法放行 */
const APP_SCHEME = 'app'
const APP_HOST = 'rna'
const DIST_DIR = path.join(__dirname, '..', 'dist')

/** 发布仓库地址（owner/repo）：用于检查 GitHub Releases 最新版本与打开发布页。 */
const UPDATE_REPO_SLUG = 'luohongqaq/RNA-Companion'

interface UpdateInfo {
  current: string
  latest: string
  url: string
}

/** 按 数字段 逐段比较语义化版本；left 更新返回正数。 */
function compareVersions(left: string, right: string): number {
  const toParts = (value: string) => value.split('.').map(part => Number.parseInt(part, 10) || 0)
  const leftParts = toParts(left)
  const rightParts = toParts(right)
  const length = Math.max(leftParts.length, rightParts.length)
  for (let index = 0; index < length; index += 1) {
    const diff = (leftParts[index] ?? 0) - (rightParts[index] ?? 0)
    if (diff !== 0) return diff
  }
  return 0
}

/** 查询 GitHub Releases 最新版本；仓库未配置、离线或无新版时返回 null。 */
async function queryLatestRelease(): Promise<UpdateInfo | null> {
  const response = await net.fetch(`https://api.github.com/repos/${UPDATE_REPO_SLUG}/releases/latest`, {
    headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'RNA-Companion' },
    signal: AbortSignal.timeout(8000),
  })
  if (!response.ok) return null
  const release = (await response.json()) as { tag_name?: string; html_url?: string; draft?: boolean; prerelease?: boolean }
  const latest = release.tag_name?.replace(/^v/, '')
  if (!latest || release.draft || release.prerelease) return null
  const current = app.getVersion()
  if (compareVersions(latest, current) <= 0) return null
  return { current, latest, url: release.html_url ?? `https://github.com/${UPDATE_REPO_SLUG}/releases/latest` }
}

// 必须在 app ready 之前声明；standard 让协议拥有正常 Origin，secure 使其成为安全上下文，
// supportFetchAPI/corsEnabled 允许页面内 fetch 跨源请求后端。
protocol.registerSchemesAsPrivileged([
  {
    scheme: APP_SCHEME,
    privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
  },
])

/** 把 app://rna/<路径> 映射到 dist 目录下的文件 */
function registerAppProtocol(): void {
  const root = path.resolve(DIST_DIR)
  protocol.handle(APP_SCHEME, (request) => {
    const url = new URL(request.url)
    if (url.host !== APP_HOST) {
      return new Response('Not Found', { status: 404 })
    }
    let relativePath = decodeURIComponent(url.pathname)
    if (relativePath === '/' || relativePath === '') {
      relativePath = '/index.html'
    }
    const target = path.resolve(DIST_DIR, '.' + relativePath)
    // 防止 app://rna/../../ 越出 dist 目录
    if (target !== root && !target.startsWith(root + path.sep)) {
      return new Response('Forbidden', { status: 403 })
    }
    return net.fetch(pathToFileURL(target).toString())
  })
}

const pythonBridge = new PythonBridge()
const localTts = new LocalTtsManager()

function openConsoleWindow(section?: string, characterId?: string): void {
  const params = new URLSearchParams({ view: 'console' })
  if (section) params.set('section', section)
  if (characterId) params.set('characterId', characterId)
  const query = params.toString()

  if (consoleWindow && !consoleWindow.isDestroyed()) {
    if (consoleWindow.isMinimized()) consoleWindow.restore()
    consoleWindow.show()
    consoleWindow.focus()
    if (section || characterId) {
      consoleWindow.webContents.send('console:navigate', section ?? 'settings', characterId)
    }
    return
  }

  const savedState = loadWindowState()
  consoleWindow = createWindow(`/?${query}`, `index.html?${query}`, {
    x: savedState.console.x,
    y: savedState.console.y,
    width: savedState.console.width,
    height: savedState.console.height,
    minWidth: 920,
    minHeight: 620,
    title: 'RNA Companion · 设置',
    frame: false,
    icon: getAppIcon(),
    autoHideMenuBar: true,
    backgroundColor: '#F6F9FC',
  })
  rememberWindowBounds(consoleWindow, 'console')
  bindMaximizeEvents(consoleWindow)
  consoleWindow.on('close', (event) => {
    if (isQuitting || !hasConsoleUnsavedEdits || !consoleWindow || consoleWindow.isDestroyed()) return
    event.preventDefault()
    consoleWindow.webContents.send('console:confirm-close')
  })
  consoleWindow.on('closed', () => {
    hasConsoleUnsavedEdits = false
    consoleWindow = null
  })
}

/**
 * 在主进程层为发往本机后端的请求统一注入临时 Bearer Token。
 *
 * 这样 fetch、EventSource（SSE）和 <img> 等无法或不便自定义请求头的请求
 * 都能自动通过鉴权，且令牌不会暴露到渲染进程 JS 上下文中。
 */
function registerBackendAuthHeader(): void {
  const urls = [`${backendOrigin}/*`]
  const devServerUrl = process.env.VITE_DEV_SERVER_URL
  if (devServerUrl) {
    // 开发模式下渲染进程请求 Vite 代理，再由代理转发到后端。
    urls.push(`${new URL(devServerUrl).origin}/api/*`)
  }
  session.defaultSession.webRequest.onBeforeSendHeaders({ urls }, (details, callback) => {
    const token = pythonBridge.apiToken
    if (token && details.method !== 'OPTIONS') {
      delete details.requestHeaders.authorization
      details.requestHeaders.Authorization = `Bearer ${token}`
    }
    callback({ requestHeaders: details.requestHeaders })
  })
}

/** 窗口引用 */
let chatWindow: BrowserWindow | null = null
let consoleWindow: BrowserWindow | null = null
let hasUnsavedEdits = false
let hasConsoleUnsavedEdits = false
ipcMain.on('window:edited', (event, edited: boolean) => {
  if (event.sender === chatWindow?.webContents) hasUnsavedEdits = edited === true
  if (event.sender === consoleWindow?.webContents) hasConsoleUnsavedEdits = edited === true
})

/** 应用图标路径 — 开发期从 assets/icon，生产期从 resourcesPath */
function getIconPath(): string {
  return app.isPackaged
    ? path.join(process.resourcesPath, 'icon', 'icon.png')
    : path.join(__dirname, '..', 'assets', 'icon', 'icon.png')
}

/** 应用图标 nativeImage（供 BrowserWindow 和 Windows 任务栏使用） */
function getAppIcon(): Electron.NativeImage {
  return nativeImage.createFromPath(getIconPath())
}

// Windows 任务栏图标：设置 AppUserModelID
if (process.platform === 'win32') {
  app.setAppUserModelId('com.rna.companion')
}

/** 记住手动调整后的普通窗口，避免最大化时覆盖原先的宽高。 */
function rememberWindowBounds(win: BrowserWindow, key: 'chat' | 'console'): void {
  const saveBounds = () => {
    if (!win.isDestroyed()) updateWindowState(key, win.getNormalBounds())
  }
  win.on('move', saveBounds)
  win.on('resize', saveBounds)
}

/** 为窗口绑定最大化状态变化推送（渲染进程监听以更新按钮图标） */
function bindMaximizeEvents(win: BrowserWindow): void {
  win.on('maximize', () => {
    win.webContents.send('window:maximize-changed', true)
  })
  win.on('unmaximize', () => {
    win.webContents.send('window:maximize-changed', false)
  })
}

/**
 * 创建一个 BrowserWindow
 * @param devPath  开发模式下加载的路径（相对 Vite dev server URL）
 * @param prodFile 生产模式下加载的文件名
 * @param options  BrowserWindow 额外配置
 */
function createWindow(
  devPath: string,
  prodFile: string,
  options: Electron.BrowserWindowConstructorOptions
): BrowserWindow {
  const win = new BrowserWindow({
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
    ...options,
  })

  const devServerUrl = process.env.VITE_DEV_SERVER_URL

  if (devServerUrl) {
    const url = new URL(devPath, devServerUrl).toString()
    win.loadURL(url).catch((err) => console.error(`[main] loadURL 失败 (${devPath}):`, err))
  } else {
    // 生产环境走自定义协议，页面 Origin 为 app://rna，后端 CORS 已放行该来源
    win.loadURL(`${APP_SCHEME}://${APP_HOST}/${prodFile}`)
      .catch((err) => console.error(`[main] loadURL 失败 (app://${APP_HOST}/${prodFile}):`, err))
  }

  return win
}

app.whenReady().then(async () => {
  // 关联便携版 exe 的图标：Windows 任务栏/通知按 AppUserModelID 取图标
  if (app.isPackaged) app.setAppUserModelId('com.rna.companion')

  // 自定义协议处理器必须先于窗口加载注册
  registerAppProtocol()
  // 为发往本机后端的请求注入启动时生成的临时访问令牌
  registerBackendAuthHeader()

  // ===== 通用窗口控制 IPC =====
  ipcMain.on('window:close', (event) => {
    BrowserWindow.fromWebContents(event.sender)?.close()
  })
  ipcMain.on('window:minimize', (event) => {
    BrowserWindow.fromWebContents(event.sender)?.minimize()
  })
  // 切换最大化/还原
  ipcMain.on('window:toggle-maximize', (event) => {
    const win = BrowserWindow.fromWebContents(event.sender)
    if (!win) return
    if (win.isMaximized()) {
      win.unmaximize()
    } else {
      win.maximize()
    }
  })
  // 查询当前是否最大化
  ipcMain.handle('window:is-maximized', (event) => {
    const win = BrowserWindow.fromWebContents(event.sender)
    return win ? win.isMaximized() : false
  })
  ipcMain.handle('backend:is-ready', () => pythonBridge.ready)
  ipcMain.handle('backend:open-directory', () => shell.openPath(getBackendDirectory()))
  ipcMain.handle('console:open', (_event, section?: unknown, characterId?: unknown) => {
    const safeSection = typeof section === 'string' ? section : undefined
    const safeCharacterId = typeof characterId === 'string' ? characterId : undefined
    openConsoleWindow(safeSection, safeCharacterId)
  })
  ipcMain.handle('console:force-close', () => {
    hasConsoleUnsavedEdits = false
    if (consoleWindow && !consoleWindow.isDestroyed()) consoleWindow.destroy()
  })
  ipcMain.handle('chat:focus', () => {
    if (!chatWindow || chatWindow.isDestroyed()) return
    if (chatWindow.isMinimized()) chatWindow.restore()
    chatWindow.show()
    chatWindow.focus()
  })
  // 应用更新检查：渲染进程启动后与每 12 小时各调用一次；失败静默返回 null
  ipcMain.handle('update:check', async () => {
    try {
      return await queryLatestRelease()
    } catch {
      return null
    }
  })
  // 仅放行 https，用系统默认浏览器打开发布页
  ipcMain.handle('update:open-release', (event, url: unknown) => {
    if (typeof url === 'string' && url.startsWith('https://')) return shell.openExternal(url)
    return undefined
  })
  // 可选的本地 TTS 子进程托管（默认关闭）
  ipcMain.handle('local-tts:get', () => ({ config: localTts.loadConfig(), status: localTts.getStatus() }))
  ipcMain.handle('local-tts:save', (_event, next: Partial<LocalTtsConfig>) => ({
    config: localTts.saveConfig(next),
    status: localTts.getStatus(),
  }))
  ipcMain.handle('local-tts:start', () => localTts.start(true))
  ipcMain.handle('local-tts:stop', () => localTts.stop())
  ipcMain.handle('app:force-quit', () => {
    allowUnsavedQuit = true
    app.quit()
  })

  // 主进程在聊天窗口与管理台窗口之间转发广播事件
  ipcMain.on('chat:broadcast', (event, type: string, data: unknown) => {
    for (const win of [chatWindow, consoleWindow]) {
      if (!win || win.isDestroyed() || win.webContents.id === event.sender.id) continue
      win.webContents.send('chat:broadcast', type, data)
    }
  })

  // ===== 窗口状态持久化 IPC =====
  // 加载保存的窗口状态
  const savedState = loadWindowState()

  // 1. 主界面窗口：左场景 + 右聊天，立即显示（加载进度由前端遮罩层展示）
  chatWindow = createWindow('/', 'index.html', {
    x: savedState.chat.x,
    y: savedState.chat.y,
    width: savedState.chat.width,
    height: savedState.chat.height,
    title: 'RNA Companion',
    frame: false,
    icon: getAppIcon(),
    autoHideMenuBar: true,
    backgroundColor: '#F6F9FC',
  })
  bindMaximizeEvents(chatWindow)
  // 关闭时隐藏而非销毁，便于从托盘重新打开
  chatWindow.on('close', (e) => {
    e.preventDefault()
    chatWindow?.hide()
  })
  rememberWindowBounds(chatWindow, 'chat')

  // 2. 系统托盘：图标 + 菜单（显示/隐藏、退出），双击切换显隐
  createTray([chatWindow])

  // 3. 异步启动 Python 后端（若开启了本地 TTS 托管，同步异步拉起，不阻塞主界面）
  localTts.start()
  console.log('[main] 正在启动 Python 后端...')
  //    主界面等待健康检查通过后再加载数据
  console.log('[main] 正在启动 Python 后端...')
  pythonBridge
    .start()
    .then(() => {
      if (isQuitting) return
      if (chatWindow && !chatWindow.isDestroyed()) chatWindow.webContents.send('backend:ready')
      if (consoleWindow && !consoleWindow.isDestroyed()) consoleWindow.webContents.send('backend:ready')
      console.log('[main] Python 后端已就绪 ✓')
    })
    .catch((err) => {
      if (isQuitting) return
      console.error('[main] Python 后端启动失败:', err)
      dialog.showErrorBox('无法启动 V2 后端', String(err))
      app.quit()
    })
}).catch((err) => {
  console.error('[main] 应用初始化失败:', err)
})

// 退出时优雅终止 Python 进程
let isQuitting = false
let allowUnsavedQuit = false

/** 创建关闭程序时的数据整理提示小窗口（昼夜与开屏插画保持一致） */
function createShutdownOverlay(): BrowserWindow | null {
  const hour = new Date().getHours()
  const isNight = hour < 6 || hour >= 18
  const fileName = isNight ? 'startup-night.jpg' : 'startup-day.jpg'
  let bgDataUrl = ''
  try {
    const assetPath = path.join(__dirname, '..', 'src', 'chat', 'assets', fileName)
    bgDataUrl = `data:image/jpeg;base64,${readFileSync(assetPath).toString('base64')}`
  } catch { /* 打包环境缺少源码路径时回退纯渐变背景 */ }

  const overlay = new BrowserWindow({
    width: 360,
    height: 156,
    frame: false,
    resizable: false,
    minimizable: false,
    maximizable: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    transparent: true,
    focusable: false,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
    },
  })

  // 居中显示
  overlay.center()

  const fallbackBg = isNight
    ? 'linear-gradient(135deg, #0f1d3e 0%, #1a2d57 100%)'
    : 'linear-gradient(135deg, #eaf2fc 0%, #d8e7f8 100%)'
  const cardBg = bgDataUrl
    ? `url("${bgDataUrl}") right center / cover no-repeat`
    : fallbackBg
  const scrim = isNight
    ? 'linear-gradient(90deg, rgba(11, 22, 50, 0.88) 0%, rgba(11, 22, 50, 0.62) 56%, rgba(11, 22, 50, 0.14) 100%)'
    : 'linear-gradient(90deg, rgba(244, 248, 255, 0.9) 0%, rgba(244, 248, 255, 0.66) 56%, rgba(244, 248, 255, 0.14) 100%)'
  const titleColor = isNight ? '#f4f7ff' : '#22324d'
  const subColor = isNight ? '#c8d4ee' : '#4f6484'
  const borderColor = isNight ? 'rgba(255, 223, 156, 0.28)' : 'rgba(255, 255, 255, 0.92)'
  const spinTrack = isNight ? 'rgba(255, 255, 255, 0.18)' : 'rgba(79, 104, 144, 0.2)'
  const spinTop = isNight ? '#ffdf9c' : '#4b89d8'
  const spinRight = isNight ? '#7ea3e0' : '#f0c97a'
  const subText = isNight ? '灯要关上啦，稍候片刻…' : '收好桌面，稍候片刻…'

  // 内联 HTML — 不依赖外部文件，避免打包路径问题
  const html = `<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body {
    width: 360px;
    height: 156px;
    overflow: hidden;
    background: transparent;
    font-family: "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif;
    user-select: none;
  }
  .card {
    position: relative;
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    justify-content: center;
    gap: 8px;
    padding: 24px 28px;
    border-radius: 18px;
    border: 1px solid ${borderColor};
    background: ${cardBg};
    box-shadow: 0 16px 40px rgba(10, 16, 36, 0.28);
    overflow: hidden;
  }
  .card::before {
    content: "";
    position: absolute;
    inset: 0;
    background: ${scrim};
    pointer-events: none;
  }
  .content {
    position: relative;
    z-index: 1;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }
  .spinner {
    width: 24px;
    height: 24px;
    border-radius: 50%;
    border: 2.5px solid ${spinTrack};
    border-top-color: ${spinTop};
    border-right-color: ${spinRight};
    animation: spin 0.9s cubic-bezier(.45,.15,.55,.85) infinite;
    margin-bottom: 2px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .title {
    font-size: 15px;
    font-weight: 600;
    letter-spacing: 0.05em;
    color: ${titleColor};
  }
  .sub {
    font-size: 12px;
    color: ${subColor};
    letter-spacing: 0.03em;
  }
</style>
</head>
<body>
  <div class="card">
    <div class="content">
      <div class="spinner"></div>
      <div class="title">正在整理数据</div>
      <div class="sub">${subText}</div>
    </div>
  </div>
</body>
</html>`

  overlay.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html))
  overlay.setIgnoreMouseEvents(true)
  return overlay
}

app.on('before-quit', (event) => {
  event.preventDefault()
  if (isQuitting) return
  if (!allowUnsavedQuit && (hasUnsavedEdits || hasConsoleUnsavedEdits)) {
    const promptWindow = hasConsoleUnsavedEdits && consoleWindow && !consoleWindow.isDestroyed()
      ? consoleWindow
      : chatWindow
    if (promptWindow && !promptWindow.isDestroyed()) {
      promptWindow.show()
      promptWindow.focus()
      promptWindow.webContents.send('app:confirm-quit')
      return
    }
  }
  isQuitting = true
  console.log('[main] 正在关闭 Python 后端...')

  // 显示数据整理提示窗口
  const overlay = createShutdownOverlay()

  // 立即保存窗口状态（跳过防抖延迟）
  saveWindowStateNow()
  destroyTray()
  // 先断开页面的 SSE 长连接，避免 Uvicorn 等待客户端退出。
  if (consoleWindow && !consoleWindow.isDestroyed()) consoleWindow.destroy()
  chatWindow?.destroy()
  Promise.allSettled([pythonBridge.stop(), localTts.stop()])
    .then(results => {
      for (const item of results) {
        if (item.status === 'rejected') console.error('[main] 子进程停止失败:', item.reason)
      }
    })
    .finally(() => {
      // 销毁提示窗口后退出
      if (overlay && !overlay.isDestroyed()) {
        overlay.destroy()
      }
      app.exit(0)
    })
})

// macOS: 点击 dock 图标时重新创建窗口
app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) {
    const savedState = loadWindowState()
    chatWindow = createWindow('/', 'index.html', {
      x: savedState.chat.x,
      y: savedState.chat.y,
      width: savedState.chat.width,
      height: savedState.chat.height,
      title: 'RNA Companion',
      frame: false,
      icon: getAppIcon(),
      autoHideMenuBar: true,
    })
    rememberWindowBounds(chatWindow, 'chat')
    bindMaximizeEvents(chatWindow)
  }
})
