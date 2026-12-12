import { api, downloadFile } from './client'

export interface BackupTask {
  id?: string
  name: string
  mode: string // '7z', 'tar', 'sync', 'pgsql', 'gitea', 'github'
  storage_type: string // 'ssd', 'hdd', 'cloud'
  sync_strategy: string // 'mirror', 'incremental'
  compression_level: number
  src_path: string
  dst_path: string
  password?: string
  enabled: boolean
  schedule_type: string // 'cron', 'interval'
  schedule_value: string
  ignore_patterns: string[]
  include_paths?: string[] // 选择性备份：只备份源目录下这些相对子路径（目录/文件）；空 = 整个源目录
  host_id: string
  // PostgreSQL 支持
  pgsql_host_id?: string
  db_names?: string[]
  // 代码仓库归档支持（gitea / github 两个模式共用）
  repo_list?: string[] // 仓库 full_name；留空 = 备份全部可见仓库
  repo_format?: string // 'tar.gz' | 'zip'
  repo_ref?: string // 留空 = 各仓库自己的默认分支
  // 保留策略
  retention_count?: number // 最多保留份数；0 = 不限
  retention_days?: number // 最长保留天数；0 = 不限
  // 校验与通知
  verify_after_backup?: boolean
  notify?: boolean
  // 高级
  dst_path_secondary?: string
  timeout_min?: number
  retries?: number
  bandwidth_limit?: number
  // 兼容旧字段名
  gitea_repos?: string[]
  gitea_format?: string
  gitea_ref?: string
}

export type RepoProvider = 'gitea' | 'github'

export interface GitRepo {
  full_name: string
  name: string
  owner: string
  private: boolean
  default_branch: string
  size_kb: number // Gitea 单位 KiB；GitHub 单位 KB
  updated_at?: string
  description?: string
}

export interface BackupHistory {
  id: number
  task_id: string
  task_name: string
  start_time: string
  end_time?: string
  status: string
  mode: string
  size: number
  file_count?: number
  message?: string
  output_path?: string
  checksum?: string
  phase?: string
  progress?: number
  run_trigger?: string
  restored_at?: string
}

export interface PathBrowserItem {
  name: string
  is_dir: boolean
  path: string
  size: number
}

export interface HistoryQuery {
  task_id?: string
  status?: string
  mode?: string
  q?: string
  limit?: number
  offset?: number
}

export interface BackupStats {
  task_count: number
  enabled_count: number
  history_count: number
  success_count: number
  failed_count: number
  running_count: number
  total_size_mb: number
  last_run?: string | null
}

export interface ScheduleStatusItem {
  task_id: string
  enabled: boolean
  mounted: boolean
  next_run?: string | null
  error?: string | null
}

export interface RestoreOptions {
  clearDst?: boolean
  targetPath?: string
  dryRun?: boolean
  singlePath?: string
  snapshot?: boolean
}

export const backupApi = {
  // ========== 备份任务 ==========
  getTasks: () => api.get<BackupTask[]>('/api/backup/tasks'),

  saveTask: (task: BackupTask) => {
    if (task.id) {
      return api.put(`/api/backup/tasks/${task.id}`, task)
    } else {
      return api.post('/api/backup/tasks', task)
    }
  },

  deleteTask: (id: string) => api.delete(`/api/backup/tasks/${id}`),

  cloneTask: (id: string) => api.post<BackupTask>(`/api/backup/tasks/${id}/clone`),

  batchTasks: (action: 'enable' | 'disable' | 'run' | 'delete', ids: string[]) =>
    api.post('/api/backup/tasks/batch', { action, ids }),

  runTask: (id: string) => api.post(`/api/backup/tasks/${id}/run`),

  getScheduleStatus: () => api.get<ScheduleStatusItem[]>('/api/backup/schedule-status'),

  getStats: () => api.get<BackupStats>('/api/backup/stats'),

  cleanup: () => api.post<{ removed: number; message: string }>('/api/backup/cleanup'),

  // ========== 备份历史 ==========
  getHistory: (params?: HistoryQuery) =>
    api.get<BackupHistory[]>('/api/backup/history', { params: params as any }),

  countHistory: (params?: HistoryQuery) =>
    api.get<{ total: number }>('/api/backup/history/count', { params: params as any }),

  deleteHistory: (id: number) => api.delete(`/api/backup/history/${id}`),

  verifyHistory: (id: number) =>
    api.post<{ success: boolean; message: string }>(`/api/backup/history/${id}/verify`),

  downloadHistory: (id: number, filename?: string) =>
    downloadFile(`/api/backup/history/${id}/download`, filename),

  // 还原备份
  restoreBackup: (historyId: number, opts: RestoreOptions = {}) => {
    const params: Record<string, any> = {
      clear_dst: opts.clearDst ?? false,
      dry_run: opts.dryRun ?? false,
      snapshot: opts.snapshot ?? false,
    }
    if (opts.targetPath) params.target_path = opts.targetPath
    if (opts.singlePath) params.single_path = opts.singlePath
    return api.post(`/api/backup/history/${historyId}/restore`, null, { params })
  },

  // ========== 路径浏览器 ==========
  browsePath: (path: string) =>
    api.get<{ current_path: string; items: PathBrowserItem[] }>('/api/backup/path-browser', { params: { path } }),

  // ========== 代码仓库（复用系统设置里的 Gitea / GitHub 连接配置）==========
  listRepos: (provider: RepoProvider = 'gitea') =>
    api.get<GitRepo[]>('/api/backup/repos', { params: { provider } }),
}
