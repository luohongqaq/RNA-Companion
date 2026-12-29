/**
 * 可选的本地 TTS 子进程托管。
 *
 * 默认关闭；开启后随应用启动用户配置的本地语音命令（如 GPT-SoVITS api_v2.py），
 * 退出应用时按进程树干净终止，避免显存常驻泄漏。
 */
import { app } from 'electron'
import { spawn, type ChildProcess } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import path from 'node:path'

export interface LocalTtsConfig {
  enabled: boolean
  cwd: string
  command: string
}

export interface LocalTtsStatus {
  running: boolean
  pid: number | null
  lastError: string
}

const DEFAULT_CONFIG: LocalTtsConfig = {
  enabled: false,
  cwd: '',
  command: '',
}

export class LocalTtsManager {
  private process: ChildProcess | null = null
  private lastError = ''

  private get configPath(): string {
    return path.join(app.getPath('userData'), 'local-tts.json')
  }

  loadConfig(): LocalTtsConfig {
    try {
      const text = readFileSync(this.configPath, 'utf-8').replace(/^\uFEFF/, '')
      const raw = JSON.parse(text) as Partial<LocalTtsConfig>
      return {
        enabled: raw.enabled === true,
        cwd: typeof raw.cwd === 'string' ? raw.cwd : '',
        command: typeof raw.command === 'string' ? raw.command : '',
      }
    } catch {
      return { ...DEFAULT_CONFIG }
    }
  }

  saveConfig(next: Partial<LocalTtsConfig>): LocalTtsConfig {
    const config: LocalTtsConfig = {
      enabled: next.enabled === true,
      cwd: typeof next.cwd === 'string' ? next.cwd.trim() : '',
      command: typeof next.command === 'string' ? next.command.trim() : '',
    }
    writeFileSync(this.configPath, JSON.stringify(config, null, 2), 'utf-8')
    return config
  }

  getStatus(): LocalTtsStatus {
    const running = this.process !== null && this.process.exitCode === null && !this.process.killed
    return {
      running,
      pid: running ? (this.process?.pid ?? null) : null,
      lastError: this.lastError,
    }
  }

  start(force = false): LocalTtsStatus {
    const config = this.loadConfig()
    if (!force && !config.enabled) return this.getStatus()
    if (this.getStatus().running) return this.getStatus()
    if (!config.command.trim()) {
      this.lastError = '请先填写本地语音启动命令'
      return this.getStatus()
    }
    this.lastError = ''
    try {
      const child = spawn(config.command, {
        cwd: config.cwd || undefined,
        shell: true,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
        // 强制子进程使用 UTF-8 输出，避免 Windows 下中文/日文日志在 Electron 控制台变乱码。
        env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
      })
      child.stdout?.on('error', () => { /* 忽略子进程日志管道异常 */ })
      child.stderr?.on('error', () => { /* 忽略子进程日志管道异常 */ })
      child.stdout?.on('data', chunk => {
        console.log('[local-tts]', String(chunk).trimEnd())
      })
      child.stderr?.on('data', chunk => {
        console.warn('[local-tts]', String(chunk).trimEnd())
      })
      child.on('error', err => {
        this.lastError = err.message
        this.process = null
      })
      child.on('exit', (code, signal) => {
        console.log(`[local-tts] 进程退出 code=${code} signal=${signal}`)
        if (code && code !== 0 && !this.lastError) {
          this.lastError = `进程异常退出（代码 ${code}）`
        }
        if (this.process === child) this.process = null
      })
      this.process = child
    } catch (err) {
      this.lastError = err instanceof Error ? err.message : String(err)
      this.process = null
    }
    return this.getStatus()
  }

  stop(): Promise<LocalTtsStatus> {
    const child = this.process
    this.process = null
    if (!child || child.exitCode !== null || child.pid === undefined) {
      return Promise.resolve(this.getStatus())
    }
    const pid = child.pid
    return new Promise(resolve => {
      if (process.platform === 'win32') {
        // Windows 下用 taskkill 按进程树结束，确保 shell 拉起的 python 子进程一起退出。
        const killer = spawn('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true })
        killer.on('close', () => resolve(this.getStatus()))
        killer.on('error', () => {
          try { child.kill() } catch { /* 已退出忽略 */ }
          resolve(this.getStatus())
        })
      } else {
        try { child.kill('SIGTERM') } catch { /* 已退出忽略 */ }
        resolve(this.getStatus())
      }
    })
  }
}
