import warnings
# 提前抑制 cryptography 库关于 TripleDES 的弃用警告 (Paramiko 依赖引起)
try:
    from cryptography.utils import CryptographyDeprecationWarning
    warnings.filterwarnings("ignore", category=CryptographyDeprecationWarning)
except ImportError:
    pass

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from app.api import router as api_router
from app.api.system import CURRENT_VERSION
from app.utils.logger import logger, audit_log
from sqlalchemy import select
from app.db.session import engine, Base, get_db
from app.models import * 
from app.models.user import User
from app.utils.auth import get_password_hash
from app.utils.audit import add_audit_log, mask_sensitive_data
from app.services.config_service import ConfigService
import asyncio
import os
import time
import json

# 确保数据目录存在
from app.core.paths import ensure_runtime_dirs, NAV_ICONS_DIR, NAV_BACKGROUNDS_DIR
ensure_runtime_dirs()

app = FastAPI(
    title="Lens API",
    version=CURRENT_VERSION.lstrip('v'),
    docs_url=None,
    redoc_url=None,
)

# 全局兜底异常处理：未捕获异常统一返回 500 JSON 并记录完整堆栈
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error(f"💥 未处理异常 {request.method} {request.url.path}: {exc}", exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": str(exc)})

# 全局审计与性能监控中间件
@app.middleware("http")
async def audit_middleware(request: Request, call_next):
    start_time = time.time()
    path = request.url.path
    
    # --- 1. 核心安全拦截逻辑 ---
    # ASGI 的 @app.middleware("http") 仅处理 HTTP 请求，WebSocket 连接不经此中间件；
    # 绝不能按 Upgrade 请求头放行，否则任意 HTTP 接口可被伪造头绕过鉴权。
    from app.services.wallpaper_service import (
        MAX_FILE_SIZE as WALLPAPER_MAX_FILE_SIZE,
        is_public_wallpaper_request,
    )
    public_paths = ["/api/auth/login", "/api/playback-report/image-proxy", "/api/system/docs", "/api/system/openapi.json"]
    is_api = path.startswith("/api")
    # 使用精确匹配与只读校验，避免子路径、显式代理参数和危险 HTTP 方法绕过
    is_public = (
        path in public_paths
        or path == "/"
        or is_public_wallpaper_request(request.method, path, request.query_params)
        or path.startswith("/api/webhook/receive")
    )
    
    if is_api and not is_public:
        api_auth_enabled_val = await ConfigService.get("auth_enabled", True)
        api_auth_enabled = api_auth_enabled_val is True or str(api_auth_enabled_val).lower() == "true"

        if api_auth_enabled:
            from app.core.security import verify_request_token
            auth_header = request.headers.get("Authorization")
            token = auth_header.replace("Bearer ", "") if auth_header and auth_header.startswith("Bearer ") else None

            if not await verify_request_token(token):
                return JSONResponse(status_code=401, content={"detail": "API Authentication Required"})

    # --- 1.5 壁纸上传体大小前置拦截（在 FastAPI/Starlette multipart 落盘解析之前生效） ---
    class _UploadBodyTooLarge(Exception):
        pass

    upload_too_large = False
    if request.method == "POST" and path == "/api/appearance/wallpaper/upload":
        max_multipart_body = WALLPAPER_MAX_FILE_SIZE + 256 * 1024
        cl_header = request.headers.get("content-length")
        if cl_header is not None:
            try:
                if int(cl_header) > max_multipart_body:
                    return JSONResponse(status_code=413, content={"detail": "文件大小超过 10MB 限制"})
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "无效的 Content-Length 请求头"})

        orig_receive = request._receive
        received_bytes = 0

        async def _bounded_receive():
            nonlocal received_bytes, upload_too_large
            message = await orig_receive()
            if message.get("type") == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > max_multipart_body:
                    upload_too_large = True
                    raise _UploadBodyTooLarge()
            return message

        request._receive = _bounded_receive

    # --- 2. 审计与原始逻辑 ---
    # 排除审计路径和文件上传路径
    exclude_paths = [
        "/api/system/logs", 
        "/api/system/audit/logs",
        "/ws/",
        "/api/webhook/receive"
    ]
    
    is_api = request.url.path.startswith("/api")
    # 使用 startswith 判断前缀，避免精确匹配导致子路径无法排除
    is_excluded = any(request.url.path.startswith(p) for p in exclude_paths)
    is_upload = "multipart/form-data" in request.headers.get("content-type", "")

    # 捕获请求体 (仅针对非 GET 且非上传、非排除路径的请求)
    payload_str = None
    if request.method != "GET" and is_api and not is_excluded and not is_upload:
        try:
            body = await request.body()
            if body:
                try:
                    payload_str = body.decode("utf-8")
                    # 重新包装 request 以允许下游继续读取 body
                    async def receive():
                        return {"type": "http.request", "body": body}
                    request._receive = receive
                except UnicodeDecodeError:
                    payload_str = "[Binary Data]"
        except Exception:
            pass
    
    try:
        response = await call_next(request)
    except _UploadBodyTooLarge:
        return JSONResponse(status_code=413, content={"detail": "文件大小超过 10MB 限制"})
    if upload_too_large:
        return JSONResponse(status_code=413, content={"detail": "文件大小超过 10MB 限制"})
    process_time = (time.time() - start_time) * 1000

    should_audit = is_api and not is_excluded

    # 「启用审计日志」开关（audit_enabled）：关闭时跳过审计记录与性能审计输出
    if should_audit:
        audit_enabled_val = await ConfigService.get("audit_enabled", True)
        should_audit = audit_enabled_val is True or str(audit_enabled_val).lower() == "true"

    if should_audit:
        # 执行脱敏处理
        masked_payload = payload_str
        if payload_str:
            try:
                payload_json = json.loads(payload_str)
                masked_json = await mask_sensitive_data(payload_json)
                masked_payload = json.dumps(masked_json, ensure_ascii=False)
            except Exception:
                pass

        # 记录到 JSON 审计日志
        asyncio.create_task(add_audit_log(
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            client_ip=request.client.host if request.client else "unknown",
            process_time=process_time,
            query_params=str(request.query_params),
            payload=masked_payload
        ))
        
        # 记录到控制台性能审计
        audit_log(f"API {request.method} {request.url.path}", process_time, [
            f"Status: {response.status_code}",
            f"Client: {request.client.host if request.client else 'unknown'}"
        ])
        
    return response

