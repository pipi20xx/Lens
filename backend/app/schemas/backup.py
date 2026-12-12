from pydantic import BaseModel
from typing import List, Optional, Any
from datetime import datetime

class BackupTaskSchema(BaseModel):
    id: Optional[str] = None
    name: str
    mode: str # '7z', 'tar', 'sync', 'pgsql', 'gitea', 'github'
    src_path: Optional[str] = None # For pgsql mode, this can be empty
    dst_path: str
    password: Optional[str] = None
    enabled: bool = True
    schedule_type: str # 'cron', 'interval'
    schedule_value: str
    ignore_patterns: Optional[List[str]] = []
    # 选择性备份：只备份源目录下的这些相对子路径（目录或文件）；空 = 整个源目录
    include_paths: Optional[List[str]] = []

    # 新增字段
    storage_type: str = "ssd" # 'ssd', 'hdd', 'cloud'
    compression_level: int = 1 # 1-9
    sync_strategy: str = "mirror" # 'mirror', 'incremental'

    # 远程备份支持
    host_id: Optional[str] = "local" # 对应 docker_hosts 中的 id

    # PostgreSQL 支持
    pgsql_host_id: Optional[str] = None # 对应 pgsql_hosts 中的 id
    db_names: Optional[List[str]] = []  # 要备份的数据库列表

    # 代码仓库归档支持（gitea / github 两个模式共用）
    # 连接信息复用 config.gitea / config.github
    repo_list: Optional[List[str]] = []  # 要备份的仓库 full_name 列表；留空 = 全部可见仓库
    repo_format: str = "tar.gz"          # 'tar.gz' | 'zip'
    repo_ref: Optional[str] = ""         # 留空 = 各仓库自己的默认分支

    # ===== 保留策略（P1）=====
    retention_count: int = 0             # 最多保留份数；0 = 不限
    retention_days: int = 0              # 最长保留天数；0 = 不限
    # ===== 校验与通知（P1）=====
    verify_after_backup: bool = False    # 备份完成后做一次完整性校验
    notify: bool = True                  # 是否发送通知
    # ===== 高级（P2）=====
    dst_path_secondary: Optional[str] = ""  # 第二目的地（异地副本），留空 = 不复制
    timeout_min: int = 0                 # 单次执行超时（分钟）；0 = 不限制
    retries: int = 0                     # 失败重试次数
    bandwidth_limit: int = 0             # 带宽限制 KB/s（仅云盘 sync 生效）；0 = 不限

class BackupHistorySchema(BaseModel):
    id: int
    task_id: str
    task_name: str
    start_time: datetime
    end_time: Optional[datetime]
    status: str
    mode: str
    size: float
    file_count: int = 0
    message: Optional[str]
    output_path: Optional[str] = None
    checksum: Optional[str] = None
    phase: Optional[str] = None
    progress: int = 0
    run_trigger: Optional[str] = "manual"
    restored_at: Optional[datetime] = None

    class Config:
        from_attributes = True
