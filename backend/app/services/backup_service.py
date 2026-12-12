import os
import re
import time
import hashlib
import subprocess
import tarfile
import shutil
import asyncio
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select, update, delete, desc
from app.db.session import AsyncSessionLocal
from app.models.backup import BackupHistory
from app.utils.logger import logger
from app.core.config_manager import get_config, save_config
from app.services.notification_service import NotificationService
from app.services.pgsql_service import PostgresService
from app.schemas.pgsql import PostgresConfig

MiB = 1024 * 1024


class BackupService:
    _scheduler = None
    _is_running = False
    # 同一任务串行执行锁：{task_id: asyncio.Lock}
    _task_locks: Dict[str, "asyncio.Lock"] = {}
    # 全局并发信号量：限制同时运行的备份数量，避免同时抢磁盘/带宽
    _semaphore: Optional["asyncio.Semaphore"] = None
    # 定时任务的挂载错误：{task_id: error_message}，供前端展示"计划无效"
    _schedule_errors: Dict[str, str] = {}

    # ------------------------------------------------------------------ 调度器
    @classmethod
    def get_scheduler(cls):
        if cls._scheduler is None:
            import pytz
            tz_name = os.getenv("TZ", "UTC")
            try:
                tz = pytz.timezone(tz_name)
            except Exception:
                tz = pytz.UTC
            cls._scheduler = AsyncIOScheduler(timezone=tz)
        return cls._scheduler

    @classmethod
    async def start_scheduler(cls):
        if not cls._is_running:
            cls.get_scheduler().start()
            cls._is_running = True
            cls._get_semaphore()  # 在事件循环内预创建并发信号量
            logger.info(f"⏰ [Backup] 定时任务调度器已启动 (时区: {os.getenv('TZ', 'UTC')})")
            await cls.reload_tasks()

    @staticmethod
    def validate_schedule(schedule_type: str, schedule_value: Any) -> Tuple[bool, str]:
        """校验运行计划是否合法；返回 (ok, error)。"""
        try:
            if schedule_type == "cron":
                if not schedule_value or not str(schedule_value).strip():
                    return False, "Cron 表达式为空"
                CronTrigger.from_crontab(str(schedule_value).strip())
                return True, ""
            if schedule_type == "interval":
                minutes = int(schedule_value)
                if minutes <= 0:
                    return False, "间隔分钟数必须大于 0"
                return True, ""
            return False, f"未知的运行频率类型: {schedule_type}"
        except Exception as e:
            return False, f"计划格式非法: {e}"

    @classmethod
    async def reload_tasks(cls):
        """从 config.json 加载并重载所有定时任务"""
        scheduler = cls.get_scheduler()
        scheduler.remove_all_jobs()
        cls._schedule_errors = {}
        config = get_config()
        tasks = config.get("backup_tasks", [])

        import pytz
        tz_name = os.getenv("TZ", "UTC")
        try:
            tz = pytz.timezone(tz_name)
        except Exception:
            tz = pytz.UTC

        for task in tasks:
            if not task.get("enabled", True):
                continue

            task_id = task.get("id")
            try:
                schedule_type = task.get("schedule_type")  # 'cron' or 'interval'
                schedule_value = task.get("schedule_value")

                ok, err = cls.validate_schedule(schedule_type, schedule_value)
                if not ok:
                    cls._schedule_errors[task_id] = err
                    logger.error(f"❌ [Backup] 任务《{task.get('name')}》的计划无效，未挂载: {err}")
                    continue

                if schedule_type == "cron":
                    trigger = CronTrigger.from_crontab(str(schedule_value).strip(), timezone=tz)
                else:
                    trigger = IntervalTrigger(minutes=int(schedule_value), timezone=tz)

                scheduler.add_job(
                    cls.run_backup_task,
                    trigger=trigger,
                    args=[task_id],
                    kwargs={"trigger_type": "schedule"},
                    id=f"backup_{task_id}",
                    replace_existing=True
                )
                logger.info(f"✅ [Backup] 已挂载定时任务: {task.get('name')} ({schedule_value})")
            except Exception as e:
                cls._schedule_errors[task_id] = str(e)
                logger.error(f"❌ [Backup] 加载任务 {task.get('name')} 失败: {e}")

    @classmethod
    def get_schedule_status(cls) -> List[Dict[str, Any]]:
        """返回每个任务的挂载状态与下次执行时间。"""
        scheduler = cls.get_scheduler()
        result = []
        for task in get_config().get("backup_tasks", []):
            tid = task.get("id")
            job = scheduler.get_job(f"backup_{tid}") if tid else None
            nxt = None
            if job is not None and getattr(job, "next_run_time", None):
                try:
                    nxt = job.next_run_time.isoformat()
                except Exception:
                    nxt = str(job.next_run_time)
            result.append({
                "task_id": tid,
                "enabled": bool(task.get("enabled", True)),
                "mounted": job is not None,
                "next_run": nxt,
                "error": cls._schedule_errors.get(tid),
            })
        return result

    @classmethod
    async def reconcile_stale_running(cls) -> int:
        """服务重启时，把上次未跑完、仍停留在 running 的记录标记为失败（中断）。"""
        try:
            async with AsyncSessionLocal() as db:
                res = await db.execute(select(BackupHistory).where(BackupHistory.status == "running"))
                rows = res.scalars().all()
                for row in rows:
                    await db.execute(
                        update(BackupHistory)
                        .where(BackupHistory.id == row.id)
                        .values(
                            status="failed",
                            end_time=datetime.now(),
                            phase="中断",
                            message="服务重启，任务被中断",
                        )
                    )
                await db.commit()
                if rows:
                    logger.warning(f"🧹 [Backup] 已将 {len(rows)} 条遗留 running 记录标记为中断")
                return len(rows)
        except Exception as e:
            logger.error(f"❌ [Backup] 对账遗留记录失败: {e}")
            return 0

    # ------------------------------------------------------------------ 并发控制
    @classmethod
    def _get_lock(cls, task_id: str) -> "asyncio.Lock":
        lock = cls._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            cls._task_locks[task_id] = lock
        return lock

    @classmethod
    def _get_semaphore(cls) -> "asyncio.Semaphore":
        if cls._semaphore is None:
            try:
                limit = max(1, int(os.getenv("BACKUP_MAX_CONCURRENCY", "2")))
            except Exception:
                limit = 2
            cls._semaphore = asyncio.Semaphore(limit)
        return cls._semaphore

    # ------------------------------------------------------------------ 执行入口
    @classmethod
    async def run_backup_task(cls, task_id: str, trigger_type: str = "schedule"):
        """执行备份任务的核心入口（带并发保护：同一任务串行、全局并发受限）。"""
        lock = cls._get_lock(task_id)
        if lock.locked():
            logger.warning(f"⏭️ [Backup] 任务 {task_id} 正在执行中，本次触发跳过（避免并发写同一目标）")
            return
        async with lock:
            async with cls._get_semaphore():
                await cls._run_backup_task_impl(task_id, trigger_type)

    @classmethod
    async def _update_history(cls, history_id: Optional[int], **fields):
        if not history_id:
            return
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(update(BackupHistory).where(BackupHistory.id == history_id).values(**fields))
                await db.commit()
        except Exception as e:
            logger.warning(f"⚠️ [Backup] 更新执行记录失败: {e}")

    @classmethod
    async def _run_backup_task_impl(cls, task_id: str, trigger_type: str = "schedule"):
        from app.services.docker_service import DockerService  # noqa: F401 (保留依赖加载位置)
        config = get_config()
        tasks = config.get("backup_tasks", [])
        task = next((t for t in tasks if t.get("id") == task_id), None)

        if not task:
            logger.error(f"❌ [Backup] 找不到任务 ID: {task_id}")
            return

        host_id = task.get("host_id", "local")
        is_remote = host_id != "local"

        # 1. 初始化执行记录
        history_id = None
        try:
            async with AsyncSessionLocal() as db:
                history = BackupHistory(
                    task_id=task_id,
                    task_name=task.get("name"),
                    mode=task.get("mode"),
                    status="running",
                    phase="准备",
                    progress=0,
                    run_trigger=trigger_type,
                )
                db.add(history)
                await db.commit()
                await db.refresh(history)
                history_id = history.id
        except Exception as e:
            logger.error(f"❌ [Backup] 创建执行记录失败: {e}")

        start_time = time.time()
        logger.info(f"🚀 [Backup] 开始执行备份任务: {task.get('name')} ({'远程' if is_remote else '本地'}, 触发={trigger_type})")

        success = False
        message = ""
        output_path = ""
        total_size = 0.0
        file_count = 0
        checksum = None

        retries = max(0, int(task.get("retries", 0) or 0))
        timeout_min = int(task.get("timeout_min", 0) or 0)
        timeout_sec = timeout_min * 60 if timeout_min > 0 else None
        attempt = 0

        while attempt <= retries:
            try:
                await cls._update_history(history_id, phase="执行中", progress=5)
                coro = cls._perform_backup(task, config, history_id)
                res = await (asyncio.wait_for(coro, timeout=timeout_sec) if timeout_sec else coro)
                output_path = res.get("output_path", "")
                total_size = res.get("total_size", 0.0)
                file_count = res.get("file_count", 0)
                checksum = res.get("checksum")
                success = True
                message = res.get("message", "")
                break
            except asyncio.TimeoutError:
                success = False
                message = f"执行超时（超过 {timeout_min} 分钟）"
                logger.error(f"❌ [Backup] 任务 {task.get('name')} 超时")
            except Exception as e:
                success = False
                message = str(e)
                logger.error(f"❌ [Backup] 任务 {task.get('name')} 运行时异常: {e}")

            attempt += 1
            if attempt <= retries and not success:
                await cls._update_history(history_id, phase=f"重试 {attempt}/{retries}", progress=5)
                backoff = min(30, 3 * attempt)
                logger.info(f"🔁 [Backup] 任务 {task.get('name')} {backoff}s 后第 {attempt} 次重试")
                await asyncio.sleep(backoff)

        # 2. 备份后完整性校验
        if success and task.get("verify_after_backup") and output_path and os.path.isfile(output_path):
            await cls._update_history(history_id, phase="校验中", progress=95)
            vok, vmsg = await asyncio.to_thread(
                cls._verify_archive, output_path, task.get("mode", "7z"), task.get("password")
            )
            if not vok:
                success = False
                message = f"备份完成但完整性校验失败: {vmsg}"
            else:
                message = (message + "；校验通过") if message else "校验通过"

        # 3. 第二目的地（异地副本）
        if success and output_path and os.path.isfile(output_path) and task.get("dst_path_secondary"):
            try:
                sec = task["dst_path_secondary"]
                os.makedirs(sec, exist_ok=True)
                shutil.copy2(output_path, os.path.join(sec, os.path.basename(output_path)))
                message = (message + "；已复制到第二目的地") if message else "已复制到第二目的地"
            except Exception as e:
                logger.warning(f"⚠️ [Backup] 复制到第二目的地失败: {e}")
                message = (message + f"；第二目的地复制失败: {e}") if message else f"第二目的地复制失败: {e}"

        # 4. 更新执行记录
        await cls._update_history(
            history_id,
            status="success" if success else "failed",
            end_time=datetime.now(),
            size=total_size,
            file_count=file_count,
            message=(message or "")[:500],
            output_path=output_path,
            checksum=checksum,
            phase="完成" if success else "失败",
            progress=100 if success else 0,
        )

        # 5. 保留策略清理
        if success:
            try:
                removed = await cls.prune_old_backups(task_id, task)
                if removed:
                    logger.info(f"🗑️ [Backup] 任务《{task.get('name')}》按保留策略清理了 {removed} 份旧备份")
            except Exception as e:
                logger.warning(f"⚠️ [Backup] 保留策略清理失败: {e}")

        duration = time.time() - start_time
        logger.info(f"🏁 [Backup] 任务 {task.get('name')} 执行完毕 (耗时: {duration:.1f}s, 状态: {'成功' if success else '失败'})")

        # 6. 发送通知
        if task.get("notify", True):
            try:
                event = "backup.success" if success else "backup.failed"
                title = "备份成功" if success else "备份失败"
                msg = f"任务: {task.get('name')}\n模式: {task.get('mode')}\n耗时: {duration:.1f}s"
                if not success:
                    msg += f"\n错误: {message}"
                else:
                    msg += f"\n大小: {total_size:.2f} MB\n文件数: {file_count}"
                await NotificationService.emit(event, title, msg)
            except Exception as e:
                logger.warning(f"⚠️ [Backup] 发送通知失败: {e}")

    # ------------------------------------------------------------------ 备份核心
    @classmethod
    async def _perform_backup(cls, task: Dict[str, Any], config: Dict[str, Any], history_id: Optional[int] = None) -> Dict[str, Any]:
        mode = task.get("mode", "7z")
        src = task.get("src_path")
        dst_dir = task.get("dst_path")
        os.makedirs(dst_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base_name = os.path.basename(src.rstrip("/")) if src else "backup"
        host_id = task.get("host_id", "local")
        is_remote = host_id != "local"

        if mode == "pgsql":
            # --- PostgreSQL 备份逻辑 ---
            pgsql_host_id = task.get("pgsql_host_id")
            db_names = task.get("db_names", [])

            if not pgsql_host_id:
                raise Exception("未指定 PostgreSQL 主机")
            if not db_names:
                raise Exception("未指定要备份的数据库")

            pgsql_hosts = config.get("pgsql_hosts", [])
            host_info = next((h for h in pgsql_hosts if h.get("id") == pgsql_host_id), None)
            if not host_info:
                raise Exception(f"找不到 PostgreSQL 主机配置: {pgsql_host_id}")

            pgsql_config = PostgresConfig(**host_info)
            cls._require_binaries("pgsql")

            await cls._update_history(history_id, phase="数据库导出", progress=30)
            # 每次运行单独一个子目录，保证还原/清理只针对本次备份的文件
            run_dir = os.path.join(dst_dir, f"pgsql_{timestamp}")
            os.makedirs(run_dir, exist_ok=True)
            backup_files = []
            for dbname in db_names:
                logger.info(f"📦 [Backup] 正在备份数据库: {dbname}...")
                filename = await PostgresService.create_backup(pgsql_config, dbname)
                src_file = os.path.join("data", "backups", "pg", filename)
                dst_file = os.path.join(run_dir, filename)
                shutil.move(src_file, dst_file)
                backup_files.append(dst_file)

            total_size = sum(os.path.getsize(f) for f in backup_files) / MiB
            return {
                "success": True,
                "message": f"已成功备份 {len(db_names)} 个数据库: {', '.join(db_names)}",
                "output_path": run_dir,
                "total_size": total_size,
                "file_count": len(db_names),
                "checksum": None,
            }

        elif mode in ("gitea", "github"):
            # --- 代码仓库归档下载（Gitea / GitHub）---
            from app.services.git_repo_service import GitRepoService

            provider = mode
            label = "Gitea" if mode == "gitea" else "GitHub"
            repo_cfg = GitRepoService.load_config(provider)

            fmt = (task.get("repo_format") or task.get("gitea_format") or "tar.gz").strip()
            if fmt not in ("tar.gz", "zip"):
                fmt = "tar.gz"
            ref_override = (task.get("repo_ref") or task.get("gitea_ref") or "").strip()

            await cls._update_history(history_id, phase="获取仓库列表", progress=15)
            logger.info(f"🔍 [Backup] 正在获取 {label} 仓库列表...")
            all_repos = await GitRepoService.list_repos(provider)
            by_name = {r.get("full_name"): r for r in all_repos if r.get("full_name")}

            wanted = [n for n in (task.get("repo_list") or task.get("gitea_repos") or []) if n]
            if wanted:
                targets = [by_name[n] for n in wanted if n in by_name]
                missing = [n for n in wanted if n not in by_name]
            else:
                targets = list(by_name.values())
                missing = []

            if not targets:
                raise Exception(f"没有可下载的仓库（{label} 未返回仓库，或所选仓库已不可见）")

            await cls._update_history(history_id, phase="下载归档", progress=40)
            logger.info(f"📦 [Backup] 准备从 {label} 下载 {len(targets)} 个仓库归档（{fmt}）")
            run_dir = os.path.join(dst_dir, f"repo_{timestamp}")
            os.makedirs(run_dir, exist_ok=True)
            backup_files: List[str] = []
            failures: List[str] = []

            for repo in targets:
                owner = (repo.get("owner") or {}).get("login") or ""
                name = repo.get("name") or ""
                full = repo.get("full_name") or f"{owner}/{name}"
                if not owner or not name:
                    failures.append(f"{full}: 仓库信息不完整")
                    continue

                ref = ref_override or (repo.get("default_branch") or "main")
                safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "_", ref)
                filename = f"{owner}_{name}-{safe_ref}_{timestamp}.{fmt}"
                dest = os.path.join(run_dir, filename)

                try:
                    await GitRepoService.download_archive(repo_cfg, owner, name, ref, fmt, dest)
                    backup_files.append(dest)
                    logger.info(f"✅ [Backup] 已下载 {full} ({ref}) → {filename}")
                except Exception as e:
                    failures.append(f"{full}: {e}")
                    logger.error(f"❌ [Backup] 下载 {full} 失败: {e}")

            total_size = sum(os.path.getsize(f) for f in backup_files) / MiB if backup_files else 0

            if failures:
                raise Exception(
                    f"{label} 已下载 {len(backup_files)}/{len(targets)} 个仓库，"
                    f"{len(failures)} 个失败：" + "; ".join(failures[:3]) + ("…" if len(failures) > 3 else "")
                )
            if not backup_files:
                raise Exception(f"{label} 所有仓库都下载失败")

            message = f"{label}：已下载 {len(backup_files)} 个仓库归档（{fmt}）"
            if missing:
                message += f"；{len(missing)} 个所选仓库已不可见，已跳过"
            return {
                "success": True,
                "message": message,
                "output_path": run_dir,
                "total_size": total_size,
                "file_count": len(backup_files),
                "checksum": None,
            }

        elif is_remote:
            return await cls._perform_remote_backup(task, config, dst_dir, src, base_name, timestamp, history_id)

        else:
            # --- 本地备份逻辑 ---
            if not src or not os.path.exists(src):
                raise Exception(f"源路径不存在: {src}")

            await cls._check_disk_space(dst_dir, src)
            cls._require_binaries(mode)

            if mode == "7z":
                output_path = os.path.join(dst_dir, f"{base_name}_{timestamp}.7z")
                await cls._update_history(history_id, phase="压缩打包", progress=40)
                ok, msg, count = await asyncio.to_thread(
                    cls._run_7z, src, output_path,
                    password=task.get("password"),
                    ignore_patterns=task.get("ignore_patterns"),
                    level=task.get("compression_level", 1),
                    storage_type=task.get("storage_type", "ssd"),
                    include_paths=task.get("include_paths"),
                )
                if not ok:
                    raise Exception(msg)
                return cls._success_payload(output_path, msg, count)
            elif mode == "tar":
                output_path = os.path.join(dst_dir, f"{base_name}_{timestamp}.tar.gz")
                await cls._update_history(history_id, phase="打包归档", progress=40)
                ok, msg, count = await asyncio.to_thread(cls._run_tar, src, output_path, task.get("ignore_patterns"), task.get("include_paths"))
                if not ok:
                    raise Exception(msg)
                return cls._success_payload(output_path, msg, count)
            elif mode == "sync":
                output_path = os.path.join(dst_dir, base_name)
                await cls._update_history(history_id, phase="同步文件", progress=40)
                ok, msg = await asyncio.to_thread(
                    cls._run_sync, src, output_path,
                    ignore_patterns=task.get("ignore_patterns"),
                    storage_type=task.get("storage_type", "ssd"),
                    strategy=task.get("sync_strategy", "mirror"),
                    bandwidth_limit=task.get("bandwidth_limit", 0),
                    include_paths=task.get("include_paths"),
                )
                if not ok:
                    raise Exception(msg)
                count = await asyncio.to_thread(cls._count_files, output_path)
                total = await asyncio.to_thread(cls._dir_size, output_path)
                return {
                    "success": True,
                    "message": f"同步完成（{count} 个文件）",
                    "output_path": output_path,
                    "total_size": total / MiB,
                    "file_count": count,
                    "checksum": None,
                }
            else:
                raise Exception(f"不支持的备份模式: {mode}")

    @staticmethod
    def _success_payload(path: str, message: str, count: int) -> Dict[str, Any]:
        size = os.path.getsize(path) / MiB if os.path.isfile(path) else 0
        return {
            "success": True,
            "message": message,
            "output_path": path,
            "total_size": size,
            "file_count": count,
            "checksum": BackupService._sha256(path) if os.path.isfile(path) else None,
        }

    @classmethod
    async def _perform_remote_backup(cls, task, config, dst_dir, src, base_name, timestamp, history_id=None) -> Dict[str, Any]:
        """远程 SSH 备份：扫描 -> 过滤 -> 远程打包 -> SFTP 拉回。"""
        from app.services.docker_service import DockerService
        from app.utils.backup_filter import BackupFilter

        host_id = task.get("host_id")
        hosts = config.get("docker_hosts", [])
        host_config = next((h for h in hosts if h.get("id") == host_id), None)
        if not host_config:
            raise Exception(f"找不到远程主机配置: {host_id}")

        service = DockerService(host_config)

        await cls._update_history(history_id, phase="扫描远程文件", progress=20)
        logger.info("🔍 [Backup] 正在扫描远程文件列表...")
        find_res = service.exec_command("find . -type f", cwd=src)
        if not find_res["success"]:
            raise Exception(f"无法扫描远程目录: {find_res['stderr']}")

        all_remote_paths = find_res["stdout"].strip().split("\n")
        all_remote_paths = [p[2:] if p.startswith("./") else p for p in all_remote_paths]

        flt = BackupFilter(task.get("ignore_patterns", []))
        allowed_paths = flt.filter_paths(all_remote_paths, task.get("include_paths"))
        if not allowed_paths:
            raise Exception("过滤后没有发现需要备份的文件")

        remote_list_file = f"/tmp/lens_list_{task.get('id')}.txt"
        list_content = "\n".join(allowed_paths)
        if not service.write_file(remote_list_file, list_content):
            raise Exception("无法上传备份清单到远程主机")

        mode = task.get("mode", "tar")
        password = task.get("password")
        await cls._update_history(history_id, phase="远程打包", progress=45)

        if mode == "7z":
            ext = ".7z"
            remote_tmp_file = f"/tmp/lens_bk_{task.get('id')}_{timestamp}.7z"
            backup_cmd = f"cd {src} && 7z a {remote_tmp_file} @{remote_list_file}"
            if password:
                backup_cmd += f" -p{password} -mhe=on"
        else:
            ext = ".tar.gz"
            remote_tmp_file = f"/tmp/lens_bk_{task.get('id')}_{timestamp}.tar.gz"
            backup_cmd = f"tar -czf {remote_tmp_file} -C {src} -T {remote_list_file}"

        logger.info(f"📦 [Backup] 正在远程执行精准打包 ({mode})...")
        res = service.exec_command(backup_cmd)
        service.exec_command(f"rm {remote_list_file}")
        if not res["success"]:
            err_msg = res["stderr"]
            if mode == "7z" and "not found" in err_msg.lower():
                err_msg = "远程主机未安装 7zip，请安装或改用 tar 模式。"
            raise Exception(f"远程打包失败: {err_msg}")

        local_tmp_path = os.path.join(dst_dir, f"{base_name}_{timestamp}{ext}")
        await cls._update_history(history_id, phase="拉取备份", progress=75)
        logger.info(f"🚚 [Backup] 正在拉取远程备份文件 ({mode}) 到本地...")

        def download_remote():
            import paramiko
            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                ssh.connect(
                    host_config.get("ssh_host"),
                    port=host_config.get("ssh_port", 22),
                    username=host_config.get("ssh_user"),
                    password=host_config.get("ssh_pass"),
                )
                sftp = ssh.open_sftp()
                sftp.get(remote_tmp_file, local_tmp_path)
                sftp.remove(remote_tmp_file)
                sftp.close()
                return True
            except Exception as de:
                logger.error(f"SFTP Download Error: {de}")
                return False
            finally:
                ssh.close()

        if not await asyncio.to_thread(download_remote):
            raise Exception("从远程服务器拉取文件失败")

        return cls._success_payload(local_tmp_path, "远程备份完成", len(allowed_paths))

    # ------------------------------------------------------------------ 还原
    @classmethod
    async def run_restore_task(
        cls,
        history_id: int,
        clear_dst: bool = False,
        target_path: Optional[str] = None,
        dry_run: bool = False,
        single_path: Optional[str] = None,
        snapshot: bool = False,
    ):
        """还原备份的核心入口（只执行一次，支持指定目标/单文件/演练/还原前快照）。"""
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(BackupHistory).where(BackupHistory.id == history_id))
            history = result.scalar_one_or_none()
            if not history:
                return False, "未找到历史记录"

        config = get_config()
        tasks = config.get("backup_tasks", [])
        task = next((t for t in tasks if t.get("id") == history.task_id), None)
        if not task:
            return False, "未找到关联的任务配置（任务可能已被删除）"

        mode = history.mode

        if mode in ("gitea", "github"):
            return False, "代码仓库归档是每个仓库一个 tar.gz/zip 快照，没有自动还原流程，请手动解压"

        if not history.output_path:
            return False, "该记录没有可还原的文件（可能已被保留策略清理）"

        if mode == "pgsql":
            return await cls._restore_pgsql(history, task, config, dry_run=dry_run)

        if task.get("host_id", "local") != "local":
            return False, "远程 SSH 任务的备份文件在本地，但源路径在远程主机上；请先下载备份文件，再在远程主机手动还原"

        src_file = history.output_path
        dst_dir = target_path or task.get("src_path")
        password = task.get("password")

        if not dst_dir:
            return False, "未指定还原目标目录"
        if not os.path.exists(src_file):
            return False, f"备份文件已丢失: {src_file}"

        if dry_run:
            return True, f"[演练] 将把 {src_file} 还原到 {dst_dir}" + (f"（仅文件 {single_path}）" if single_path else "")

        # 还原前快照（目录存在且非清空还原时）
        if snapshot and os.path.isdir(dst_dir):
            snap = f"{dst_dir.rstrip('/')}_pre_restore_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            try:
                shutil.copytree(dst_dir, snap)
                logger.info(f"📸 [Backup] 还原前已快照目标目录到: {snap}")
            except Exception as e:
                logger.warning(f"⚠️ [Backup] 还原前快照失败（继续还原）: {e}")

        if clear_dst and os.path.exists(dst_dir):
            logger.warning(f"🧹 [Backup] 正在清空目标目录: {dst_dir}")
            try:
                for item in os.listdir(dst_dir):
                    item_path = os.path.join(dst_dir, item)
                    if os.path.isfile(item_path) or os.path.islink(item_path):
                        os.unlink(item_path)
                    elif os.path.isdir(item_path):
                        shutil.rmtree(item_path)
            except Exception as e:
                return False, f"清空目标目录失败: {str(e)}"

        logger.info(f"⏪ [Backup] 开始还原 ({'清空' if clear_dst else '覆盖'}): {task.get('name')} -> {dst_dir}")

        success, message = await asyncio.to_thread(
            cls._restore_local_file, mode, src_file, dst_dir, password, single_path
        )

        if success:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    update(BackupHistory).where(BackupHistory.id == history_id).values(restored_at=datetime.now())
                )
                await db.commit()
            logger.info(f"✨ [Backup] 任务 {task.get('name')} 还原成功")
        else:
            logger.error(f"❌ [Backup] 还原失败: {message}")
        return success, message

    @classmethod
    def _restore_local_file(cls, mode, src_file, dst_dir, password=None, single_path=None):
        """本地文件/目录还原的同步实现（只执行一次）。"""
        try:
            os.makedirs(dst_dir, exist_ok=True)
            if mode == "7z":
                cmd = ["7z", "x", src_file, f"-o{dst_dir}", "-y"]
                if password:
                    cmd.append(f"-p{password}")
                if single_path:
                    cmd.append(single_path)
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode != 0:
                    return False, res.stderr
                return True, "还原成功"
            elif mode == "tar":
                cls._safe_extract_tar(src_file, dst_dir, single_path)
                return True, "还原成功"
            elif mode == "sync":
                cmd = ["rsync", "-av", "--delete", src_file.rstrip("/") + "/", dst_dir.rstrip("/") + "/"]
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode != 0:
                    return False, res.stderr
                return True, "还原成功"
            return False, f"不支持的还原模式: {mode}"
        except Exception as ex:
            return False, str(ex)

    @staticmethod
    def _safe_extract_tar(tar_path: str, dest: str, member: Optional[str] = None):
        """防路径穿越的 tar 解压（兼容不支持 filter 参数的老版本 Python）。"""
        dest_abs = os.path.abspath(dest)
        with tarfile.open(tar_path, "r:gz") as tar:
            members = [tar.getmember(member)] if member else tar.getmembers()
            safe = []
            for m in members:
                target = os.path.abspath(os.path.join(dest_abs, m.name))
                if not (target == dest_abs or target.startswith(dest_abs + os.sep)):
                    raise Exception(f"拒绝解压越界路径: {m.name}")
                if m.issym() or m.islnk():
                    link_target = os.path.abspath(os.path.join(os.path.dirname(target), m.linkname))
                    if not (link_target == dest_abs or link_target.startswith(dest_abs + os.sep)):
                        raise Exception(f"拒绝解压越界链接: {m.name}")
                safe.append(m)
            tar.extractall(path=dest_abs, members=safe)

    @classmethod
    async def _restore_pgsql(cls, history, task, config, dry_run: bool = False):
        """PostgreSQL 备份还原：从 output_path（文件或目录）逐个 .bak 还原。"""
        pgsql_host_id = task.get("pgsql_host_id")
        if not pgsql_host_id:
            return False, "任务未配置 PostgreSQL 主机"
        host_info = next((h for h in config.get("pgsql_hosts", []) if h.get("id") == pgsql_host_id), None)
        if not host_info:
            return False, f"找不到 PostgreSQL 主机配置: {pgsql_host_id}"
        pgsql_config = PostgresConfig(**host_info)

        p = history.output_path
        files: List[str] = []
        if p and os.path.isdir(p):
            files = [os.path.join(p, f) for f in os.listdir(p) if f.endswith(".bak")]
        elif p and os.path.isfile(p):
            files = [p]
        if not files:
            return False, "未找到数据库备份文件"

        names = []
        for f in files:
            bn = os.path.basename(f)
            m = re.match(r"^(.*)_\d{8}_\d{6}\.bak$", bn)
            dbname = m.group(1) if m else bn.replace(".bak", "")
            names.append(f"{dbname}")

        if dry_run:
            return True, f"[演练] 将还原数据库: {', '.join(names)}"

        restored = []
        for f in files:
            bn = os.path.basename(f)
            m = re.match(r"^(.*)_\d{8}_\d{6}\.bak$", bn)
            dbname = m.group(1) if m else bn.replace(".bak", "")
            try:
                await cls._run_pg_restore(pgsql_config, dbname, f)
                restored.append(dbname)
            except Exception as e:
                return False, f"数据库 {dbname} 还原失败: {e}"

        return True, f"已还原 {len(restored)} 个数据库: {', '.join(restored)}"

    @staticmethod
    async def _run_pg_restore(config: PostgresConfig, dbname: str, file_path: str):
        env = os.environ.copy()
        env["PGPASSWORD"] = config.password
        # 重建库（先断开连接再重建）
        try:
            await PostgresService.drop_database(config, dbname)
        except Exception as e:
            logger.warning(f"⚠️ [Backup] 删除数据库 {dbname} 失败（可能不存在）: {e}")
        await PostgresService.create_database(config, dbname)

        cmd = [
            "pg_restore",
            "-h", config.host,
            "-p", str(config.port),
            "-U", config.username,
            "-d", dbname,
            "-v",
            file_path,
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd, env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode not in (0, 1):
            raise Exception(stderr.decode(errors="replace"))

    # ------------------------------------------------------------------ 校验 / 保留 / 统计
    @staticmethod
    def _verify_archive(path: str, mode: str, password: Optional[str] = None) -> Tuple[bool, str]:
        if not os.path.exists(path):
            return False, "文件不存在"
        if os.path.isdir(path):
            if mode == "pgsql":
                files = [os.path.join(path, f) for f in os.listdir(path) if f.endswith(".bak")]
                if not files:
                    return False, "目录内没有 .bak 备份文件"
                bad = []
                for f in files:
                    r = subprocess.run(["pg_restore", "-l", f], capture_output=True, text=True)
                    if r.returncode != 0:
                        bad.append(os.path.basename(f))
                return (True, f"{len(files)} 个数据库备份校验通过") if not bad else (False, f"以下文件校验失败: {', '.join(bad)}")
            return True, "目录型备份跳过校验"
        try:
            if mode == "7z":
                cmd = ["7z", "t", path]
                if password:
                    cmd.append(f"-p{password}")
                r = subprocess.run(cmd, capture_output=True, text=True)
                return (True, "7z 校验通过") if r.returncode == 0 else (False, (r.stderr or r.stdout)[-300:])
            if mode == "tar":
                r = subprocess.run(["tar", "-tzf", path], capture_output=True, text=True)
                return (True, "tar 校验通过") if r.returncode == 0 else (False, r.stderr[-300:])
            if mode == "pgsql":
                r = subprocess.run(["pg_restore", "-l", path], capture_output=True, text=True)
                return (True, "PG 备份校验通过") if r.returncode == 0 else (False, r.stderr[-300:])
            return True, "该模式无需校验"
        except Exception as e:
            return False, str(e)

    @classmethod
    async def prune_old_backups(cls, task_id: str, task: Optional[Dict[str, Any]] = None) -> int:
        """按保留份数 / 天数清理旧备份（删除历史记录及其文件）。"""
        task = task or {}
        count = int(task.get("retention_count", 0) or 0)
        days = int(task.get("retention_days", 0) or 0)
        if count <= 0 and days <= 0:
            return 0

        removed = 0
        now = datetime.now()
        try:
            async with AsyncSessionLocal() as db:
                res = await db.execute(
                    select(BackupHistory)
                    .where(BackupHistory.task_id == task_id, BackupHistory.status == "success")
                    .order_by(desc(BackupHistory.start_time))
                )
                rows = res.scalars().all()

                to_delete = []
                for idx, row in enumerate(rows):
                    keep = True
                    if count > 0 and idx >= count:
                        keep = False
                    if days > 0 and row.start_time and (now - row.start_time).days > days:
                        keep = False
                    if idx == 0:
                        keep = True  # 永远保留最新一份
                    if not keep:
                        to_delete.append(row)

                for row in to_delete:
                    p = row.output_path
                    if p and os.path.isfile(p):
                        try:
                            os.remove(p)
                            logger.info(f"🗑️ [Backup] 已删除旧备份文件: {p}")
                        except Exception as e:
                            logger.warning(f"⚠️ [Backup] 删除旧备份文件失败 {p}: {e}")
                    elif p and os.path.isdir(p) and os.path.basename(p.rstrip("/\\")).startswith(("pgsql_", "repo_")):
                        # PostgreSQL / 仓库归档每次运行一个独立子目录，可安全整目录删除
                        try:
                            shutil.rmtree(p)
                            logger.info(f"🗑️ [Backup] 已删除旧备份目录: {p}")
                        except Exception as e:
                            logger.warning(f"⚠️ [Backup] 删除旧备份目录失败 {p}: {e}")
                    await db.execute(delete(BackupHistory).where(BackupHistory.id == row.id))
                    removed += 1
                await db.commit()
        except Exception as e:
            logger.error(f"❌ [Backup] 保留策略清理异常: {e}")
            return 0
        return removed

    @classmethod
    async def cleanup_all(cls) -> int:
        removed = 0
        for task in get_config().get("backup_tasks", []):
            try:
                removed += await cls.prune_old_backups(task.get("id"), task)
            except Exception as e:
                logger.warning(f"⚠️ [Backup] 清理任务 {task.get('id')} 失败: {e}")
        return removed

    @classmethod
    async def get_stats(cls) -> Dict[str, Any]:
        tasks = get_config().get("backup_tasks", [])
        async with AsyncSessionLocal() as db:
            res = await db.execute(select(BackupHistory))
            rows = res.scalars().all()
        success = sum(1 for r in rows if r.status == "success")
        failed = sum(1 for r in rows if r.status == "failed")
        running = sum(1 for r in rows if r.status == "running")
        total_size = sum((r.size or 0) for r in rows if r.status == "success")
        starts = [r.start_time for r in rows if r.start_time]
        last = max(starts) if starts else None
        return {
            "task_count": len(tasks),
            "enabled_count": sum(1 for t in tasks if t.get("enabled", True)),
            "history_count": len(rows),
            "success_count": success,
            "failed_count": failed,
            "running_count": running,
            "total_size_mb": round(total_size, 2),
            "last_run": last.isoformat() if last else None,
        }

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _sha256(path: str) -> Optional[str]:
        try:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            return h.hexdigest()
        except Exception:
            return None

    @staticmethod
    def _count_files(path: str) -> int:
        if os.path.isfile(path):
            return 1
        if not os.path.isdir(path):
            return 0
        n = 0
        for _root, _dirs, files in os.walk(path):
            n += len(files)
        return n

    @staticmethod
    def _dir_size(path: str) -> int:
        if os.path.isfile(path):
            try:
                return os.path.getsize(path)
            except Exception:
                return 0
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except Exception:
                    pass
        return total

    @staticmethod
    def _require_binaries(mode: str):
        """依赖预检：缺少外部命令时给出清晰提示，而不是运行时莫名失败。"""
        need_map = {
            "7z": ["7z"],
            "tar": ["tar"],
            "sync": ["rsync"],
            "pgsql": ["pg_dump", "pg_restore"],
        }
        need = need_map.get(mode, [])
        missing = [b for b in need if shutil.which(b) is None]
        if missing:
            raise Exception(f"缺少依赖命令: {', '.join(missing)}，请先在执行环境安装后再试")

    @classmethod
    async def _check_disk_space(cls, dst_dir: str, src: Optional[str]):
        """备份前磁盘空间预检：空间过低直接失败，避免写坏半截文件。"""
        try:
            os.makedirs(dst_dir, exist_ok=True)
            usage = shutil.disk_usage(dst_dir)
            free = usage.free
            min_free = 50 * MiB
            if free < min_free:
                raise Exception(f"目标磁盘剩余空间不足: 仅剩 {free / MiB:.0f} MB")
            need = 0
            if src and os.path.isdir(src):
                need = await asyncio.to_thread(cls._dir_size, src)
            elif src and os.path.isfile(src):
                need = os.path.getsize(src)
            if need and free < need * 0.1:
                raise Exception(
                    f"目标磁盘剩余空间可能不足: 剩余 {free / MiB:.0f} MB, 源约 {need / MiB:.0f} MB"
                )
        except Exception as e:
            if "空间" in str(e):
                raise

    # ------------------------------------------------------------------ 底层执行
    @staticmethod
    def _run_7z(src, dst, password=None, ignore_patterns=None, level=1, storage_type="ssd", include_paths=None):
        """调用 7z 执行备份，使用预生成的清单文件。返回 (ok, message, file_count)。"""
        from app.utils.backup_filter import BackupFilter

        list_file = f"{dst}.list.txt"
        flt = BackupFilter(ignore_patterns or [])
        file_count = flt.generate_file_list(src, list_file, include_paths)

        if file_count == 0:
            if os.path.exists(list_file):
                os.remove(list_file)
            return False, "没有找到符合备份条件的文件", 0

        working_dir = os.path.dirname(src.rstrip("/"))
        cmd = ["7z", "a", dst, f"@{list_file}", f"-mx={level}"]

        if storage_type == "cloud":
            cmd.append("-mmt=on")
        elif storage_type == "hdd":
            cmd.append("-mmt=2")

        if password:
            cmd.append(f"-p{password}")
            cmd.append("-mhe=on")

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, cwd=working_dir)
            if os.path.exists(list_file):
                os.remove(list_file)
            if result.returncode == 0:
                return True, f"成功备份 {file_count} 个文件", file_count
            return False, result.stderr, 0
        except Exception as e:
            if os.path.exists(list_file):
                os.remove(list_file)
            return False, str(e), 0

    @staticmethod
    def _run_tar(src, dst, ignore_patterns=None, include_paths=None):
        """使用清单文件执行 tar 备份以支持过滤。返回 (ok, message, file_count)。"""
        from app.utils.backup_filter import BackupFilter

        list_file = f"{dst}.list.txt"
        flt = BackupFilter(ignore_patterns or [])
        file_count = flt.generate_file_list(src, list_file, include_paths)

        if file_count == 0:
            if os.path.exists(list_file):
                os.remove(list_file)
            return False, "没有符合条件的文件", 0

        working_dir = os.path.dirname(src.rstrip("/"))
        cmd = ["tar", "-czf", dst, "-T", list_file]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, cwd=working_dir)
            if os.path.exists(list_file):
                os.remove(list_file)
            if result.returncode == 0:
                return True, f"成功打包 {file_count} 个文件", file_count
            return False, result.stderr, 0
        except Exception as e:
            if os.path.exists(list_file):
                os.remove(list_file)
            return False, str(e), 0

    @staticmethod
    def _build_sync_list(src_abs, include_paths, ignore_patterns):
        """构建 rsync --files-from 清单（相对 src 的路径）。"""
        from app.utils.backup_filter import BackupFilter
        flt = BackupFilter(ignore_patterns or [])
        entries: List[str] = []
        seen = set()
        for inc in include_paths:
            inc = (inc or "").replace("\\", "/").strip().strip("/")
            full = os.path.join(src_abs, inc) if inc else src_abs
            if os.path.isfile(full):
                if not flt.is_ignored(full):
                    rel = os.path.relpath(full, src_abs).replace("\\", "/")
                    if rel not in seen:
                        seen.add(rel)
                        entries.append(rel)
            elif os.path.isdir(full):
                for root, dirs, files in os.walk(full):
                    dirs[:] = [d for d in dirs if not flt.is_ignored(os.path.join(root, d), True)]
                    for fn in files:
                        fp = os.path.join(root, fn)
                        if flt.is_ignored(fp):
                            continue
                        rel = os.path.relpath(fp, src_abs).replace("\\", "/")
                        if rel in seen:
                            continue
                        seen.add(rel)
                        entries.append(rel)
        return entries

    @staticmethod
    def _run_sync(src, dst, ignore_patterns=None, storage_type="ssd", strategy="mirror", bandwidth_limit=0, include_paths=None):
        """使用 rsync 执行增量同步（支持选择性备份）。返回 (ok, message)。"""
        list_file = None
        try:
            cmd = ["rsync", "-av"]
            if strategy == "mirror":
                cmd.append("--delete")

            if storage_type == "cloud":
                cmd.extend(["--no-owner", "--no-group", "--no-perms", "--size-only"])
                if bandwidth_limit and int(bandwidth_limit) > 0:
                    cmd.append(f"--bwlimit={int(bandwidth_limit)}")
            elif storage_type == "hdd":
                pass

            if include_paths:
                src_abs = os.path.abspath(src)
                entries = BackupService._build_sync_list(src_abs, include_paths, ignore_patterns)
                if not entries:
                    return False, "选择范围内没有可同步的文件"
                list_file = f"{dst}.synclist.txt"
                os.makedirs(os.path.dirname(list_file) or ".", exist_ok=True)
                with open(list_file, "w", encoding="utf-8") as f:
                    f.write("\n".join(entries))
                cmd.extend(["--files-from", list_file, src.rstrip("/") + "/", dst.rstrip("/") + "/"])
            else:
                cmd.extend([src.rstrip("/") + "/", dst.rstrip("/") + "/"])
                if ignore_patterns:
                    for p in ignore_patterns:
                        cmd.append(f"--exclude={p}")

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode == 0:
                return True, "OK"
            return False, result.stderr
        except Exception as e:
            return False, str(e)
        finally:
            if list_file and os.path.exists(list_file):
                try:
                    os.remove(list_file)
                except Exception:
                    pass

    @staticmethod
    def get_history(limit=50):
        """获取最近的备份记录（历史遗留占位接口）。"""
        pass