@app.on_event("startup")
async def startup_event():
    # 自动创建数据库表并执行自愈修复
    from app.utils.db_repair import init_db_with_repair
    await init_db_with_repair(engine)
    
    # 启动备份任务调度器
    from app.services.backup_service import BackupService
    asyncio.create_task(BackupService.start_scheduler())
    # 对账上次未跑完的备份记录（服务重启后 running 记录标记为中断）
    asyncio.create_task(BackupService.reconcile_stale_running())
    
    # 启动会话清理任务调度器
    from app.services.session_cleanup_service import SessionCleanupService
    asyncio.create_task(SessionCleanupService.start_scheduler())

    # 启动到期提醒巡检调度器（每天扫描到期记录并推送通知）
    from app.services.expiry_reminder_service import ExpiryReminderService
    asyncio.create_task(ExpiryReminderService.start_scheduler())
    
    # 启动 Docker 自动更新调度器
    from app.services.docker_service import DockerService
    asyncio.create_task(DockerService.start_scheduler())
    
    # 启动 Telegram Bot 交互监听
    from app.services.telegram_bot_worker import TelegramBotWorker
    asyncio.create_task(TelegramBotWorker.start_all())
    
    # 初始化默认管理员
    from app.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User).where(User.username == "admin"))
        if not result.scalars().first():
            admin_user = User(
                username="admin",
                hashed_password=get_password_hash("admin123"),
                is_active=True
            )
            db.add(admin_user)
            await db.commit()
            logger.info("默认管理员账户已创建 (admin/admin123)")

    # 初始化系统默认配置 (优先从 config.json 加载)
    from app.core.config_manager import get_config
    current_json_config = get_config()
    
    # 初始化快捷命令
    from app.models.terminal import QuickCommand
    async with AsyncSessionLocal() as db:
        res = await db.execute(select(QuickCommand))
        if not res.scalars().first():
            default_cmds = [
                {"title": "系统信息", "sort_order": 1, "command": "uname -snrmo"},
                {"title": "磁盘空间", "sort_order": 2, "command": "df -h"},
                {"title": "内存占用", "sort_order": 3, "command": "free -m"},
                {"title": "系统负载", "sort_order": 4, "command": "top"},
                {"title": "端口占用", "sort_order": 5, "command": "lsof -i -P -n | grep LISTEN"},
                {"title": "Docker 正在运行", "sort_order": 6, "command": "docker ps"},
                {"title": "Docker 资源占用", "sort_order": 7, "command": "docker stats --no-stream"},
                {"title": "Docker 清理虚悬镜像", "sort_order": 8, "command": "docker image prune -f"},
                {"title": "网络 IP 地址", "sort_order": 9, "command": "hostname -I"},
                {"title": "修改 root 密码", "sort_order": 10, "command": "passwd root"},
                {"title": "查看 SSH 配置", "sort_order": 11, "command": "cat /etc/ssh/sshd_config"},
                {"title": "编辑 SSH 配置", "sort_order": 12, "command": "vi /etc/ssh/sshd_config"},
                {"title": "重启 SSH 服务", "sort_order": 13, "command": "systemctl restart sshd || systemctl restart ssh"}
            ]
            for dc in default_cmds:
                db.add(QuickCommand(**dc))
            await db.commit()
            logger.info(f"已初始化 {len(default_cmds)} 条默认快捷命令")

    default_configs = [
        {"key": "audit_enabled", "value": "true", "description": "是否开启全局 API 审计日志"},
        {"key": "api_token", "value": "", "description": "外部 API 调用 Token"},
        {"key": "session_never_expire", "value": "false", "description": "会话永不过期（开启后会话不会自动过期）"}
    ]
    for cfg in default_configs:
        # 强制同步核心配置项：如果 config.json 里有，以 config.json 为准覆盖数据库
        if cfg["key"] in current_json_config and current_json_config[cfg["key"]]:
            val = current_json_config[cfg["key"]]
            await ConfigService.set(cfg["key"], val, cfg["description"])
        else:
            # 否则仅在数据库缺失时初始化
            current_val = await ConfigService.get(cfg["key"])
            if current_val is None:
                await ConfigService.set(cfg["key"], cfg["value"], cfg["description"])

    # 同步性能审计输出开关（⏱️ [性能审计]，跟随「启用审计日志」）
    from app.utils.logger import set_perf_audit_enabled
    audit_val = await ConfigService.get("audit_enabled", True)
    set_perf_audit_enabled(audit_val is True or str(audit_val).lower() == "true")

    # 壁纸后台预取：电脑端 / 移动端各自按 refresh_interval 定时换图（避免打开页面实时下载卡顿）
    try:
        from app.services.wallpaper_service import wallpaper_prefetch_loop
        asyncio.create_task(wallpaper_prefetch_loop())
    except Exception as e:
        logger.warning(f"壁纸后台预取启动失败: {e}")

    # 强制禁用 SSH 主机密钥检查


