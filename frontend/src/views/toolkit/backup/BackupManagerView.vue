<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { backupApi } from '@/api/backup'
import type { BackupTask, BackupHistory, PathBrowserItem, GitRepo, RepoProvider, BackupStats, ScheduleStatusItem } from '@/api/backup'
import { pgsqlApi } from '@/api/pgsql'
import { dockerApi } from '@/api/docker'
import { useNotification } from '@/composables'
import { useConfirm } from '@/composables'
import GlassDialog from '@/components/common/GlassDialog.vue'
import SecretField from '@/components/common/SecretField.vue'
import BackupTreeSelect from '@/components/backup/BackupTreeSelect.vue'

const { success, error: showError, info } = useNotification()
const { confirm } = useConfirm()

// ========== Tab 管理 ==========
const activeTab = ref('tasks')

// ========== 概览统计 ==========
const stats = ref<BackupStats | null>(null)
async function fetchStats() {
  try {
    stats.value = await backupApi.getStats()
  } catch { /* 忽略 */ }
}

// ========== 备份任务 ==========
const tasks = ref<BackupTask[]>([])
const tasksLoading = ref(false)
const scheduleMap = ref<Record<string, ScheduleStatusItem>>({})
const taskLastResult = ref<Record<string, BackupHistory>>({})

async function fetchTasks() {
  tasksLoading.value = true
  try {
    const data = await backupApi.getTasks()
    tasks.value = Array.isArray(data) ? data : []
    await Promise.all([fetchScheduleStatus(), fetchTaskLastResults()])
  } catch {
    showError('加载备份任务失败')
  } finally {
    tasksLoading.value = false
  }
}

async function fetchScheduleStatus() {
  try {
    const data = await backupApi.getScheduleStatus()
    const map: Record<string, ScheduleStatusItem> = {}
    ;(Array.isArray(data) ? data : []).forEach((s) => { if (s.task_id) map[s.task_id] = s })
    scheduleMap.value = map
  } catch { /* 忽略 */ }
}

async function fetchTaskLastResults() {
  const entries = await Promise.all(
    tasks.value.filter((t) => t.id).map(async (t) => {
      try {
        const rows = await backupApi.getHistory({ task_id: t.id, limit: 1, offset: 0 })
        return [t.id as string, (Array.isArray(rows) && rows[0]) || null] as [string, BackupHistory | null]
      } catch {
        return [t.id as string, null] as [string, BackupHistory | null]
      }
    })
  )
  const map: Record<string, BackupHistory> = {}
  entries.forEach(([id, row]) => { if (row) map[id] = row })
  taskLastResult.value = map
}

function nextRunText(row: BackupTask) {
  if (!row.id) return '--'
  const s = scheduleMap.value[row.id]
  if (s?.error) return `计划无效: ${s.error}`
  if (!row.enabled) return '仅手动'
  if (!s?.mounted || !s?.next_run) return '未挂载'
  try {
    return new Date(s.next_run).toLocaleString()
  } catch {
    return s.next_run
  }
}

function lastResultText(row: BackupTask) {
  const r = row.id ? taskLastResult.value[row.id] : undefined
  if (!r) return '暂无执行记录'
  return `${statusLabels[r.status] || r.status} · ${formatHistoryTime(r.start_time)}`
}

function lastResultColor(row: BackupTask) {
  const r = row.id ? taskLastResult.value[row.id] : undefined
  return r ? (statusColors[r.status] || 'grey') : 'grey'
}

async function handleRunTask(row: BackupTask) {
  if (!row.id) return
  try {
    await backupApi.runTask(row.id)
    info('备份任务已启动')
    setTimeout(() => { fetchHistory(); fetchStats(); fetchTaskLastResults() }, 1500)
  } catch {
    showError('启动任务失败')
  }
}

async function handleDeleteTask(row: BackupTask) {
  if (!row.id) return
  const ok = await confirm({
    title: '确认删除',
    content: `确定要删除任务 "${row.name}" 吗？`,
    confirmColor: 'error',
  })
  if (!ok) return
  try {
    await backupApi.deleteTask(row.id)
    success('任务已删除')
    fetchTasks()
    fetchStats()
  } catch {
    showError('删除失败')
  }
}

async function handleCloneTask(row: BackupTask) {
  if (!row.id) return
  try {
    await backupApi.cloneTask(row.id)
    success('已创建副本（默认不启用）')
    fetchTasks()
  } catch (e: any) {
    showError('克隆失败: ' + (e?.message || '未知错误'))
  }
}

async function handleCleanup() {
  const ok = await confirm({ title: '清理旧备份', content: '将按各任务的保留策略立即清理旧备份，确定继续吗？', confirmColor: 'warning' })
  if (!ok) return
  try {
    const res: any = await backupApi.cleanup()
    success(res?.message || '清理完成')
    fetchHistory()
    fetchStats()
  } catch {
    showError('清理失败')
  }
}

async function batchAllTasks(action: 'enable' | 'disable' | 'run') {
  const ids = tasks.value.filter((t) => t.id).map((t) => t.id as string)
  if (!ids.length) { showError('暂无任务'); return }
  const labels: Record<string, string> = { enable: '启用', disable: '停用', run: '执行' }
  const ok = await confirm({ title: '批量操作', content: `确定要${labels[action]}全部 ${ids.length} 个任务吗？`, confirmColor: action === 'run' ? 'info' : 'primary' })
  if (!ok) return
  try {
    await backupApi.batchTasks(action, ids)
    success(`已提交批量${labels[action]}`)
    if (action === 'run') setTimeout(() => { fetchHistory(); fetchStats() }, 1500)
    else fetchTasks()
  } catch (e: any) {
    showError('批量操作失败: ' + (e?.message || '未知错误'))
  }
}

// ========== 备份历史（分页 + 筛选）==========
const history = ref<BackupHistory[]>([])
const historyLoading = ref(false)
const historyTotal = ref(0)
const historyPage = ref(1)
const historyPageSize = ref(12)
const historyFilter = ref<{ status: string; mode: string; q: string }>({ status: '', mode: '', q: '' })
const historyTaskFilter = ref<{ id: string; name: string } | null>(null)
let pollingTimer: ReturnType<typeof setInterval> | null = null

const historyPageCount = computed(() => Math.max(1, Math.ceil(historyTotal.value / historyPageSize.value)))
const historyHasPrev = computed(() => historyPage.value > 1)
const historyHasNext = computed(() => historyPage.value < historyPageCount.value)

function historyQuery() {
  return {
    task_id: historyTaskFilter.value?.id,
    status: historyFilter.value.status || undefined,
    mode: historyFilter.value.mode || undefined,
    q: historyFilter.value.q || undefined,
    limit: historyPageSize.value,
    offset: (historyPage.value - 1) * historyPageSize.value,
  }
}

async function fetchHistory(silent = false) {
  if (!silent) historyLoading.value = true
  try {
    const [rows, cnt] = await Promise.all([
      backupApi.getHistory(historyQuery()),
      backupApi.countHistory(historyQuery()),
    ])
    history.value = Array.isArray(rows) ? rows : []
    historyTotal.value = cnt?.total ?? history.value.length
    const hasRunning = history.value.some(item => item.status === 'running')
    if (hasRunning) startPolling(); else stopPolling()
  } catch {
    if (!silent) showError('加载历史记录失败')
  } finally {
    historyLoading.value = false
  }
}

function applyHistoryFilter() {
  historyPage.value = 1
  fetchHistory()
}

function resetHistoryFilter() {
  historyFilter.value = { status: '', mode: '', q: '' }
  historyTaskFilter.value = null
  historyPage.value = 1
  fetchHistory()
}

function gotoHistoryPage(p: number) {
  if (p < 1 || p > historyPageCount.value) return
  historyPage.value = p
  fetchHistory()
}

