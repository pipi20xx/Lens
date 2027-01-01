"""
外观壁纸管理 API
- 壁纸代理（解决 WebGL CORS 限制）
- 壁纸配置读写（存入 config.json 的 wallpaper.devices.<device> 字段）
- 壁纸图片上传/读取/删除
- 壁纸管理（在线源 / 上传 / 历史，后台预取由 wallpaper_service 负责）
- 壁纸按访问设备区分：pc（电脑端）/ mobile（移动端），各自独立配置与历史图库
"""
import os
import uuid
import asyncio
import logging

from fastapi import APIRouter, UploadFile, File, HTTPException, Query, Request
from fastapi.responses import Response

from app.core.security import verify_request_token
from app.services import wallpaper_service as _wallpaper_service
from app.services.config_service import ConfigService
from app.services.wallpaper_service import (
    ALLOWED_EXTENSIONS,
    DEFAULT_WALLPAPER_CONFIG,
    DEVICE_ANY,
    DEVICE_LABELS,
    SUPPORTED_DEVICES,
    WALLPAPER_API_SOURCES,
    WALLPAPER_DIR,
    STREAM_CHUNK_SIZE,
    UnsafeWallpaperUrlError,
    WallpaperSourceError,
    detect_image_content_type,
    fetch_safe_public_image,
    find_latest_history_for_source,
    get_wallpaper_config,
    list_history,
    list_uploads,
    notify_wallpaper_config_changed,
    read_local_image,
    record_history,
    remove_library_entry,
    resolve_device,
    resolve_safe_wallpaper_path,
    resolve_wallpaper_target,
    save_wallpaper_config,
    validate_public_http_url,
)

logger = logging.getLogger(__name__)
router = APIRouter()


# ── 壁纸源列表 / 配置读写 ───────────────────────────────────

def _clear_profile_reference(field: str, filename: str) -> bool:
    """删除图库文件后，清理所有设备配置里对它的引用。"""
    cleared = False
    for device in SUPPORTED_DEVICES:
        cfg = get_wallpaper_config(device)
        if cfg.get(field) == filename:
            cfg[field] = ""
            save_wallpaper_config(device, cfg)
            cleared = True
    return cleared


@router.get("/wallpaper/sources")
async def get_wallpaper_sources(device: str = Query("", description="访问设备：pc / mobile，留空返回全部")):
    """获取可用的壁纸 API 源列表（按设备过滤：设备专属源 + 两端通用源）"""
    if device in SUPPORTED_DEVICES:
        sources = [
            source for source in WALLPAPER_API_SOURCES
            if source.get("device") in (device, DEVICE_ANY)
        ]
    else:
        sources = WALLPAPER_API_SOURCES
    return {"sources": sources}


@router.get("/wallpaper/config")
async def get_wallpaper_config_route(
    request: Request,
    device: str = Query("", description="访问设备：pc / mobile；留空时按 User-Agent 推断"),
):
    """获取某设备的壁纸配置（另一设备不受影响）"""
    target = resolve_device(device, request.headers.get("user-agent", ""))
    return get_wallpaper_config(target)


@router.put("/wallpaper/config")
async def update_wallpaper_config_route(
    request: Request,
    payload: dict,
    device: str = Query("", description="访问设备：pc / mobile；留空时按 User-Agent 推断"),
):
    """更新某设备的壁纸配置（只写该设备的档案）"""
    target = resolve_device(device, request.headers.get("user-agent", ""))
    current = get_wallpaper_config(target)
    for key in DEFAULT_WALLPAPER_CONFIG:
        if key in payload:
            current[key] = payload[key]
    # 兼容旧字段 cache_ttl → refresh_interval
    if "cache_ttl" in payload and "refresh_interval" not in payload:
        try:
            current["refresh_interval"] = int(payload["cache_ttl"])
        except (TypeError, ValueError):
            pass

    for field in ("upload_filename", "history_filename"):
        val = current.get(field)
        if val is not None and val != "":
            if not isinstance(val, str) or resolve_safe_wallpaper_path(val) is None:
                raise HTTPException(status_code=400, detail=f"无效的壁纸文件名: {field}")

    custom_url = current.get("custom_url")
    if custom_url is not None and str(custom_url).strip() != "":
        if not isinstance(custom_url, str):
            raise HTTPException(status_code=400, detail="无效的壁纸 URL")
        try:
            await asyncio.to_thread(validate_public_http_url, custom_url.strip())
        except UnsafeWallpaperUrlError as e:
            raise HTTPException(status_code=400, detail=str(e))
        current["custom_url"] = custom_url.strip()

    save_wallpaper_config(target, current)
    notify_wallpaper_config_changed(target)
    logger.info(f"壁纸配置已更新（{DEVICE_LABELS.get(target, target)}）: {current}")
    return {"success": True, "config": current}


