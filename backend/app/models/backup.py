from sqlalchemy import Column, Integer, String, Boolean, DateTime, Float, Text
from app.db.session import Base
from datetime import datetime

class BackupHistory(Base):
    __tablename__ = "backup_history"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(String(50), index=True) # 对应 config.json 中的任务 ID
    task_name = Column(String(100))
    start_time = Column(DateTime, default=datetime.now)
    end_time = Column(DateTime, nullable=True)
    status = Column(String(20)) # 'running', 'success', 'failed', 'interrupted'
    mode = Column(String(20)) # '7z', 'tar', 'sync', 'pgsql', 'gitea', 'github'
    size = Column(Float, default=0) # 备份大小 (MB)
    file_count = Column(Integer, default=0) # 备份包含的文件数
    message = Column(Text, nullable=True) # 错误信息或摘要
    output_path = Column(String(500), nullable=True)
    checksum = Column(String(64), nullable=True) # 备份文件 sha256，用于完整性校验
    phase = Column(String(50), nullable=True) # 当前阶段：准备/打包/上传/校验...
    progress = Column(Integer, default=0) # 0-100 粗粒度进度
    run_trigger = Column(String(20), default="manual") # 'manual' | 'schedule'
    restored_at = Column(DateTime, nullable=True) # 最近一次成功还原时间
