from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks, Body
from fastapi.responses import FileResponse
from typing import List, Dict, Any, Optional
from app.core.config_manager import get_config, save_config
from app.services.backup_service import BackupService
from app.schemas.backup import BackupTaskSchema, BackupHistorySchema
from app.models.backup import BackupHistory
from app.db.session import get_db
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, func, delete
import uuid
import os
import asyncio

router = APIRouter()


# ------------------------------------------------------------------ 任务
@router.get("/tasks", response_model=List[BackupTaskSchema])
async def get_tasks():
    config = get_config()
    return config.get("backup_tasks", [])


def _validate_task_schedule(task: BackupTaskSchema):
    ok, err = BackupService.validate_schedule(task.schedule_type, task.schedule_value)
    if not ok:
        raise HTTPException(status_code=400, detail=f"运行计划非法: {err}")


@router.post("/tasks")
async def add_task(task: BackupTaskSchema):
    _validate_task_schedule(task)
    config = get_config()
    tasks = config.get("backup_tasks", [])

    new_task = task.dict()
    if not new_task.get("id"):
        new_task["id"] = str(uuid.uuid4())[:8]

    tasks.append(new_task)
    config["backup_tasks"] = tasks
    save_config(config)

    await BackupService.reload_tasks()
    return new_task


@router.put("/tasks/{task_id}")
async def update_task(task_id: str, task: BackupTaskSchema):
    _validate_task_schedule(task)
    config = get_config()
    tasks = config.get("backup_tasks", [])

    for i, t in enumerate(tasks):
        if t.get("id") == task_id:
            updated_task = task.dict()
            updated_task["id"] = task_id
            tasks[i] = updated_task
            config["backup_tasks"] = tasks
            save_config(config)
            await BackupService.reload_tasks()
            return updated_task

    raise HTTPException(status_code=404, detail="Task not found")


@router.post("/tasks/{task_id}/clone")
async def clone_task(task_id: str):
    config = get_config()
    tasks = config.get("backup_tasks", [])
    src = next((t for t in tasks if t.get("id") == task_id), None)
    if not src:
        raise HTTPException(status_code=404, detail="Task not found")
    new_task = dict(src)
    new_task["id"] = str(uuid.uuid4())[:8]
    new_task["name"] = f"{src.get('name', '任务')} (副本)"
    new_task["enabled"] = False  # 副本默认不启用，避免重复计划冲突
    tasks.append(new_task)
    config["backup_tasks"] = tasks
    save_config(config)
    await BackupService.reload_tasks()
    return new_task


@router.post("/tasks/batch")
async def batch_tasks(background_tasks: BackgroundTasks, payload: Dict[str, Any] = Body(...)):
    """批量操作：action ∈ enable | disable | run | delete，ids = 任务 id 列表。"""
    action = payload.get("action")
    ids = payload.get("ids") or []
    if action not in ("enable", "disable", "run", "delete"):
        raise HTTPException(status_code=400, detail="不支持的批量操作")
    if not ids:
        raise HTTPException(status_code=400, detail="未选择任务")

    if action == "run":
        for tid in ids:
            if background_tasks is not None:
                background_tasks.add_task(BackupService.run_backup_task, tid, "manual")
        return {"message": f"已启动 {len(ids)} 个任务"}

    config = get_config()
    tasks = config.get("backup_tasks", [])
    if action == "delete":
        tasks = [t for t in tasks if t.get("id") not in ids]
    else:
        target_enabled = action == "enable"
        for t in tasks:
            if t.get("id") in ids:
                t["enabled"] = target_enabled
    config["backup_tasks"] = tasks
    save_config(config)
    await BackupService.reload_tasks()
    return {"message": "操作完成"}


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: str):
    config = get_config()
    tasks = config.get("backup_tasks", [])

    new_tasks = [t for t in tasks if t.get("id") != task_id]
    if len(new_tasks) == len(tasks):
        raise HTTPException(status_code=404, detail="Task not found")

    config["backup_tasks"] = new_tasks
    save_config(config)
    await BackupService.reload_tasks()
    return {"message": "Task deleted"}


@router.post("/tasks/{task_id}/run")
async def run_task(task_id: str, background_tasks: BackgroundTasks):
    background_tasks.add_task(BackupService.run_backup_task, task_id, "manual")
    return {"message": "Backup task started in background"}


@router.get("/schedule-status")
async def schedule_status():
    """每个任务的定时挂载状态与下次执行时间。"""
    return BackupService.get_schedule_status()


@router.get("/stats")
async def backup_stats():
    return await BackupService.get_stats()


@router.post("/cleanup")
async def cleanup_backups():
    """立即按保留策略清理所有任务的旧备份。"""
    removed = await BackupService.cleanup_all()
    return {"message": f"已清理 {removed} 份旧备份", "removed": removed}


# ------------------------------------------------------------------ 历史
@router.get("/history", response_model=List[BackupHistorySchema])
async def get_history(
    task_id: Optional[str] = None,
    status: Optional[str] = None,
    mode: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
):
    query = select(BackupHistory)
    if task_id:
        query = query.where(BackupHistory.task_id == task_id)
    if status:
        query = query.where(BackupHistory.status == status)
    if mode:
        query = query.where(BackupHistory.mode == mode)
    if q:
        like = f"%{q}%"
        query = query.where(BackupHistory.task_name.like(like) | BackupHistory.message.like(like))

    result = await db.execute(
        query.order_by(desc(BackupHistory.start_time)).limit(limit).offset(offset)
    )
    return result.scalars().all()