# ── 壁纸上传 / 历史管理 ─────────────────────────────────────

@router.get("/wallpaper/uploads")
async def list_wallpaper_uploads():
    """列出手动上传的壁纸图片（两端共用图库）"""
    return await asyncio.to_thread(list_uploads)


@router.get("/wallpaper/history")
async def list_wallpaper_history(device: str = Query("", description="访问设备：pc / mobile，留空返回全部")):
    """列出自动收录的历史壁纸图片（按设备过滤，保留通用条目）"""
    wanted = device if device in SUPPORTED_DEVICES else None
    return await asyncio.to_thread(list_history, wanted)


@router.get("/wallpaper/uploads/{filename}")
async def get_wallpaper_upload(filename: str):
    """读取本地壁纸图片（上传/历史通用）"""
    if resolve_safe_wallpaper_path(filename) is None:
        raise HTTPException(status_code=400, detail="无效的图片文件名")
    result = await asyncio.to_thread(read_local_image, filename)
    if result is None:
        raise HTTPException(status_code=404, detail="图片不存在")
    content, ct = result
    return Response(
        content=content,
        media_type=ct,
        headers={
            "Cache-Control": "no-store",
            "Access-Control-Allow-Origin": "*",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/wallpaper/upload")
async def upload_wallpaper(file: UploadFile = File(...)):
    """上传壁纸图片（写入 data/wallpaper，索引由 library 回填为 upload）"""
    await asyncio.to_thread(lambda: os.makedirs(WALLPAPER_DIR, exist_ok=True))

    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"不支持的文件格式: {ext}")

    max_file_size = _wallpaper_service.MAX_FILE_SIZE
    chunks = []
    total_size = 0
    while True:
        chunk = await file.read(STREAM_CHUNK_SIZE)
        if not chunk:
            break
        total_size += len(chunk)
        if total_size > max_file_size:
            raise HTTPException(status_code=413, detail="文件大小超过 10MB 限制")
        chunks.append(chunk)
    content = b"".join(chunks)

    if detect_image_content_type(content) is None:
        raise HTTPException(status_code=400, detail="无效的图片文件内容")

    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(WALLPAPER_DIR, filename)

    def _write_file():
        with open(filepath, "wb") as f:
            f.write(content)
    await asyncio.to_thread(_write_file)

    logger.info(f"壁纸图片已上传: {filename}")
    return {"success": True, "filename": filename}


@router.delete("/wallpaper/uploads/{filename}")
async def delete_wallpaper_upload(filename: str):
    """删除已上传的壁纸图片"""
    filepath = resolve_safe_wallpaper_path(filename)
    if filepath is None:
        raise HTTPException(status_code=400, detail="无效的图片文件名")
    if not await asyncio.to_thread(os.path.isfile, filepath):
        raise HTTPException(status_code=404, detail="图片不存在")

    await asyncio.to_thread(remove_library_entry, filename, "upload")

    # 如果有设备正在使用这张图片，清除所有设备配置里的引用
    if _clear_profile_reference("upload_filename", filename):
        notify_wallpaper_config_changed()

    logger.info(f"壁纸图片已删除: {filename}")
    return {"success": True}


@router.delete("/wallpaper/history/{filename}")
async def delete_wallpaper_history(filename: str):
    """删除历史壁纸图片"""
    filepath = resolve_safe_wallpaper_path(filename)
    if filepath is None:
        raise HTTPException(status_code=400, detail="无效的图片文件名")
    if not await asyncio.to_thread(os.path.isfile, filepath):
        raise HTTPException(status_code=404, detail="图片不存在")

    await asyncio.to_thread(remove_library_entry, filename, "auto")

    if _clear_profile_reference("history_filename", filename):
        notify_wallpaper_config_changed()

    logger.info(f"历史壁纸已删除: {filename}")
    return {"success": True}


async def _require_api_auth_if_enabled(request: Request) -> None:
    """当系统开启 API 鉴权时，校验请求 Bearer Token。"""
    api_auth_enabled_val = await ConfigService.get("auth_enabled", True)
    api_auth_enabled = api_auth_enabled_val is True or str(api_auth_enabled_val).lower() == "true"
    if not api_auth_enabled:
        return
    auth_header = request.headers.get("Authorization")
    token = auth_header[7:].strip() if auth_header and auth_header.startswith("Bearer ") else None
    if not await verify_request_token(token):
        raise HTTPException(status_code=401, detail="API Authentication Required")


# ── 壁纸代理 ───────────────────────────────────────────────

@router.get("/wallpaper_proxy")
async def proxy_wallpaper(
    request: Request,
    url: str = Query("", description="要代理的壁纸 URL，为空时使用配置中的壁纸源"),
    refresh: bool = Query(False, description="强制刷新（跳过就绪缓存）"),
    device: str = Query("", description="访问设备：pc / mobile；留空时按 User-Agent 推断"),
):
    """
    代理壁纸图片。

    - 本地图（上传/历史）：直接读 data/wallpaper 返回。
    - 在线源：按访问设备取配置，优先返回后台预取好的最新就绪图（秒开），
      只有预取尚未完成或显式传 url 时才实时下载（超时 10s）。
    """
    explicit_url = url.strip()
    has_any_url_param = any(v.strip() for v in request.query_params.getlist("url"))
    if explicit_url or has_any_url_param or refresh:
        await _require_api_auth_if_enabled(request)

    device = resolve_device(device, request.headers.get("user-agent", ""))
    cfg = get_wallpaper_config(device)
    target_url = explicit_url if explicit_url else resolve_wallpaper_target(cfg, device)

    # 本地图模式
    if target_url.startswith("local:"):
        filename = target_url[6:]
        if resolve_safe_wallpaper_path(filename) is None:
            raise HTTPException(status_code=400, detail="无效的壁纸文件名")
        result = await asyncio.to_thread(read_local_image, filename)
        if result is None:
            raise HTTPException(status_code=404, detail="壁纸图片不存在")
        content, ct = result
        return Response(
            content=content,
            media_type=ct,
            headers={
                "Cache-Control": "no-store",
                "Access-Control-Allow-Origin": "*",
                "X-Content-Type-Options": "nosniff",
            },
        )

    if not target_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="无效的 URL")

    # 在线源：优先返回该设备后台预取好的就绪图
    if not explicit_url and not refresh:
        ready = await asyncio.to_thread(find_latest_history_for_source, cfg, device)
        if ready:
            result = await asyncio.to_thread(read_local_image, ready.get("filename"))
            if result is not None:
                content, ct = result
                return Response(
                    content=content,
                    media_type=ct,
                    headers={
                        "Cache-Control": "no-store",
                        "Access-Control-Allow-Origin": "*",
                        "X-Content-Type-Options": "nosniff",
                        "X-Wallpaper-Source": "prefetched",
                        "X-Wallpaper-Device": device,
                    },
                )

    # 回退：同步下载（刚启动、预取尚未完成，或显式指定 URL）
    try:
        content, content_type = await fetch_safe_public_image(target_url, timeout=10.0)
    except UnsafeWallpaperUrlError as e:
        logger.warning(f"[壁纸] 拦截不安全代理地址: {e}")
        raise HTTPException(status_code=400, detail="不允许访问该壁纸地址")
    except WallpaperSourceError as e:
        logger.warning(f"[壁纸] 代理下载失败：{e}")
        raise HTTPException(status_code=502, detail="壁纸代理请求失败")

    if not explicit_url:
        st = cfg.get("source_type", "api")
        # 本地图缺失时 resolve_wallpaper_target 已回落在在线源
        if st not in ("api", "url"):
            st = "api"
        source_id = cfg.get("api_source_id", "") if st == "api" else ""
        source_url = target_url if st == "url" else ""
        await asyncio.to_thread(
            record_history, content, st, source_id, source_url, content_type, device
        )
    return Response(
        content=content,
        media_type=content_type,
        headers={
            "Cache-Control": "no-store",
            "Access-Control-Allow-Origin": "*",
            "X-Content-Type-Options": "nosniff",
            "X-Wallpaper-Device": device,
        },
    )
