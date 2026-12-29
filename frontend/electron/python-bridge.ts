/** Electron 持有 V2 的标准输入管道，退出时关闭写端，交给 Uvicorn 收尾。 */
import { spawn, type ChildProcess } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import path from 'node:path'
import { createServer } from 'node:net'
import fs from 'node:fs'
import { setTimeout as delay } from 'node:timers/promises'
import { app } from 'electron'
import { backendOrigin, backendPort } from './backend-address'

export function getBackendDirectory(): string {
  const override = process.env.RNA_BACKEND_DIR?.trim()
  if (override) return path.resolve(override)
  if (!app.isPackaged) return path.resolve(__dirname, '..', '..', 'backend_v2')

  // 便携版可以将 V2 放在 exe 同级或上一级，并沿用发行目录名 backend。
  const directory = path.dirname(app.getPath('exe'))
  for (const parent of [directory, path.dirname(directory)]) {
    for (const name of ['backend_v2', 'backend']) {
      const candidate = path.join(parent, name)
      if (fs.existsSync(path.join(candidate, 'app', 'main.py'))) return candidate
    }
  }
  throw new Error('没有找到 V2 后端目录，请检查安装包。')
}

export class PythonBridge {
  private child: ChildProcess | null = null
  private healthy = false
  private token: string | null = null

  get ready(): boolean {
    return this.healthy && this.child !== null
  }

  get apiToken(): string | null {
    return this.token
  }

  async start(): Promise<void> {
    const cwd = getBackendDirectory()
    const entry = path.join(cwd, 'server.py')
    if (!fs.existsSync(entry) || !fs.existsSync(path.join(cwd, 'app', 'main.py'))) {
      throw new Error('请检查 V2 后端目录：' + cwd)
    }
    const python = path.join(cwd, '.venv', 'Scripts', 'python.exe')
    if (!fs.existsSync(python)) throw new Error('请先运行安装依赖.bat，为新版后端创建独立环境。')

    // 已有同版本实例也不能当作本次启动的子进程。
    await new Promise<void>((resolve, reject) => {
      const probe = createServer()
      probe.once('error', () => reject(new Error('无法使用本地端口 ' + backendPort + '，请检查是否已启动后端。')))
      probe.listen(backendPort, '127.0.0.1', () => probe.close(() => resolve()))
    })
    // 每次启动生成独立临时令牌，仅通过子进程环境变量传给后端，不写入 .env。
    const token = randomBytes(32).toString('hex')
    this.token = token
    const child = spawn(python, [entry, '--desktop'], {
      cwd, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
      env: {
        ...process.env,
        RNA_V2_PORT: String(backendPort),
        RNA_V2_API_TOKEN: token,
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
      },
    })
    this.child = child
    child.stdout?.on('data', data => console.log('[python]', data.toString().trim()))
    child.stderr?.on('data', data => console.error('[python]', data.toString().trim()))
    child.stdin?.on('error', error => console.warn('[python] 输入管道已关闭', error))
    let failure: Error | undefined
    child.once('error', error => { failure = error })
    child.once('close', code => {
      if (this.child === child) {
        this.healthy = false
        this.child = null
        this.token = null
      }
      console.log('[python] 进程退出', code)
    })

    // 首次启动包含建表和本地分词器加载，给冷启动留足时间。
    const deadline = Date.now() + 60000
    while (Date.now() < deadline) {
      if (failure) throw failure
      if (this.child !== child) throw new Error('V2 启动失败，请检查端口和数据目录是否被占用。')
      const response = await fetch(backendOrigin + '/health', {
        signal: AbortSignal.timeout(2000), redirect: 'error',
      }).catch(() => null)
      if (response?.ok) {
        const health = await response.json() as { status?: string; backend_version?: number }
        if (health.status !== 'ok' || health.backend_version !== 2) {
          throw new Error('本地端口上运行的服务与 V2 不兼容。')
        }
        if (this.child !== child) throw new Error('V2 已退出。')
        this.healthy = true
        return
      }
      await response?.body?.cancel()
      await delay(500)
    }
    throw new Error('等待 V2 健康检查超时。')
  }

  async stop(): Promise<void> {
    const child = this.child
    this.healthy = false
    this.token = null
    if (!child) return
    await new Promise<void>(resolve => {
      const timer = setTimeout(() => {
        if (child.exitCode !== null || child.signalCode !== null) return
        console.error('[python] 等待 V2 退出超时，强制结束子进程')
        child.kill('SIGKILL')
      }, 30000)
      child.once('close', () => {
        clearTimeout(timer)
        resolve()
      })
      child.stdin?.end()
    })
  }
}