@router.get("/history/count")
async def count_history(
    task_id: Optional[str] = None,
    status: Optional[str] = None,
    mode: Optional[str] = None,
    q: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    query = select(func.count()).select_from(BackupHistory)
    if task_id:
        query = query.where(BackupHistory.task_id == task_id)
    if status:
        query = query.where(BackupHistory.status == status)
    if mode:
        query = query.where(BackupHistory.mode == mode)
    if q:
        like = f"%{q}%"
        query = query.where(BackupHistory.task_name.like(like) | BackupHistory.message.like(like))
    total = (await db.execute(query)).scalar() or 0
    return {"total": total}


async def _get_history_or_404(db: AsyncSession, history_id: int) -> BackupHistory:
    res = await db.execute(select(BackupHistory).where(BackupHistory.id == history_id))
    row = res.scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="History not found")
    return row


@router.delete("/history/{history_id}")
async def delete_history(history_id: int, db: AsyncSession = Depends(get_db)):
    row = await _get_history_or_404(db, history_id)
    p = row.output_path
    if p and os.path.isfile(p):
        try:
            os.remove(p)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"删除备份文件失败: {e}")
    elif p and os.path.isdir(p) and os.path.basename(p.rstrip("/\\")).startswith(("pgsql_", "repo_")):
        import shutil
        try:
            shutil.rmtree(p)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"删除备份目录失败: {e}")
    await db.execute(delete(BackupHistory).where(BackupHistory.id == history_id))
    await db.commit()
    return {"message": "已删除该备份"}


@router.get("/history/{history_id}/download")
async def download_history(history_id: int, db: AsyncSession = Depends(get_db)):
    row = await _get_history_or_404(db, history_id)
    p = row.output_path
    if not p or not os.path.isfile(p):
        raise HTTPException(status_code=404, detail="备份文件不存在或不可下载（目录型备份请在目标目录查看）")
    return FileResponse(
        path=p,
        filename=os.path.basename(p),
        media_type="application/octet-stream",
    )


@router.post("/history/{history_id}/verify")
async def verify_history(history_id: int, db: AsyncSession = Depends(get_db)):
    row = await _get_history_or_404(db, history_id)
    if not row.output_path:
        raise HTTPException(status_code=400, detail="该记录没有可校验的文件")
    # 7z 加密备份需要密码才能校验
    password = None
    try:
        task = next((t for t in get_config().get("backup_tasks", []) if t.get("id") == row.task_id), None)
        if task:
            password = task.get("password")
    except Exception:
        pass
    ok, msg = await asyncio.to_thread(
        BackupService._verify_archive, row.output_path, row.mode, password
    )
    return {"success": ok, "message": msg}


@router.post("/history/{history_id}/restore")
async def restore_backup(
    history_id: int,
    background_tasks: BackgroundTasks,
    clear_dst: bool = False,
    target_path: Optional[str] = None,
    dry_run: bool = False,
    single_path: Optional[str] = None,
    snapshot: bool = False,
):
    if dry_run:
        ok, msg = await BackupService.run_restore_task(
            history_id, clear_dst=clear_dst, target_path=target_path,
            dry_run=True, single_path=single_path, snapshot=snapshot,
        )
        return {"success": ok, "message": msg}
    background_tasks.add_task(
        BackupService.run_restore_task, history_id, clear_dst, target_path, False, single_path, snapshot
    )
    return {"message": "还原任务已在后台启动"}


# ------------------------------------------------------------------ 路径浏览器
@router.get("/path-browser")
async def path_browser(path: str = "/"):
    """
    智能路径浏览器：获取指定目录下的文件和文件夹
    只读取元数据，不读取内容，适合网盘
    """
    def scan_path():
        if not os.path.exists(path):
            return {"current_path": path, "items": [], "error": "Path does not exist"}

        items = []
        try:
            for entry in os.scandir(path):
                try:
                    is_dir = entry.is_dir()
                    items.append({
                        "name": entry.name,
                        "is_dir": is_dir,
                        "path": entry.path,
                        "size": 0 if is_dir else entry.stat().st_size
                    })
                except Exception:
                    continue

            items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
            return {"current_path": path, "items": items}
        except Exception as e:
            return {"error": str(e)}

    res = await asyncio.to_thread(scan_path)
    if "error" in res and res["error"] != "Path does not exist":
        raise HTTPException(status_code=500, detail=res["error"])
    return res


# ------------------------------------------------------------------ 代码仓库
@router.get("/repos")
async def list_git_repos(provider: str = "gitea"):
    """列出代码托管账号可见的仓库，供备份任务挑选。

    provider: 'gitea' | 'github'
    连接信息复用「设置 → 第三方 API 集成」里对应的仓库集成配置。
    """
    from app.services.git_repo_service import GitRepoService

    try:
        repos = await GitRepoService.list_repos(provider)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))

    return [
        {
            "full_name": r.get("full_name"),
            "name": r.get("name"),
            "owner": (r.get("owner") or {}).get("login", ""),
            "private": bool(r.get("private")),
            "default_branch": r.get("default_branch") or "main",
            "size_kb": r.get("size") or 0,
            "updated_at": r.get("updated_at") or r.get("pushed_at"),
            "description": r.get("description") or "",
        }
        for r in repos
        if r.get("full_name")
    ]