function viewTaskHistory(row: BackupTask) {
  if (!row.id) return
  historyTaskFilter.value = { id: row.id, name: row.name }
  historyPage.value = 1
  activeTab.value = 'history'
  fetchHistory()
}

function startPolling() {
  if (pollingTimer) return
  pollingTimer = setInterval(() => fetchHistory(true), 5000)
}

function stopPolling() {
  if (pollingTimer) {
    clearInterval(pollingTimer)
    pollingTimer = null
  }
}

function formatHistoryTime(time?: string) {
  if (!time) return '--'
  return new Date(time).toLocaleString()
}

function formatSize(mb?: number) {
  const v = Number(mb)
  if (!isFinite(v) || v < 0) return '--'
  if (v >= 1024) return `${(v / 1024).toFixed(2)} GB`
  return `${v.toFixed(2)} MB`
}

// 备份耗时：进行中的任务用当前时间实时估算
function formatDuration(start?: string, end?: string, status?: string) {
  if (!start) return '--'
  const startedAt = new Date(start).getTime()
  if (isNaN(startedAt)) return '--'

  let endedAt: number
  if (end) {
    endedAt = new Date(end).getTime()
    if (isNaN(endedAt)) return '--'
  } else if (status === 'running') {
    endedAt = Date.now()
  } else {
    return '--'
  }

  const sec = Math.max(0, Math.round((endedAt - startedAt) / 1000))
  if (sec < 60) return `${sec} 秒`
  const min = Math.floor(sec / 60)
  if (min < 60) return sec % 60 ? `${min} 分 ${sec % 60} 秒` : `${min} 分`
  return `${Math.floor(min / 60)} 小时 ${min % 60} 分`
}

const statusLabels: Record<string, string> = { success: '成功', running: '进行中...', failed: '失败', interrupted: '已中断' }
const statusColors: Record<string, string> = { success: 'success', running: 'info', failed: 'error', interrupted: 'warning' }

// ========== 历史操作：删除 / 下载 / 校验 / 还原 ==========
async function handleDeleteHistory(row: BackupHistory) {
  const ok = await confirm({ title: '删除备份', content: `确定删除这份备份吗？文件将一并删除，不可恢复。`, confirmColor: 'error' })
  if (!ok) return
  try {
    await backupApi.deleteHistory(row.id)
    success('已删除')
    fetchHistory()
    fetchStats()
  } catch (e: any) {
    showError('删除失败: ' + (e?.message || '未知错误'))
  }
}

async function handleDownload(row: BackupHistory) {
  try {
    const name = row.output_path ? row.output_path.split(/[\\/]/).pop() : undefined
    await backupApi.downloadHistory(row.id, name)
  } catch (e: any) {
    showError('下载失败: ' + (e?.message || '该备份不可下载'))
  }
}

async function handleVerify(row: BackupHistory) {
  try {
    const res: any = await backupApi.verifyHistory(row.id)
    if (res?.success) success('校验通过: ' + (res.message || ''))
    else showError('校验失败: ' + (res?.message || ''))
  } catch (e: any) {
    showError('校验失败: ' + (e?.message || '未知错误'))
  }
}

// 还原对话框
const showRestoreDialog = ref(false)
const restoringRow = ref<BackupHistory | null>(null)
const restoreForm = ref({ targetPath: '', singlePath: '', clearDst: false, snapshot: false, dryRun: false })

function openRestoreDialog(row: BackupHistory) {
  restoringRow.value = row
  restoreForm.value = { targetPath: '', singlePath: '', clearDst: false, snapshot: false, dryRun: false }
  showRestoreDialog.value = true
}

async function confirmRestore() {
  if (!restoringRow.value) return
  const row = restoringRow.value
  const ok = await confirm({
    title: restoreForm.value.dryRun ? '还原演练' : '确认还原',
    content: restoreForm.value.dryRun
      ? '仅演练，不会真正写入任何文件。确定继续吗？'
      : `还原将写入目标目录${restoreForm.value.clearDst ? '（会先清空目标目录！）' : ''}，确定继续吗？`,
    confirmColor: restoreForm.value.dryRun ? 'info' : 'warning',
  })
  if (!ok) return
  try {
    const res: any = await backupApi.restoreBackup(row.id, {
      targetPath: restoreForm.value.targetPath || undefined,
      singlePath: restoreForm.value.singlePath || undefined,
      clearDst: restoreForm.value.clearDst,
      snapshot: restoreForm.value.snapshot,
      dryRun: restoreForm.value.dryRun,
    })
    if (restoreForm.value.dryRun) {
      info(res?.message || '演练完成')
    } else {
      info('还原任务已在后台启动，请关注系统日志或稍后刷新历史')
    }
    showRestoreDialog.value = false
    setTimeout(() => { fetchHistory(true); fetchTaskLastResults() }, 1000)
  } catch (e: any) {
    showError('启动还原失败: ' + (e?.message || '未知错误'))
  }
}

// ========== 任务编辑弹窗 ==========
const showEditModal = ref(false)

const defaultTask = (): BackupTask => ({
  name: '',
  mode: '7z',
  storage_type: 'ssd',
  sync_strategy: 'mirror',
  compression_level: 1,
  src_path: '',
  dst_path: '',
  enabled: true,
  schedule_type: 'cron',
  schedule_value: '0 3 * * *',
  ignore_patterns: [],
  include_paths: [],
  host_id: 'local',
  repo_list: [],
  repo_format: 'tar.gz',
  repo_ref: '',
  retention_count: 0,
  retention_days: 0,
  verify_after_backup: false,
  notify: true,
  dst_path_secondary: '',
  timeout_min: 0,
  retries: 0,
  bandwidth_limit: 0,
})

const editTask = ref<BackupTask>(defaultTask())

// ========== 代码仓库（Gitea / GitHub，复用系统设置里对应的连接配置）==========
const gitRepos = ref<GitRepo[]>([])
const gitReposLoading = ref(false)
const gitReposError = ref('')
const repoScope = ref<'all' | 'pick'>('all')

function isRepoModeValue(mode?: string) {
  return mode === 'gitea' || mode === 'github'
}

const isRepoMode = computed(() => isRepoModeValue(editTask.value.mode))
const isFileMode = computed(() => ['7z', 'tar', 'sync'].includes(editTask.value.mode))
const isCloudMode = computed(() => editTask.value.mode === 'sync' && editTask.value.storage_type === 'cloud')

const repoProvider = computed<RepoProvider>(() => (editTask.value.mode === 'github' ? 'github' : 'gitea'))
const repoProviderLabel = computed(() => (repoProvider.value === 'github' ? 'GitHub' : 'Gitea'))

const gitRepoOptions = computed(() =>
  gitRepos.value.map((r) => ({
    title: r.private ? `🔒 ${r.full_name}` : r.full_name,
    value: r.full_name,
  }))
)

async function fetchRepos() {
  const provider = repoProvider.value
  const label = repoProviderLabel.value
  gitReposLoading.value = true
  gitReposError.value = ''
  try {
    const data = await backupApi.listRepos(provider)
    gitRepos.value = Array.isArray(data) ? data : []
    if (!gitRepos.value.length) gitReposError.value = '该账号下没有可见的仓库'
  } catch (e: any) {
    gitRepos.value = []
    gitReposError.value = e?.message || `读取 ${label} 仓库列表失败`
  } finally {
    gitReposLoading.value = false
  }
}

function repoScopeSummary(row: BackupTask) {
  const list = row.repo_list || row.gitea_repos || []
  if (!list.length) return '全部可见仓库'
  if (list.length <= 3) return list.join('、')
  return `${list.length} 个指定仓库`
}

function handleAddTask() {
  editTask.value = defaultTask()
  repoScope.value = 'all'
  showEditModal.value = true
}