@app.on_event("shutdown")
async def shutdown_event():
    logger.info("正在关闭服务...")
    # 优雅关闭 Telegram 交互监听（取消轮询任务并释放连接）
    try:
        from app.services.telegram_bot_worker import TelegramBotWorker
        await TelegramBotWorker.stop_all()
    except Exception as e:
        logger.warning(f"[系统] TG Bot 关闭异常: {e}")
    logger.info("[系统] 服务已安全关闭。")

# WebSocket 实时日志
@app.websocket("/ws/system/logs")
async def websocket_endpoint(websocket: WebSocket, token: str = Query(...)):
    from app.core.security import verify_request_token

    if not await verify_request_token(token):
        await websocket.close(code=1008, reason="Unauthorized")
        return
    
    await websocket.accept()
    
    # 获取最近的历史日志并回填
    from app.utils.logger import get_last_n_logs, log_broadcaster
    history = get_last_n_logs(200) # 增加回填行数到 200
    for line in history:
        try:
            await websocket.send_text(line)
        except Exception:
            return

    queue = log_broadcaster.subscribe()
    try:
        while True:
            # 获取队列中的新日志
            msg = await queue.get()
            try:
                await websocket.send_text(msg)
            except Exception:
                # 如果发送失败（连接已关），直接退出
                break
    except WebSocketDisconnect:
        pass
    finally:
        log_broadcaster.unsubscribe(queue)

