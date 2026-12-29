/// <reference types="vite/client" />

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<Record<string, never>, Record<string, never>, unknown>
  export default component
}

interface Window {
  electron?: {
    window: {
      close: () => void
      setEdited: (edited: boolean) => void
      minimize: () => void
      toggleMaximize: () => void
      isMaximized: () => Promise<boolean>
      onMaximizeChange: (callback: (isMaximized: boolean) => void) => void
      onConfirmQuit?: (callback: () => void) => () => void
      forceQuit?: () => Promise<void>
    }
    backend: {
      isReady: () => Promise<boolean>
      openDirectory: () => Promise<string>
      onReady: (callback: () => void) => () => void
    }
    console?: {
      open: (section?: string, characterId?: string) => Promise<void>
      focusChat?: () => Promise<void>
      onConfirmClose?: (callback: () => void) => () => void
      forceClose?: () => Promise<void>
      onNavigate: (callback: (section: string, characterId?: string) => void) => () => void
    }
    chat: {
      broadcast: (type: string, data: unknown) => void
      onBroadcast: (callback: (type: string, data: unknown) => void) => () => void
    }
    update: {
      check: () => Promise<{ current: string; latest: string; url: string } | null>
      openRelease: (url: string) => Promise<void>
    }
    localTts?: {
      get: () => Promise<{ config: { enabled: boolean; cwd: string; command: string }; status: { running: boolean; pid: number | null; lastError: string } }>
      save: (config: { enabled: boolean; cwd: string; command: string }) => Promise<{ config: { enabled: boolean; cwd: string; command: string }; status: { running: boolean; pid: number | null; lastError: string } }>
      start: () => Promise<{ running: boolean; pid: number | null; lastError: string }>
      stop: () => Promise<{ running: boolean; pid: number | null; lastError: string }>
    }
  }
}