function handleEditTask(row: BackupTask) {
  editTask.value = { ...defaultTask(), ...row }
  const scope = editTask.value.repo_list || editTask.value.gitea_repos
  editTask.value.repo_list = Array.isArray(scope) ? scope : []
  if (!Array.isArray(editTask.value.ignore_patterns)) editTask.value.ignore_patterns = []
  if (!Array.isArray(editTask.value.include_paths)) editTask.value.include_paths = []
  repoScope.value = editTask.value.repo_list.length ? 'pick' : 'all'
  showEditModal.value = true
}

async function saveTask() {
  try {
    const num = (v: any, d = 0) => { const n = Number(v); return isFinite(n) ? n : d }
    editTask.value.retention_count = num(editTask.value.retention_count)
    editTask.value.retention_days = num(editTask.value.retention_days)
    editTask.value.timeout_min = num(editTask.value.timeout_min)
    editTask.value.retries = num(editTask.value.retries)
    editTask.value.bandwidth_limit = num(editTask.value.bandwidth_limit)
    editTask.value.compression_level = num(editTask.value.compression_level, 1)
    if (isRepoMode.value && repoScope.value === 'all') {
      editTask.value.repo_list = []
    }
    await backupApi.saveTask(editTask.value)
    success('保存成功')
    showEditModal.value = false
    fetchTasks()
    fetchStats()
  } catch (e: any) {
    showError(e?.message || '保存失败')
  }
}

// ========== 选项配置 ==========
const modeOptions = [
  { title: '7z 压缩', value: '7z' },
  { title: 'Tar.gz 打包', value: 'tar' },
  { title: '物理增量镜像 (Sync)', value: 'sync' },
  { title: 'PostgreSQL 数据库备份', value: 'pgsql' },
  { title: 'Gitea 仓库归档下载', value: 'gitea' },
  { title: 'GitHub 仓库归档下载', value: 'github' },
]

const storageOptions = [
  { title: 'SSD (高性能)', value: 'ssd' },
  { title: 'HDD (机械硬盘)', value: 'hdd' },
  { title: '云盘 (CloudDrive/Rclone)', value: 'cloud' },
]

const scheduleModeOptions = [
  { title: '每天固定时间', value: 'daily' },
  { title: '固定间隔频率', value: 'interval' },
  { title: '自定义 Cron', value: 'cron' },
]

const unitOptions = [
  { title: '分钟', value: 1 },
  { title: '小时', value: 60 },
  { title: '天', value: 1440 },
]

const presetPatterns = [
  '__pycache__', '*.pyc', '.git', 'node_modules', 'target',
  '.vscode', '.idea', 'dist', 'build', '*.log', '.DS_Store',
]

const storageLabels: Record<string, string> = { ssd: 'SSD', hdd: 'HDD', cloud: '云盘' }
const modeLabels: Record<string, string> = { '7z': '7z 压缩', tar: 'Tar 打包', sync: 'Sync 同步', pgsql: 'PG 备份', gitea: 'Gitea 仓库', github: 'GitHub 仓库' }

// ========== 简化计划配置 ==========
const simpleScheduleMode = ref('daily')
const dailyTime = ref('03:00')
const intervalValue = ref(1)
const intervalUnit = ref(60)

watch(showEditModal, (newVal) => {
  if (newVal) {
    if (editTask.value.schedule_type === 'cron') {
      const cron = editTask.value.schedule_value || ''
      const dailyMatch = cron.match(/^(\d+)\s+(\d+)\s+\*\s+\*\s+\*$/)
      if (dailyMatch) {
        simpleScheduleMode.value = 'daily'
        const m = dailyMatch[1].padStart(2, '0')
        const h = dailyMatch[2].padStart(2, '0')
        dailyTime.value = `${h}:${m}`
      } else {
        simpleScheduleMode.value = 'cron'
      }
    } else if (editTask.value.schedule_type === 'interval') {
      simpleScheduleMode.value = 'interval'
      const totalMin = parseInt(editTask.value.schedule_value) || 60
      if (totalMin % 1440 === 0) {
        intervalUnit.value = 1440
        intervalValue.value = totalMin / 1440
      } else if (totalMin % 60 === 0) {
        intervalUnit.value = 60
        intervalValue.value = totalMin / 60
      } else {
        intervalUnit.value = 1
        intervalValue.value = totalMin
      }
    }
  }
})

function applyScheduleToTask() {
  if (simpleScheduleMode.value === 'daily') {
    const [h, m] = dailyTime.value.split(':').map(x => parseInt(x))
    editTask.value.schedule_type = 'cron'
    editTask.value.schedule_value = `${m} ${h} * * *`
  } else if (simpleScheduleMode.value === 'interval') {
    editTask.value.schedule_type = 'interval'
    editTask.value.schedule_value = String(intervalValue.value * intervalUnit.value)
  }
}

function handleSaveTask() {
  applyScheduleToTask()
  saveTask()
}

// ========== Docker 主机选项 ==========
const dockerHosts = ref<any[]>([])
const hostOptions = computed(() => [
  { title: '本机 (local)', value: 'local' },
  ...dockerHosts.value.map((h: any) => ({ title: `${h.name} (${h.host})`, value: h.id })),
])

async function fetchDockerHosts() {
  try {
    const data = await dockerApi.getHosts()
    dockerHosts.value = Array.isArray(data) ? data : []
  } catch { /* 忽略 */ }
}

// ========== PostgreSQL 主机和数据库 ==========
const pgsqlHosts = ref<any[]>([])
const pgsqlDatabases = ref<string[]>([])
const loadingDatabases = ref(false)

const pgsqlHostOptions = computed(() =>
  pgsqlHosts.value.map((h: any) => ({ title: `${h.name} (${h.host}:${h.port})`, value: h.id }))
)

async function fetchPgsqlHosts() {
  try {
    const data = await pgsqlApi.getHosts()
    pgsqlHosts.value = Array.isArray(data) ? data : []
  } catch { /* 忽略 */ }
}

async function fetchPgDatabases(hostId: string) {
  if (!hostId) return
  const host = pgsqlHosts.value.find((h: any) => h.id === hostId)
  if (!host) return
  loadingDatabases.value = true
  try {
    const config = { host: host.host, port: host.port, username: host.username, password: host.password, database: host.database }
    const res = await pgsqlApi.getDatabases(config)
    pgsqlDatabases.value = Array.isArray(res) ? res.map((db: any) => db.name || db) : []
  } catch {
    pgsqlDatabases.value = []
  } finally {
    loadingDatabases.value = false
  }
}

watch(() => editTask.value.pgsql_host_id, (newVal) => {
  if (newVal && editTask.value.mode === 'pgsql') {
    fetchPgDatabases(newVal)
  }
})

watch(() => editTask.value.mode, (newVal) => {
  if (newVal === 'pgsql') {
    if (editTask.value.pgsql_host_id) fetchPgDatabases(editTask.value.pgsql_host_id)
    if (!editTask.value.dst_path) editTask.value.dst_path = 'data/backups/pg'
  } else if (newVal === 'gitea' || newVal === 'github') {
    if (!editTask.value.dst_path) {
      editTask.value.dst_path = newVal === 'github' ? 'data/backups/github' : 'data/backups/gitea'
    }
    gitRepos.value = []
    fetchRepos()
  } else if (newVal === '7z' || newVal === 'tar') {
    if (!editTask.value.dst_path) editTask.value.dst_path = 'data/backups/files'
  }
})

// ========== 忽略模式切换 ==========
function handleTogglePattern(pattern: string, checked: boolean) {
  const patterns = [...editTask.value.ignore_patterns]
  if (checked) {
    if (!patterns.includes(pattern)) patterns.push(pattern)
  } else {
    const index = patterns.indexOf(pattern)
    if (index > -1) patterns.splice(index, 1)
  }
  editTask.value.ignore_patterns = patterns
}

function handleToggleDbName(dbName: string) {
  if (!editTask.value.db_names) editTask.value.db_names = []
  const idx = editTask.value.db_names.indexOf(dbName)
  if (idx > -1) {
    editTask.value.db_names.splice(idx, 1)
  } else {
    editTask.value.db_names.push(dbName)
  }
}