from starlette.types import Scope

# ── 静态文件伺服 ────────────────────────────────────────────
# 入口 HTML / Service Worker 一律禁缓存：只要入口是旧的，页面引用的 chunk
# 哈希就对应上一次构建的文件名，新构建里根本不存在。
_NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


class NoCacheStaticFiles(StaticFiles):
    """对入口文件和 PWA 相关文件禁用浏览器缓存，避免更新后不生效。"""

    async def __call__(self, scope: Scope, receive, send):
        # 跳过非 HTTP 请求 (如 WebSocket)，避免 AssertionError
        if scope.get("type") != "http":
            return
        await super().__call__(scope, receive, send)

    async def get_response(self, path: str, scope: Scope):
        response = await super().get_response(path, scope)
        request_path = scope.get("path", "")
        content_type = response.headers.get("content-type", "")
        if (
            path in ("", "/", "index.html")
            or request_path in ("/", "/index.html", "/sw.js")
            or request_path.startswith("/workbox-")
            # html=True 时 StaticFiles 自己也会对目录/入口返回 index.html，
            # 同样必须禁缓存，否则浏览器可能把旧入口 HTML 缓存下来
            or content_type.startswith("text/html")
        ):
            for key, value in _NO_STORE_HEADERS.items():
                response.headers[key] = value
        return response

# 挂载图标目录（必须在 "/" 挂载之前注册）
app.mount("/nav_icons", StaticFiles(directory=NAV_ICONS_DIR), name="nav_icons")
app.mount("/nav_backgrounds", StaticFiles(directory=NAV_BACKGROUNDS_DIR), name="nav_backgrounds")

# 包含 API 路由（必须在 "/" 挂载之前注册）
app.include_router(api_router, prefix="/api")

# 前端静态文件：单一 StaticFiles 挂载（对齐 Anime-Manager，无自定义图标/assets 路由），
# favicon.ico / pwa 图标 / manifest 全部由 StaticFiles 直接伺服，
# content-type、ETag、304、HEAD 均为原生正确行为。
DIST_DIR = "./static"

# SPA 兜底：只有「浏览器导航」才回退到 index.html。
# 资源类请求（/assets/*.js、/assets/*.css、/nav_icons/*、/api/*…）缺失时必须返回 404，
# 否则旧页面请求「上一次构建已删除的 chunk」会拿到 200 + text/html，
# 浏览器报 “Expected a JavaScript-or-Wasm module script ... MIME type text/html”，
# 页面从此卡住，只能强制刷新恢复（该 HTML 还可能被缓存，普通刷新都不一定好）。
_NON_NAVIGATION_PREFIXES = (
    "/api",
    "/ws",
    "/assets",
    "/nav_icons",
    "/nav_backgrounds",
)
_NAVIGATION_ACCEPT_TOKENS = ("text/html", "application/xhtml+xml")


def _is_spa_navigation(request: Request) -> bool:
    """判断该 404 是否应该用 index.html 兜底（仅真实页面导航）。"""
    if request.method not in ("GET", "HEAD"):
        return False

    path = request.url.path
    for prefix in _NON_NAVIGATION_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return False

    accept = request.headers.get("accept", "").lower()
    if not any(token in accept for token in _NAVIGATION_ACCEPT_TOKENS):
        return False

    # 带扩展名的路径一律视为静态资源（.js/.css/.map/.png/.ico…）
    last_segment = path.rsplit("/", 1)[-1]
    if "." in last_segment:
        return False

    return True


if os.path.exists(DIST_DIR):
    app.mount("/", NoCacheStaticFiles(directory=DIST_DIR, html=True), name="static")

    @app.exception_handler(404)
    async def spa_fallback(request: Request, exc):
        if _is_spa_navigation(request):
            response = FileResponse(os.path.join(DIST_DIR, "index.html"))
            for key, value in _NO_STORE_HEADERS.items():
                response.headers[key] = value
            return response
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=6565, reload=True)
