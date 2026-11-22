/**
 * 前端 chunk 加载失败自愈。
 *
 * 背景：页面里的路由是懒加载的（`() => import('@/views/...')`），chunk 文件名带构建哈希。
 * 一旦在「页面已打开」的状态下发生了重新构建/升级（本项目甚至支持页面上点「一键升级」
 * 直接重建容器），旧的入口 HTML 仍指向旧哈希，而旧文件在新镜像里已经不存在：
 *   GET /assets/DockerManagerView-B3Jz72EC.js  → 404（被 SPA 兜底后变成 200 + text/html）
 * 浏览器于是抛出：
 *   Failed to fetch dynamically imported module / Expected a JavaScript-or-Wasm module
 *   script but the server responded with a MIME type of "text/html"
 * 现象就是「点左侧导航任意一项都白屏/卡住，强制刷新一下又正常」。
 *
 * 这里统一接管这类错误：自动刷新一次拉取新入口（同一标签页 15s 内只做一次，避免死循环），
 * 如果刷新后依旧失败，说明是真的故障，改为提示用户手动刷新。
 */
import type { Router } from 'vue-router'
import { useNotification } from '@/composables/useNotification'

const RELOAD_AT_KEY = 'lens:chunk-reload-at'
// 同一标签页内的自动刷新节流窗口：避免「刷新后仍然失败」时无限刷新
const RELOAD_GUARD_MS = 15_000

const CHUNK_ERROR_PATTERN =
  /Failed to fetch dynamically imported module|Importing a module script failed|Failed to load module script|error loading dynamically imported module|Unable to preload CSS|Loading chunk \S+ failed|MIME type of "text\/html"/i

// 页面存活期间只允许触发一次刷新（reload 是异步生效的，后续回调直接静默）
let reloading = false

function errorText(error: unknown): string {
  if (!error) return ''
  if (typeof error === 'string') return error
  const detail = error as { name?: string; message?: string; stack?: string }
  return [detail.name, detail.message, detail.stack].filter(Boolean).join(' ')
}

/** 判断是否为「资源已不存在/被改写成 HTML」这类 chunk 加载失败 */
export function isChunkLoadError(error: unknown): boolean {
  return CHUNK_ERROR_PATTERN.test(errorText(error))
}

function readLastReloadAt(): number {
  try {
    return Number(window.sessionStorage.getItem(RELOAD_AT_KEY)) || 0
  } catch {
    return 0
  }
}

function writeLastReloadAt(value: number) {
  try {
    window.sessionStorage.setItem(RELOAD_AT_KEY, String(value))
  } catch {
    /* 隐私模式下 sessionStorage 可能不可用，忽略即可 */
  }
}

/**
 * 尝试通过刷新页面拉取最新的入口 HTML。
 * @returns true 表示已经处理（刷新中/已刷新），false 表示处于节流窗口内、需要人工介入
 */
export function recoverFromChunkLoadError(): boolean {
  if (reloading) return true
  if (Date.now() - readLastReloadAt() < RELOAD_GUARD_MS) return false

  reloading = true
  writeLastReloadAt(Date.now())
  // 保留当前 URL，SPA 兜底会让刷新后仍停在原路由
  window.location.reload()
  return true
}

function recoverOrWarn(error: unknown) {
  if (!isChunkLoadError(error)) return
  if (recoverFromChunkLoadError()) return

  const { error: notifyError } = useNotification()
  notifyError('页面资源已更新，请手动刷新页面（Ctrl / ⌘ + F5）后再试')
}

/**
 * 安装 chunk 加载失败自愈：路由懒加载 + Vite 预加载 + 未捕获的 Promise。
 */
export function installChunkLoadRecovery(router: Router) {
  // vue-router：懒加载组件 import 失败会走 onError
  router.onError((error) => {
    recoverOrWarn(error)
  })

  // Vite：modulepreload / 动态 import 预加载失败时会派发该事件（必须 preventDefault，
  // 否则 Vite 会把错误再次抛出，控制台会多一条红色报错）
  window.addEventListener('vite:preloadError', (event: Event) => {
    event.preventDefault()
    recoverOrWarn((event as Event & { payload?: unknown }).payload ?? event)
  })

  // 兜底：其他方式触发的动态 import 失败
  window.addEventListener('unhandledrejection', (event) => {
    if (!isChunkLoadError(event.reason)) return
    event.preventDefault()
    recoverOrWarn(event.reason)
  })
}