// ========== 格式化计划显示 ==========
function formatSchedule(row: BackupTask) {
  if (!row.enabled) return '-'
  if (row.schedule_type === 'interval') {
    const min = parseInt(row.schedule_value)
    if (min % 1440 === 0) return `每隔 ${min / 1440} 天`
    if (min % 60 === 0) return `每隔 ${min / 60} 小时`
    return `每隔 ${min} 分钟`
  }
  if (row.schedule_type === 'cron') {
    const cron = row.schedule_value || ''
    const dailyMatch = cron.match(/^(\d+)\s+(\d+)\s+\*\s+\*\s+\*$/)
    if (dailyMatch) {
      const m = dailyMatch[1].padStart(2, '0')
      const h = dailyMatch[2].padStart(2, '0')
      return `每天 ${h}:${m}`
    }
    return cron
  }
  return row.schedule_value || '-'
}

// ========== 路径浏览器 ==========
const showBrowser = ref(false)
const browserTargetField = ref<'src' | 'dst' | 'secondary'>('src')
const browserCurrentPath = ref('/')
const browserItems = ref<PathBrowserItem[]>([])
const browserLoading = ref(false)
const browserPathParts = computed(() => browserCurrentPath.value.split('/').filter(Boolean))

function openBrowser(field: 'src' | 'dst' | 'secondary') {
  browserTargetField.value = field
  const cur = field === 'src' ? editTask.value.src_path
    : field === 'dst' ? editTask.value.dst_path
    : editTask.value.dst_path_secondary
  browserCurrentPath.value = cur || '/'
  showBrowser.value = true
  fetchBrowserItems()
}

async function fetchBrowserItems() {
  browserLoading.value = true
  try {
    const data = await backupApi.browsePath(browserCurrentPath.value)
    browserItems.value = data?.items || []
  } catch {
    showError('无法读取目录')
    browserItems.value = []
  } finally {
    browserLoading.value = false
  }
}

function browserItemClick(item: PathBrowserItem) {
  if (item.is_dir) {
    browserCurrentPath.value = item.path
    fetchBrowserItems()
  }
}

function browserGoUp() {
  const parts = browserCurrentPath.value.split('/').filter(Boolean)
  parts.pop()
  browserCurrentPath.value = '/' + (parts.join('/') || '')
  if (browserCurrentPath.value === '//') browserCurrentPath.value = '/'
  fetchBrowserItems()
}

function browserJumpTo(index: number) {
  const parts = browserPathParts.value.slice(0, index + 1)
  browserCurrentPath.value = '/' + parts.join('/')
  fetchBrowserItems()
}

function confirmBrowserPath() {
  if (browserTargetField.value === 'src') {
    editTask.value.src_path = browserCurrentPath.value
  } else if (browserTargetField.value === 'dst') {
    editTask.value.dst_path = browserCurrentPath.value
  } else {
    editTask.value.dst_path_secondary = browserCurrentPath.value
  }
  showBrowser.value = false
}

