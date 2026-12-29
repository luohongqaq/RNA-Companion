// 开发时走 Vite 代理，打包后使用 Electron 启动的回环端口。
const base = import.meta.env.DEV ? '' : import.meta.env.VITE_BACKEND_ORIGIN
export const endpoint = (path: string) => base + '/api/v1' + path
export const assetUrl = (url: string) => url.startsWith('/') ? base + url : url
export const segment = encodeURIComponent

export interface RequestOptions {
  signal?: AbortSignal
  timeoutMs?: number | null
}
interface Request extends RequestOptions {
  cache?: RequestCache
  method?: string
  body?: unknown
  query?: Record<string, string | number | null | undefined>
}
interface Failure {
  code?: string
  detail?: unknown
  errors?: { loc: (string | number)[]; type: string }[] | null
}

export class ApiError extends Error {
  readonly code: string
  readonly detail: unknown
  readonly errors: Failure['errors']
  constructor(readonly status: number, failure: Failure, readonly requestId: string | null) {
    super(typeof failure.detail === 'string' ? failure.detail : '请求失败（' + status + '）')
    this.name = 'ApiError'
    this.code = failure.code ?? 'http_error'
    this.detail = failure.detail
    this.errors = failure.errors
  }
}

export function queryString(query: Request['query']) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value != null) params.set(key, String(value))
  }
  return params.size ? '?' + params.toString() : ''
}

// 请求层不自动重发写操作。超时后是否复用幂等标识由调用方决定。
export async function fetchResponse(path: string, options: Request) {
  const { method = 'GET', body, signal, timeoutMs = 30000 } = options
  const timeout = timeoutMs === null ? undefined : AbortSignal.timeout(timeoutMs)
  const url = path === '/health' ? base + path : endpoint(path)
  const response = await fetch(url + queryString(options.query), {
    method,
    cache: options.cache,
    signal: signal && timeout ? AbortSignal.any([signal, timeout]) : signal ?? timeout,
    body: body instanceof FormData ? body : JSON.stringify(body),
    headers: body === undefined || body instanceof FormData ? undefined : { 'Content-Type': 'application/json' },
  })
  if (!response.ok) {
    const failure = await response.json().catch(() => null)
    throw new ApiError(response.status, failure ?? {}, response.headers.get('X-Request-ID'))
  }
  return response
}

export async function request<T>(path: string, options: Request = {}): Promise<T> {
  const response = await fetchResponse(path, options)
  if (response.status === 204) return undefined as T
  return response.json()
}