// ========== 备份范围（树形勾选，仿飞牛同步）==========
const showTreeSelect = ref(false)
function openTreeSelect() {
  const src = editTask.value.src_path
  if (!src) { showError('请先填写源路径'); return }
  if (!Array.isArray(editTask.value.include_paths)) editTask.value.include_paths = []
  showTreeSelect.value = true
}
function clearInclude() {
  editTask.value.include_paths = []
  success('已恢复为备份整个源目录')
}
function removeInclude(i: number) {
  editTask.value.include_paths?.splice(i, 1)
}
const manualInclude = ref('')
function addManualInclude() {
  const rel = (manualInclude.value || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
  if (!rel) return
  if (!Array.isArray(editTask.value.include_paths)) editTask.value.include_paths = []
  if (!editTask.value.include_paths.includes(rel)) editTask.value.include_paths.push(rel)
  manualInclude.value = ''
}

// ========== 生命周期 ==========
onMounted(() => {
  fetchTasks()
  fetchStats()
  fetchHistory()
  fetchDockerHosts()
  fetchPgsqlHosts()
})

onUnmounted(() => {
  stopPolling()
})
</script>

<template>
  <v-container fluid class="pa-6">
    <h1 class="text-h5 font-weight-bold mb-2">
      <v-icon start>mdi-backup-restore</v-icon>
      数据备份管理
    </h1>
    <p class="text-body-2 text-medium-emphasis mb-4">
      支持多模式增量备份，内置针对 <span class="text-info">云盘 (CloudDrive/Rclone)</span>、SSD 及 HDD 的传输优化逻辑。
    </p>

    <!-- 概览统计 -->
    <div v-if="stats" class="stats-bar mb-4">
      <div class="stat-chip">
        <v-icon size="18" color="primary">mdi-playlist-check</v-icon>
        <span class="stat-value">{{ stats.enabled_count }}/{{ stats.task_count }}</span>
        <span class="stat-label">启用任务</span>
      </div>
      <div class="stat-chip">
        <v-icon size="18" color="success">mdi-check-circle-outline</v-icon>
        <span class="stat-value">{{ stats.success_count }}</span>
        <span class="stat-label">成功</span>
      </div>
      <div class="stat-chip">
        <v-icon size="18" color="error">mdi-alert-circle-outline</v-icon>
        <span class="stat-value">{{ stats.failed_count }}</span>
        <span class="stat-label">失败</span>
      </div>
      <div class="stat-chip">
        <v-icon size="18" color="info">mdi-database-outline</v-icon>
        <span class="stat-value">{{ formatSize(stats.total_size_mb) }}</span>
        <span class="stat-label">备份总量</span>
      </div>
      <div class="stat-chip">
        <v-icon size="18" color="grey">mdi-clock-outline</v-icon>
        <span class="stat-value">{{ stats.last_run ? formatHistoryTime(stats.last_run) : '--' }}</span>
        <span class="stat-label">最近执行</span>
      </div>
    </div>

    <v-tabs v-model="activeTab" class="mb-4" color="primary">
      <v-tab value="tasks"><v-icon start>mdi-format-list-bulleted</v-icon> 备份任务</v-tab>
      <v-tab value="history"><v-icon start>mdi-history</v-icon> 执行历史</v-tab>
    </v-tabs>

    <v-window v-model="activeTab">
      <!-- ====== 备份任务 ====== -->
      <v-window-item value="tasks">
        <div class="d-flex justify-end mb-4 ga-2">
          <v-menu>
            <template #activator="{ props }">
              <v-btn v-bind="props" prepend-icon="mdi-layers-triple-outline" variant="tonal" color="secondary" size="small">批量</v-btn>
            </template>
            <v-list density="compact">
              <v-list-item @click="batchAllTasks('run')"><v-list-item-title>全部执行</v-list-item-title></v-list-item>
              <v-list-item @click="batchAllTasks('enable')"><v-list-item-title>全部启用</v-list-item-title></v-list-item>
              <v-list-item @click="batchAllTasks('disable')"><v-list-item-title>全部停用</v-list-item-title></v-list-item>
            </v-list>
          </v-menu>
          <v-btn prepend-icon="mdi-broom" variant="tonal" color="warning" size="small" @click="handleCleanup">清理旧备份</v-btn>
          <v-btn prepend-icon="mdi-refresh" variant="tonal" color="info" size="small" @click="fetchTasks" :loading="tasksLoading">刷新</v-btn>
          <v-btn prepend-icon="mdi-plus" color="primary" variant="tonal" size="small" @click="handleAddTask">新增任务</v-btn>
        </div>

        <v-progress-linear v-if="tasksLoading" indeterminate color="primary" class="mb-4" />

        <v-row v-if="!tasksLoading && tasks.length === 0">
          <v-col cols="12" class="text-center py-12 text-medium-emphasis">
            <v-icon size="64" color="grey" class="mb-4">mdi-backup-restore</v-icon>
            <div>暂无备份任务</div>
          </v-col>
        </v-row>

        <div v-if="tasks.length" class="card-grid">
          <v-card
            v-for="row in tasks"
            :key="row.id"
            class="status-card liquid-glass-card"
            :class="{ 'is-auto': row.enabled }"
            rounded="lg"
          >
            <div class="card-header pa-4 pb-2">
              <div class="card-title">
                <v-icon start color="primary" size="20">mdi-backup-restore</v-icon>
                <span class="text-subtitle-2 font-weight-bold">{{ row.name }}</span>
                <v-chip v-if="row.host_id && row.host_id !== 'local'" size="x-small" color="warning" variant="tonal" class="ml-1">远程</v-chip>
              </div>
              <v-chip :color="row.enabled ? 'success' : 'grey'" size="small" variant="tonal" label>
                {{ row.enabled ? '自动计划中' : '仅手动' }}
              </v-chip>
            </div>

            <div class="card-info card-info--stacked px-4 pb-2">
              <div class="info-item">
                <span class="info-label">模式</span>
                <v-chip size="x-small" variant="tonal" color="info" label>{{ modeLabels[row.mode] || row.mode || '--' }}</v-chip>
              </div>
              <div class="info-item">
                <span class="info-label">{{ isRepoModeValue(row.mode) ? '归档格式' : '介质' }}</span>
                <span class="text-caption text-medium-emphasis">{{ isRepoModeValue(row.mode) ? (row.repo_format || row.gitea_format || 'tar.gz') : (storageLabels[row.storage_type] || 'SSD') }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">计划</span>
                <span class="text-caption" :class="{ 'text-medium-emphasis': !row.enabled }">{{ row.enabled ? formatSchedule(row) : '仅手动执行' }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">下次执行</span>
                <span class="text-caption" :class="{ 'text-error': !!scheduleMap[row.id || '']?.error, 'text-medium-emphasis': !row.enabled }">{{ nextRunText(row) }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">上次执行</span>
                <v-chip size="x-small" :color="lastResultColor(row)" variant="tonal" label>{{ lastResultText(row) }}</v-chip>
              </div>

              <div class="info-item">
                <span class="info-label">{{ row.mode === 'pgsql' ? '数据库' : (isRepoModeValue(row.mode) ? '仓库范围' : '源路径') }}</span>
                <span
                  v-if="row.mode === 'pgsql'"
                  class="text-caption text-truncate"
                  :class="{ 'text-medium-emphasis': !row.db_names?.length }"
                  :title="(row.db_names || []).join(', ')"
                >{{ (row.db_names || []).join(', ') || '--' }}</span>
                <span
                  v-else-if="isRepoModeValue(row.mode)"
                  class="text-caption text-truncate"
                  :title="(row.repo_list || row.gitea_repos || []).join(', ')"
                >{{ repoScopeSummary(row) }}</span>
                <span
                  v-else
                  class="font-mono text-caption text-truncate"
                  :class="{ 'text-medium-emphasis': !row.src_path }"
                  :title="row.src_path"
                >{{ row.src_path || '--' }}</span>
              </div>

              <div class="info-item">
                <span class="info-label">备份范围</span>
                <span class="text-caption text-medium-emphasis" :title="(row.include_paths || []).join(', ')">
                  <template v-if="isRepoModeValue(row.mode)">不适用</template>
                  <template v-else-if="row.mode === 'pgsql'">按所选数据库</template>
                  <template v-else-if="row.include_paths && row.include_paths.length">{{ row.include_paths.length }} 个子路径</template>
                  <template v-else>整个源目录</template>
                </span>
              </div>

              <div class="info-item">
                <span class="info-label">目标路径</span>
                <span class="font-mono text-caption text-truncate" :class="{ 'text-medium-emphasis': !row.dst_path }" :title="row.dst_path">{{ row.dst_path || '--' }}</span>
              </div>

              <div class="info-item">
                <span class="info-label">{{ isRepoModeValue(row.mode) ? '分支 / 标签' : '压缩级别' }}</span>
                <span class="text-caption text-medium-emphasis">{{ isRepoModeValue(row.mode) ? (row.repo_ref || row.gitea_ref || '各仓库默认分支') : (row.mode === '7z' ? `${row.compression_level ?? 1} 级` : '--') }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">保留策略</span>
                <span class="text-caption text-medium-emphasis">
                  <template v-if="(row.retention_count || 0) > 0 || (row.retention_days || 0) > 0">
                    {{ row.retention_count ? `最多 ${row.retention_count} 份` : '' }}{{ row.retention_count && row.retention_days ? ' / ' : '' }}{{ row.retention_days ? `${row.retention_days} 天内` : '' }}
                  </template>
                  <template v-else>不自动清理</template>
                </span>
              </div>
              <div class="info-item">
                <span class="info-label">{{ isRepoModeValue(row.mode) ? '不含内容' : '校验' }}</span>
                <span class="text-caption text-medium-emphasis">{{ isRepoModeValue(row.mode) ? 'issues / PR / 附件' : (row.verify_after_backup ? '备份后校验' : '不校验') }}</span>
              </div>
            </div>

            <v-divider class="mt-2" />
            <div class="d-flex flex-wrap ga-2 pa-3">
              <v-btn size="small" color="primary" variant="tonal" prepend-icon="mdi-play" @click="handleRunTask(row)">执行</v-btn>
              <v-btn size="small" variant="tonal" color="info" prepend-icon="mdi-history" @click="viewTaskHistory(row)">历史</v-btn>
              <v-btn size="small" variant="tonal" color="warning" prepend-icon="mdi-pencil-outline" @click="handleEditTask(row)">编辑</v-btn>
              <v-btn size="small" variant="tonal" color="secondary" prepend-icon="mdi-content-duplicate" @click="handleCloneTask(row)">克隆</v-btn>
              <v-btn size="small" color="error" variant="tonal" prepend-icon="mdi-delete-outline" @click="handleDeleteTask(row)">删除</v-btn>
            </div>
          </v-card>
        </div>
      </v-window-item>

      <!-- ====== 执行历史 ====== -->
      <v-window-item value="history">
        <!-- 筛选 -->
        <div class="d-flex flex-wrap align-center ga-2 mb-4">
          <v-chip v-if="historyTaskFilter" closable color="primary" variant="tonal" @click:close="resetHistoryFilter">
            任务: {{ historyTaskFilter.name }}
          </v-chip>
          <v-select v-model="historyFilter.status" :items="[
              { title: '全部状态', value: '' },
              { title: '成功', value: 'success' },
              { title: '失败', value: 'failed' },
              { title: '进行中', value: 'running' },
            ]" density="compact" variant="outlined" hide-details style="max-width: 150px" @update:model-value="applyHistoryFilter" />
          <v-select v-model="historyFilter.mode" :items="[
              { title: '全部模式', value: '' },
              { title: '7z', value: '7z' }, { title: 'tar', value: 'tar' }, { title: 'sync', value: 'sync' },
              { title: 'pgsql', value: 'pgsql' }, { title: 'gitea', value: 'gitea' }, { title: 'github', value: 'github' },
            ]" density="compact" variant="outlined" hide-details style="max-width: 150px" @update:model-value="applyHistoryFilter" />
          <v-text-field v-model="historyFilter.q" label="搜索任务/信息" density="compact" variant="outlined" hide-details
            prepend-inner-icon="mdi-magnify" clearable style="max-width: 240px"
            @keyup.enter="applyHistoryFilter" @click:clear="applyHistoryFilter" />
          <v-btn prepend-icon="mdi-refresh" variant="tonal" color="info" size="small" @click="fetchHistory()" :loading="historyLoading">刷新</v-btn>
        </div>

        <v-row v-if="!historyLoading && history.length === 0">
          <v-col cols="12" class="text-center py-12 text-medium-emphasis">
            <v-icon size="64" color="grey" class="mb-4">mdi-history</v-icon>
            <div>暂无执行历史</div>
          </v-col>
        </v-row>

        <div v-if="history.length" class="card-grid">
          <v-card
            v-for="row in history"
            :key="row.id"
            class="status-card liquid-glass-card"
            :class="`is-${row.status}`"
            rounded="lg"
          >
            <div class="card-header pa-4 pb-2">
              <div class="card-title">
                <span class="text-subtitle-2 font-weight-bold">{{ row.task_name }}</span>
                <v-chip v-if="row.run_trigger === 'schedule'" size="x-small" color="primary" variant="tonal" class="ml-1">定时</v-chip>
              </div>
              <v-chip :color="statusColors[row.status] || 'grey'" size="small" variant="tonal" label>
                {{ statusLabels[row.status] || row.status }}
              </v-chip>
            </div>

            <div class="card-info card-info--stacked px-4 pb-2">
              <div class="info-item">
                <span class="info-label">开始时间</span>
                <span class="text-caption text-medium-emphasis">{{ formatHistoryTime(row.start_time) }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">耗时</span>
                <span class="text-caption text-medium-emphasis">{{ formatDuration(row.start_time, row.end_time, row.status) }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">大小</span>
                <span class="text-caption text-medium-emphasis">{{ formatSize(row.size) }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">文件数</span>
                <span class="text-caption text-medium-emphasis">{{ row.file_count ? `${row.file_count} 个` : '--' }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">模式</span>
                <span class="text-caption text-medium-emphasis">{{ modeLabels[row.mode] || row.mode || '--' }}</span>
              </div>
              <div class="info-item">
                <span class="info-label">输出位置</span>
                <span class="font-mono text-caption text-truncate" :class="{ 'text-medium-emphasis': !row.output_path }" :title="row.output_path">{{ row.output_path || '--' }}</span>
              </div>
            </div>

            <div class="card-message px-4 pb-2">
              <span class="text-caption text-medium-emphasis">{{ row.message || '--' }}</span>
            </div>

            <v-divider class="mt-1" />
            <div class="d-flex flex-wrap ga-2 pa-3">
              <v-btn v-if="row.status === 'success' && !isRepoModeValue(row.mode)" size="small" variant="tonal" color="warning"
                prepend-icon="mdi-restore" @click="openRestoreDialog(row)">还原</v-btn>
              <v-btn v-if="row.output_path" size="small" variant="tonal" color="info" prepend-icon="mdi-download" @click="handleDownload(row)">下载</v-btn>
              <v-btn v-if="row.output_path" size="small" variant="tonal" color="success" prepend-icon="mdi-shield-check-outline" @click="handleVerify(row)">校验</v-btn>
              <v-btn size="small" variant="tonal" color="error" prepend-icon="mdi-delete-outline" @click="handleDeleteHistory(row)">删除</v-btn>
            </div>
          </v-card>
        </div>

        <!-- 分页 -->
        <div v-if="historyTotal > historyPageSize" class="d-flex align-center justify-center ga-4 mt-4">
          <v-btn size="small" variant="tonal" :disabled="!historyHasPrev" prepend-icon="mdi-chevron-left" @click="gotoHistoryPage(historyPage - 1)">上一页</v-btn>
          <span class="text-caption text-medium-emphasis">第 {{ historyPage }} / {{ historyPageCount }} 页 · 共 {{ historyTotal }} 条</span>
          <v-btn size="small" variant="tonal" :disabled="!historyHasNext" append-icon="mdi-chevron-right" @click="gotoHistoryPage(historyPage + 1)">下一页</v-btn>
        </div>
      </v-window-item>
    </v-window>

    <!-- ====== 还原对话框 ====== -->
    <GlassDialog v-model="showRestoreDialog" :max-width="560" icon="mdi-restore" :title="'还原备份:' + (restoringRow?.task_name || '')">
      <v-alert type="info" variant="tonal" density="compact" class="mb-3" style="font-size: 12px">
        备份文件：<span class="font-mono">{{ restoringRow?.output_path }}</span>
      </v-alert>

      <template v-if="restoringRow?.mode !== 'pgsql'">
        <v-text-field v-model="restoreForm.targetPath" label="还原目标目录（留空 = 原源路径）"
          placeholder="例如：/app/data" variant="outlined" density="compact" class="mb-3" />
        <v-text-field v-model="restoreForm.singlePath" label="仅还原单个文件/路径（可选）"
          placeholder="留空 = 还原整个备份" variant="outlined" density="compact" class="mb-3" />
        <div class="d-flex flex-wrap ga-4 mb-2">
          <v-checkbox v-model="restoreForm.clearDst" label="还原前清空目标目录" density="compact" hide-details color="warning" />
          <v-checkbox v-model="restoreForm.snapshot" label="还原前先快照目标目录" density="compact" hide-details color="primary" />
          <v-checkbox v-model="restoreForm.dryRun" label="仅演练（不写入）" density="compact" hide-details color="info" />
        </div>
      </template>
      <template v-else>
        <v-alert type="warning" variant="tonal" density="compact" class="mb-3" style="font-size: 12px">
          将逐个还原备份中的数据库（会先删除并重建同名数据库）。可勾选“仅演练”先查看将还原哪些库。
        </v-alert>
        <v-checkbox v-model="restoreForm.dryRun" label="仅演练（不写入）" density="compact" hide-details color="info" />
      </template>

      <template #actions>
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-restore" @click="confirmRestore">
          {{ restoreForm.dryRun ? '开始演练' : '确认还原' }}
        </v-btn>
      </template>
    </GlassDialog>

    <!-- ====== 任务编辑弹窗 ====== -->
    <GlassDialog v-model="showEditModal" :max-width="700" icon="mdi-backup-restore" :title="editTask.id ? '编辑备份任务' : '新增备份任务'">
      <v-alert v-if="editTask.host_id && editTask.host_id !== 'local'" type="warning" variant="tonal" density="compact" class="mb-4" title="远程 SSH 备份模式">
        <template v-slot:text>
          <ul style="margin: 0; padding-left: 18px; font-size: 12px; line-height: 1.6">
            <li><b>数据源：</b>该任务将从远程 Docker 主机拉取文件夹。</li>
            <li><b>依赖环境：</b>请确保远程主机已安装 <code>tar</code> 或 <code>7z</code> 命令。</li>
            <li><b>中转逻辑：</b>Lens 将通过网络执行远程打包并拉取回本地目的地。</li>
            <li><b>还原限制：</b>远程任务的备份文件在本地，还原需手动下载后到远程执行。</li>
          </ul>
        </template>
      </v-alert>

      <v-text-field v-model="editTask.name" label="任务名称" variant="outlined" density="compact"
        placeholder="例如：数据库每日备份" class="mb-3" />

      <v-select v-model="editTask.mode" :items="modeOptions" label="备份模式" variant="outlined" density="compact" class="mb-2" />
      <div class="text-body-2 text-medium-emphasis mb-3" style="font-size: 12px; line-height: 1.5">
        <span v-if="editTask.mode === '7z'">🗜️ <b>7z 压缩</b>：最高压缩比，支持密码加密和文件名加密。适合节省空间的长期存档。</span>
        <span v-if="editTask.mode === 'tar'">📦 <b>Tar 打包</b>：Linux 原生打包格式，速度快，完美保持文件权限。适合快速迁移。</span>
        <span v-if="editTask.mode === 'sync'">🔄 <b>Sync 同步</b>：直接同步原始文件（不打包），无需解压即可直接查看，支持增量更新。</span>
        <span v-if="editTask.mode === 'pgsql'">🐘 <b>PostgreSQL 备份</b>：使用 pg_dump 对指定数据库进行逻辑备份。</span>
        <span v-if="editTask.mode === 'gitea'">🔗 <b>Gitea 仓库归档</b>：通过 Gitea API 把仓库的 tar.gz / zip 归档拉回本地。连接信息复用「设置 → 第三方 API 集成 → Gitea 仓库集成」。</span>
        <span v-if="editTask.mode === 'github'">🐙 <b>GitHub 仓库归档</b>：通过 GitHub API 把仓库的 tar.gz / zip 归档拉回本地。连接信息复用「设置 → 第三方 API 集成 → GitHub 仓库集成」。</span>
      </div>

      <v-select v-if="isFileMode" v-model="editTask.storage_type" :items="storageOptions"
        label="存储介质" variant="outlined" density="compact" class="mb-2" />
      <div v-if="isFileMode" class="text-body-2 text-medium-emphasis mb-3" style="font-size: 12px; line-height: 1.5">
        <span v-if="editTask.storage_type === 'ssd'">🚀 <b>SSD 优化</b>：开启最大并发线程，充分利用闪存带宽。</span>
        <span v-if="editTask.storage_type === 'hdd'">🛡️ <b>HDD 保护</b>：限制并发线程（max=2），防止磁头剧烈抖动，保护硬盘寿命。</span>
        <span v-if="editTask.storage_type === 'cloud'">☁️ <b>云盘优化</b>：本地生成暂存盘后再流式上传，通过 --size-only 规避 API 频率限制。</span>
      </div>

      <template v-if="editTask.mode === 'sync'">
        <v-select v-model="editTask.sync_strategy"
          :items="[
            { title: '镜像模式 (完全一致)', value: 'mirror' },
            { title: '增量模式 (只增不删)', value: 'incremental' }
          ]"
          label="同步策略" variant="outlined" density="compact" class="mb-2" />
        <div class="text-body-2 text-medium-emphasis mb-3" style="font-size: 12px; line-height: 1.5">
          <span v-if="editTask.sync_strategy === 'mirror'">🔄 <b>镜像</b>：目标目录将与源目录完全同步，源端删除的文件目标端也会被清理。</span>
          <span v-if="editTask.sync_strategy === 'incremental'">📥 <b>增量</b>：仅同步新增和修改，目标端已有的文件即使源端删了也会保留。</span>
        </div>
        <v-text-field v-if="isCloudMode" v-model.number="editTask.bandwidth_limit" type="number" :min="0"
          label="带宽限制 (KB/s，0 = 不限)" variant="outlined" density="compact" class="mb-3" />
      </template>

      <template v-if="editTask.mode === 'pgsql'">
        <v-select v-model="editTask.pgsql_host_id" :items="pgsqlHostOptions"
          label="PG 主机" variant="outlined" density="compact"
          placeholder="选择已配置的 PostgreSQL 主机" class="mb-3" />

        <div class="mb-3">
          <div class="text-body-2 mb-1">待备份数据库</div>
          <div v-if="loadingDatabases" class="text-caption text-medium-emphasis">正在加载数据库列表...</div>
          <div v-else-if="pgsqlDatabases.length === 0" class="text-caption text-medium-emphasis">请先选择主机</div>
          <div v-else class="d-flex flex-wrap ga-2">
            <v-chip v-for="db in pgsqlDatabases" :key="db" size="small"
              :variant="editTask.db_names?.includes(db) ? 'flat' : 'outlined'"
              :color="editTask.db_names?.includes(db) ? 'primary' : 'default'"
              @click="handleToggleDbName(db)"
              style="cursor:pointer"
            >
              {{ db }}
            </v-chip>
          </div>
        </div>
      </template>

      <template v-if="isRepoMode">
        <v-select v-model="repoScope"
          :items="[
            { title: '全部可见仓库', value: 'all' },
            { title: '指定仓库', value: 'pick' }
          ]"
          label="备份范围" variant="outlined" density="compact" class="mb-2" />

        <v-select v-if="repoScope === 'pick'" v-model="editTask.repo_list"
          :items="gitRepoOptions" :loading="gitReposLoading"
          label="选择仓库" placeholder="可多选" multiple chips closable-chips
          variant="outlined" density="compact" class="mb-2" />

        <div class="d-flex align-center ga-3 mb-2 flex-wrap">
          <v-btn size="small" variant="tonal" color="info" prepend-icon="mdi-refresh"
            :loading="gitReposLoading" @click="fetchRepos">读取{{ repoProviderLabel }} 仓库列表</v-btn>
          <span v-if="gitReposError" class="text-caption text-error">{{ gitReposError }}</span>
          <span v-else-if="gitRepos.length" class="text-caption text-medium-emphasis">
            共 {{ gitRepos.length }} 个可见仓库
          </span>
        </div>

        <v-select v-model="editTask.repo_format"
          :items="[{ title: 'tar.gz', value: 'tar.gz' }, { title: 'zip', value: 'zip' }]"
          label="归档格式" variant="outlined" density="compact" class="mb-2" />

        <v-text-field v-model="editTask.repo_ref" label="分支 / 标签（可选）"
          placeholder="留空 = 各仓库自己的默认分支" variant="outlined" density="compact" class="mb-2" />

        <v-alert type="info" variant="tonal" density="compact" class="mb-3" style="font-size: 12px">
          备份的是代码仓库本身（全部分支、标签、提交历史）。<b>不含</b> issues、PR、用户、附件等数据库内容。
        </v-alert>
      </template>

      <v-select v-if="!isRepoMode" v-model="editTask.host_id" :items="hostOptions"
        label="执行主机" variant="outlined" density="compact" class="mb-3" />

      <div v-if="isFileMode" class="mb-3">
        <v-label class="mb-1 text-body-2">
          {{ editTask.host_id && editTask.host_id !== 'local' ? '源路径 (远程)' : '源路径' }}
        </v-label>
        <v-text-field v-model="editTask.src_path"
          :placeholder="editTask.host_id && editTask.host_id !== 'local' ? '远程主机上的绝对路径' : '/app/data'"
          variant="outlined" density="compact"
          append-inner-icon="mdi-folder-open"
          @click:append-inner="openBrowser('src')"
        />
      </div>

      <!-- 备份范围（选择性备份，仅文件类模式）-->
      <div v-if="isFileMode" class="mb-3">
        <div class="d-flex align-center justify-space-between mb-1">
          <v-label class="text-body-2">备份范围（可选）</v-label>
          <v-btn size="x-small" variant="tonal" color="info" prepend-icon="mdi-file-tree" @click="openTreeSelect">选择目录/文件</v-btn>
        </div>
        <div class="text-caption text-medium-emphasis mb-2">
          留空 = 备份整个源目录；在树中勾选目录会级联选中其全部内容。
        </div>
        <div class="d-flex flex-wrap ga-1">
          <v-chip v-for="(p, i) in (editTask.include_paths || [])" :key="p"
            size="small" closable variant="tonal" color="primary"
            @click:close="removeInclude(i)">
            {{ p }}
          </v-chip>
          <span v-if="!(editTask.include_paths && editTask.include_paths.length)" class="text-caption text-medium-emphasis">（当前：整个源目录）</span>
        </div>
      </div>

      <div class="mb-3">
        <v-label class="mb-1 text-body-2">目标目录</v-label>
        <v-text-field v-model="editTask.dst_path" placeholder="/backup"
          variant="outlined" density="compact"
          append-inner-icon="mdi-folder-open"
          @click:append-inner="openBrowser('dst')"
        />
      </div>

      <div v-if="isFileMode" class="mb-3">
        <v-label class="mb-1 text-body-2">第二目的地（异地副本，可选）</v-label>
        <v-text-field v-model="editTask.dst_path_secondary" placeholder="留空 = 不复制"
          variant="outlined" density="compact"
          append-inner-icon="mdi-folder-open"
          @click:append-inner="openBrowser('secondary')"
        />
      </div>

      <div v-if="editTask.mode === '7z'" class="mb-3">
        <v-label class="mb-1 text-body-2">压缩强度</v-label>
        <v-slider v-model="editTask.compression_level" :min="1" :max="9" :step="1" thumb-label />
      </div>

      <SecretField v-if="editTask.mode === '7z'" v-model="editTask.password"
        label="加密密码" placeholder="可选" :show-copy="false" class="mb-3" />

      <!-- 保留策略与校验 -->
      <v-divider class="mb-3" />
      <div class="text-subtitle-2 mb-3">保留策略与校验</div>
      <div class="d-flex flex-wrap ga-3 mb-2">
        <v-text-field v-model.number="editTask.retention_count" type="number" :min="0"
          label="最多保留份数 (0 = 不限)" variant="outlined" density="compact" style="max-width: 210px" />
        <v-text-field v-model.number="editTask.retention_days" type="number" :min="0"
          label="最长保留天数 (0 = 不限)" variant="outlined" density="compact" style="max-width: 210px" />
      </div>
      <div class="d-flex flex-wrap ga-4 mb-2">
        <v-checkbox v-model="editTask.verify_after_backup" label="备份后做完整性校验" density="compact" hide-details color="primary" />
        <v-checkbox v-model="editTask.notify" label="发送执行通知" density="compact" hide-details color="primary" />
      </div>

      <!-- 高级 -->
      <v-divider class="mb-3" />
      <div class="text-subtitle-2 mb-3">高级</div>
      <div class="d-flex flex-wrap ga-3 mb-2">
        <v-text-field v-model.number="editTask.timeout_min" type="number" :min="0"
          label="超时 (分钟，0 = 不限)" variant="outlined" density="compact" style="max-width: 210px" />
        <v-text-field v-model.number="editTask.retries" type="number" :min="0"
          label="失败重试次数" variant="outlined" density="compact" style="max-width: 210px" />
      </div>

      <!-- 自动化运行计划 -->
      <v-divider class="mb-3" />
      <div class="text-subtitle-2 mb-3">自动化运行计划</div>

      <v-switch v-model="editTask.enabled" label="启用定时备份" density="compact" color="primary" class="mb-2" />

      <template v-if="editTask.enabled">
        <v-select v-model="simpleScheduleMode" :items="scheduleModeOptions"
          label="运行频率" variant="outlined" density="compact" class="mb-3" />

        <div v-if="simpleScheduleMode === 'daily'" class="d-flex align-center mb-3">
          <v-text-field v-model="dailyTime" label="执行时间" variant="outlined" density="compact"
            type="time" style="max-width: 160px" class="mr-3" />
          <span class="text-body-2 text-medium-emphasis">每天此时间点自动开始备份</span>
        </div>

        <div v-if="simpleScheduleMode === 'interval'" class="d-flex align-center mb-3">
          <v-text-field v-model.number="intervalValue" label="间隔值" variant="outlined" density="compact"
            type="number" :min="1" style="max-width: 120px" class="mr-2" />
          <v-select v-model="intervalUnit" :items="unitOptions" variant="outlined" density="compact"
            style="max-width: 100px" />
        </div>

        <v-text-field v-if="simpleScheduleMode === 'cron'" v-model="editTask.schedule_value"
          label="Cron 表达式" variant="outlined" density="compact"
          placeholder="0 3 * * *" class="mb-3" />
      </template>

      <!-- 忽略模式 (仅文件类模式) -->
      <template v-if="isFileMode">
        <v-divider class="mb-3" />
        <div class="text-subtitle-2 mb-2">忽略模式</div>
        <div class="d-flex flex-wrap ga-1 mb-2">
          <span class="text-caption text-medium-emphasis mr-2" style="line-height:28px">常用预设:</span>
          <v-chip v-for="p in presetPatterns" :key="p" size="x-small"
            :variant="editTask.ignore_patterns.includes(p) ? 'flat' : 'outlined'"
            :color="editTask.ignore_patterns.includes(p) ? 'primary' : 'default'"
            @click="handleTogglePattern(p, !editTask.ignore_patterns.includes(p))"
            style="cursor:pointer"
          >
            {{ p }}
          </v-chip>
        </div>
        <div class="d-flex flex-wrap ga-1">
          <v-chip v-for="(p, i) in editTask.ignore_patterns" :key="i"
            size="small" closable variant="tonal" color="primary"
            @click:close="editTask.ignore_patterns.splice(i, 1)"
          >
            {{ p }}
          </v-chip>
          <v-btn size="small" variant="outlined" density="compact" prepend-icon="mdi-plus"
            @click="editTask.ignore_patterns.push('')">
            添加
          </v-btn>
        </div>
      </template>
      <template #actions>
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-content-save-outline" @click="handleSaveTask">保存</v-btn>
      </template>
    </GlassDialog>

    <!-- ====== 备份范围树形选择弹窗 ====== -->
    <GlassDialog v-model="showTreeSelect" :max-width="640" icon="mdi-file-tree" title="选择要备份的目录 / 文件" :cancel-visible="false">
      <v-alert type="info" variant="tonal" density="compact" class="mb-2" style="font-size:12px">
        源目录：<span class="font-mono">{{ editTask.src_path }}</span>
      </v-alert>
      <BackupTreeSelect v-model="editTask.include_paths" :root-path="editTask.src_path" />
      <div class="d-flex align-center ga-2 mt-3">
        <v-text-field v-model="manualInclude" label="手动添加相对路径（远程任务可用此项，如 照片/2024）"
          variant="outlined" density="compact" hide-details @keyup.enter="addManualInclude" />
        <v-btn variant="tonal" color="primary" @click="addManualInclude">添加</v-btn>
      </div>
      <template #actions>
        <v-btn variant="tonal" color="grey" @click="clearInclude">恢复整个源目录</v-btn>
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-check" @click="showTreeSelect = false">完成</v-btn>
      </template>
    </GlassDialog>

    <!-- ====== 路径浏览器弹窗 ====== -->
    <GlassDialog v-model="showBrowser" :max-width="550" icon="mdi-folder-open" title="选择路径" :cancel-visible="false">
      <v-progress-linear v-if="browserLoading" indeterminate color="primary" class="mb-2" />

      <div class="text-caption text-medium-emphasis mb-2 font-mono" style="word-break:break-all">当前：{{ browserCurrentPath }}</div>

      <div v-if="browserCurrentPath !== '/'" class="d-flex align-center pa-2 rounded hoverable"
        @click="browserGoUp" style="cursor:pointer">
        <v-icon start size="20" color="warning">mdi-folder</v-icon>
        <span class="text-body-2">.. (返回上级)</span>
      </div>

      <div v-for="item in browserItems" :key="item.path"
        class="d-flex align-center pa-2 rounded hoverable"
        @click="browserItemClick(item)"
        style="cursor:pointer"
      >
        <v-icon :icon="item.is_dir ? 'mdi-folder' : 'mdi-file-outline'" size="20" class="mr-2"
          :color="item.is_dir ? 'warning' : 'grey'" />
        <span class="text-body-2 flex-grow-1">{{ item.name }}</span>
        <span v-if="!item.is_dir" class="text-caption text-medium-emphasis">
          {{ formatSize(item.size / 1024 / 1024) }}
        </span>
      </div>

      <div v-if="!browserLoading && browserItems.length === 0 && browserCurrentPath !== '/'" class="text-center py-4 text-medium-emphasis text-body-2">
        空目录
      </div>

      <template #actions>
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-check" @click="confirmBrowserPath">选择当前目录</v-btn>
      </template>
    </GlassDialog>
  </v-container>
</template>

<style scoped>
.stats-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.stat-chip {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 14px;
  border-radius: 10px;
  background: rgba(var(--v-theme-surface), 0.6);
  border: 1px solid rgba(var(--v-border-color), 0.12);
}
.stat-value {
  font-weight: 700;
  font-size: 14px;
}
.stat-label {
  font-size: 12px;
  color: rgb(var(--v-theme-on-surface-variant));
}
</style>
