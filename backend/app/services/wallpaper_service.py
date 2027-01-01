"""
壁纸服务：按访问设备（电脑端 / 移动端）后台自动预取 + 历史图库索引 + 就绪图查找。

设计目标（解决「打开页面实时下载导致卡住」的问题）：
- 壁纸配置按访问设备拆成 pc / mobile 两份，互不影响：
  手机打开页面用竖屏源 + 移动端历史图，电脑打开页面用横屏源 + 电脑端历史图。
- 在线壁纸（API 随机 / 自定义 URL）由后台循环按各自的 refresh_interval 预取，
  下载成功后写入本地图库 data/wallpaper/（origin=auto），并登记到 library.json；
  历史条目带 device 标记，前端按设备过滤展示。
- /wallpaper_proxy 优先返回「当前设备 + 当前源最近一次预取好的图」，前端秒开，不再等网络。
- 手动上传的图（origin=upload）与自动收录的历史图（origin=auto）统一存放于
  data/wallpaper/，用 library.json 区分，前端分两个 TAB 展示。
- 兼容旧版本：旧配置只有一份扁平设置、旧历史图没有 device 字段。
  读取时按「已有设备档案 → 旧扁平配置」的顺序继承，并把旧历史图按来源源推断设备
  （loliapi_acg_pc → 电脑端，loliapi_acg_pe → 移动端，其余标记为通用）。

无状态、无循环依赖：本模块只依赖 app.core.config_manager / app.core.paths / httpx。
"""
import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import socket
import stat
import time
import uuid
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

try:
    from PIL import Image, ImageFile
except ImportError:
    Image = None
    ImageFile = None

from app.core.config_manager import get_config, save_config
from app.core.paths import WALLPAPER_DIR

logger = logging.getLogger(__name__)

# 统一本地图库目录：手动上传 + 自动收录历史图
LIBRARY_INDEX_PATH = os.path.join(WALLPAPER_DIR, "library.json")

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_FRAMES = 60
MAX_WALLPAPER_REDIRECTS = 5
MAX_WALLPAPER_URL_LENGTH = 2048
STREAM_CHUNK_SIZE = 65536

_EXTRA_BLOCKED_IPV4_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),   # CGNAT (RFC 6598)
    ipaddress.ip_network("192.0.0.0/24"),    # IETF Protocol Assignments
    ipaddress.ip_network("198.18.0.0/15"),   # Benchmarking
    ipaddress.ip_network("240.0.0.0/4"),     # Reserved
)
_NAT64_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)

# 历史图按设备分别计数，每个设备最多保留 HISTORY_LIMIT 张
# （清理最旧的条目，但不会清理当前配置引用与当前就绪图）
HISTORY_LIMIT = 50

# ── 设备维度 ──────────────────────────────────────────────
DEVICE_PC = "pc"
DEVICE_MOBILE = "mobile"
DEVICE_ANY = "any"  # 通用：旧版本迁移条目 / 跨设备共用
SUPPORTED_DEVICES = (DEVICE_PC, DEVICE_MOBILE)
DEVICE_LABELS = {DEVICE_PC: "电脑端", DEVICE_MOBILE: "移动端", DEVICE_ANY: "通用"}

# 预设壁纸 API 源列表 —— 前端按访问设备过滤展示
# device: pc 仅电脑端 / mobile 仅移动端 / any 两端通用（横屏竖屏均可）
WALLPAPER_API_SOURCES = [
    {
        "id": "loliapi_acg_pc",
        "name": "LoliAPI ACG (横屏)",
        "url": "https://www.loliapi.com/acg/pc/",
        "category": "acg",
        "orientation": "landscape",
        "device": DEVICE_PC,
        "is_random": True,
    },
    {
        "id": "loliapi_acg_pe",
        "name": "LoliAPI ACG (竖屏)",
        "url": "https://www.loliapi.com/acg/pe/",
        "category": "acg",
        "orientation": "portrait",
        "device": DEVICE_MOBILE,
        "is_random": True,
    },
    {
        "id": "loliapi_acg_auto",
        "name": "LoliAPI ACG (双端自适应)",
        "url": "https://www.loliapi.com/acg/",
        "category": "acg",
        "orientation": "any",
        "device": DEVICE_ANY,
        "is_random": True,
    },
    {
        "id": "loliapi_bg",
        "name": "LoliAPI 随机二次元",
        "url": "https://www.loliapi.com/bg/",
        "category": "acg",
        "orientation": "any",
        "device": DEVICE_ANY,
        "is_random": True,
    },
]

DEFAULT_WALLPAPER_CONFIG = {
    "source_type": "api",              # "api" | "url" | "upload" | "history"
    "api_source_id": "loliapi_acg_pc",
    "custom_url": "",
    "upload_filename": "",
    "history_filename": "",
    "refresh_interval": 60,            # 后台自动下载新图的间隔（秒），0 = 停止下载
    "display_mode": "latest",          # 显示方式："latest" 跟随最新 | "rotation" 图库轮播
    "rotation_interval": 60,           # 图库轮播间隔（秒），仅在 display_mode=rotation 时使用
    "rotation_include_history": True,  # 轮播范围：包含历史图库
    "rotation_include_uploads": False, # 轮播范围：包含上传壁纸
}

# 每个设备在没有任何历史配置时的默认源
DEFAULT_DEVICE_SOURCE = {
    DEVICE_PC: "loliapi_acg_pc",
    DEVICE_MOBILE: "loliapi_acg_pe",
}

_SOURCE_BY_ID = {source["id"]: source for source in WALLPAPER_API_SOURCES}

# 旧配置迁移：设备专属源在另一端没有现成映射时，换成本设备默认源
_SOURCE_COUNTERPART = {
    "loliapi_acg_pc": "loliapi_acg_pe",
    "loliapi_acg_pe": "loliapi_acg_pc",
}

# User-Agent 兜底推断（前端一般会显式传 device）
_MOBILE_UA_HINTS = ("android", "iphone", "ipad", "ipod", "mobile", "harmonyos", "windows phone")

# 预取触发事件：配置变更时 set，让循环立刻按新配置预取
_prefetch_wake = asyncio.Event()

# 各设备最近一次预取时间（monotonic 秒）；0 表示尽快预取
_last_prefetch_at: Dict[str, float] = {device: 0.0 for device in SUPPORTED_DEVICES}


# ── 设备解析 ──────────────────────────────────────────────

def normalize_device(device: Optional[str]) -> str:
    """把任意输入归一为受支持的设备标识，未知值按电脑端处理。"""
    return device if device in SUPPORTED_DEVICES else DEVICE_PC


def resolve_device(device: Optional[str], user_agent: str = "") -> str:
    """优先使用显式 device；缺失时按 User-Agent 推断，最后回落电脑端。"""
    if device in SUPPORTED_DEVICES:
        return device
    ua = (user_agent or "").lower()
    if any(hint in ua for hint in _MOBILE_UA_HINTS):
        return DEVICE_MOBILE
    return DEVICE_PC


def _ensure_wallpaper_dir():
    os.makedirs(WALLPAPER_DIR, exist_ok=True)


# ── 按设备读取/保存配置 ────────────────────────────────────

def _source_for_device(source_id: str, device: str) -> str:
    """把来源换成目标设备可用的源：通用源保持原样，设备专属源做对端映射。"""
    source = _SOURCE_BY_ID.get(source_id)
    fallback = DEFAULT_DEVICE_SOURCE.get(device, DEFAULT_WALLPAPER_CONFIG["api_source_id"])
    if source is None:
        return fallback
    if source.get("device") in (DEVICE_ANY, device):
        return source_id
    return _SOURCE_COUNTERPART.get(source_id, fallback)


def _profile_from_base(base: Dict, device: str) -> Dict:
    """从已有档案（或旧版扁平配置）推导某设备的完整壁纸配置。"""
    profile = {k: base[k] for k in DEFAULT_WALLPAPER_CONFIG if k in base}
    # 兼容旧版本：cache_ttl 迁移为 refresh_interval
    if "refresh_interval" not in profile and "cache_ttl" in base:
        try:
            profile["refresh_interval"] = int(base["cache_ttl"])
        except (TypeError, ValueError):
            pass
    merged = {**DEFAULT_WALLPAPER_CONFIG, **profile}
    merged["api_source_id"] = _source_for_device(merged.get("api_source_id", ""), device)
    return merged


def get_wallpaper_config(device: str = DEVICE_PC) -> Dict:
    """读取某设备的壁纸配置。

    优先取 wallpaper.devices[device]；缺失时从另一设备档案继承（源自动换端），
    再回落到旧版本扁平字段，保证升级后无需手动重配。
    """
    device = normalize_device(device)
    wallpaper = get_config().get("wallpaper", {}) or {}
    stored = wallpaper.get("devices")
    devices = stored if isinstance(stored, dict) else {}

    if isinstance(devices.get(device), dict):
        return _profile_from_base(devices[device], device)

    base: Optional[Dict] = None
    for candidate in SUPPORTED_DEVICES:
        if isinstance(devices.get(candidate), dict):
            base = devices[candidate]
            break
    return _profile_from_base(base or wallpaper, device)


def get_all_wallpaper_configs() -> Dict[str, Dict]:
    """一次读出所有设备的壁纸配置。"""
    return {device: get_wallpaper_config(device) for device in SUPPORTED_DEVICES}


def save_wallpaper_config(device: str, wallpaper: Dict):
    """只保存某设备的壁纸配置，另一设备保持不变。

    旧版本的扁平字段保留在配置里但不参与读取，避免深合并时删键带来的兼容问题。
    """
    device = normalize_device(device)
    profile = {k: wallpaper[k] for k in DEFAULT_WALLPAPER_CONFIG if k in wallpaper}
    profile.pop("cache_ttl", None)

    config = get_config()
    current = config.get("wallpaper", {}) or {}
    stored = current.get("devices")
    devices = {
        key: dict(value)
        for key, value in stored.items()
        if isinstance(value, dict)
    } if isinstance(stored, dict) else {}
    devices[device] = profile
    config["wallpaper"] = {**current, "devices": devices}
    save_config(config)


def resolve_wallpaper_target(cfg: Optional[Dict] = None, device: str = DEVICE_PC) -> str:
    """根据壁纸配置解析出最终要请求的目标 URL / 本地引用。"""
    wp = cfg or get_wallpaper_config(device)
    source_type = wp.get("source_type", "api")

    if source_type == "upload":
        filename = wp.get("upload_filename", "")
        if filename:
            return f"local:{filename}"
        source_type = "api"

    if source_type == "history":
        filename = wp.get("history_filename", "")
        if filename:
            return f"local:{filename}"
        source_type = "api"

    if source_type == "url":
        custom_url = (wp.get("custom_url", "") or "").strip()
        if custom_url:
            return custom_url
        source_type = "api"

    if source_type == "api":
        api_id = wp.get("api_source_id", DEFAULT_WALLPAPER_CONFIG["api_source_id"])
        for source in WALLPAPER_API_SOURCES:
            if source["id"] == api_id:
                return source["url"]
        fallback_id = DEFAULT_DEVICE_SOURCE.get(
            normalize_device(device), DEFAULT_WALLPAPER_CONFIG["api_source_id"]
        )
        return _SOURCE_BY_ID[fallback_id]["url"]

    return _SOURCE_BY_ID[DEFAULT_WALLPAPER_CONFIG["api_source_id"]]["url"]


_PIL_FORMAT_TO_MIME = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
    "GIF": "image/gif",
    "BMP": "image/bmp",
}


def detect_image_content_type(data: bytes) -> Optional[str]:
    """根据文件头魔数与受限完整图像解码校验有效图片，返回安全的图片 MIME 类型。"""
    if not data or len(data) < 16 or len(data) > MAX_FILE_SIZE:
        return None

    magic_mime: Optional[str] = None
    if data[:3] == b'\xff\xd8\xff':  # JPEG
        magic_mime = "image/jpeg"
    elif data[:8] == b'\x89PNG\r\n\x1a\n':  # PNG
        magic_mime = "image/png"
    elif data[:4] == b'RIFF' and data[8:12] == b'WEBP':  # WebP
        magic_mime = "image/webp"
    elif data[:6] in (b'GIF87a', b'GIF89a'):  # GIF
        magic_mime = "image/gif"
    elif data[:2] == b'BM' and len(data) >= 26:  # BMP
        magic_mime = "image/bmp"

    if magic_mime is None:
        return None

    # 无 Pillow 时拒绝放行，避免仅凭魔数误判畸形或截断文件
    if Image is None:
        return None

    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            decoded_mime = _PIL_FORMAT_TO_MIME.get(fmt)
            if decoded_mime != magic_mime:
                return None
            width, height = img.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                return None
            img.verify()

        # verify() 不解码像素数据；重新打开并按序逐帧解码（不触发 n_frames 全量扫描），严格限制帧数与累计像素
        with Image.open(io.BytesIO(data)) as img_decode:
            total_pixels = 0
            frame_idx = 0
            while True:
                if frame_idx >= MAX_IMAGE_FRAMES:
                    return None
                width, height = img_decode.size
                if width <= 0 or height <= 0:
                    return None
                total_pixels += width * height
                if total_pixels > MAX_IMAGE_PIXELS:
                    return None
                img_decode.load()
                frame_idx += 1
                try:
                    img_decode.seek(frame_idx)
                except EOFError:
                    break
    except Exception:
        return None

    return magic_mime


def is_valid_image(data: bytes) -> bool:
    """校验数据是否为有效图片。"""
    return detect_image_content_type(data) is not None


def _compute_source_key(source_type: str, source_id: str, source_url: str) -> Optional[str]:
    """给在线源算一个稳定的 key，用于匹配「当前源最近一次预取的图」。"""
    if source_type == "api":
        return f"api:{source_id or ''}"
    if source_type == "url":
        url = (source_url or "").strip()
        return f"url:{hashlib.md5(url.encode()).hexdigest()}" if url else None
    return None


def _source_key_for_config(cfg: Dict) -> Optional[str]:
    st = cfg.get("source_type")
    if st == "api":
        return _compute_source_key("api", cfg.get("api_source_id", ""), "")
    if st == "url":
        return _compute_source_key("url", "", (cfg.get("custom_url", "") or "").strip())
    return None


def _ext_from_content_type(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    if "bmp" in ct:
        return ".bmp"
    return ".jpg"


def content_type_for_filename(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    return {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".png": "image/png", ".webp": "image/webp",
        ".gif": "image/gif", ".bmp": "image/bmp",
    }.get(ext, "image/jpeg")


# ── 图库索引 ──────────────────────────────────────────────

def _infer_device_from_source(source_id: str) -> str:
    """旧历史图没有 device 字段时，按来源 id 推断设备。"""
    sid = (source_id or "").lower()
    if sid.endswith("_pe") or "mobile" in sid or "portrait" in sid:
        return DEVICE_MOBILE
    if sid.endswith("_pc") or "desktop" in sid or "landscape" in sid:
        return DEVICE_PC
    return DEVICE_ANY


def _entry_device(entry: Dict) -> str:
    """读取条目设备；缺失或非法时按来源推断。"""
    device = entry.get("device")
    if device in (DEVICE_PC, DEVICE_MOBILE, DEVICE_ANY):
        return device
    return _infer_device_from_source(entry.get("source_id", ""))


def _load_library() -> List[Dict]:
    """读取 library.json，并为遗留条目回填 origin / device。"""
    _ensure_wallpaper_dir()
    entries: List[Dict] = []
    if os.path.exists(LIBRARY_INDEX_PATH):
        try:
            with open(LIBRARY_INDEX_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                entries = [e for e in data if isinstance(e, dict)]
        except Exception:
            logger.warning("[壁纸] 图库索引读取失败，将重建")
            entries = []

    changed = False
    # 旧版本历史图没有 device：按来源推断（通用源标记为 any，两端都可见）
    for entry in entries:
        if entry.get("device") not in (DEVICE_PC, DEVICE_MOBILE, DEVICE_ANY):
            entry["device"] = _infer_device_from_source(entry.get("source_id", ""))
            changed = True

    indexed = {e.get("filename") for e in entries}
    try:
        files = os.listdir(WALLPAPER_DIR)
    except FileNotFoundError:
        files = []
    for fname in files:
        ext = os.path.splitext(fname)[1].lower()
        if ext not in ALLOWED_EXTENSIONS or fname in indexed:
            continue
        filepath = os.path.join(WALLPAPER_DIR, fname)
        try:
            size = os.path.getsize(filepath)
            mtime = os.path.getmtime(filepath)
        except OSError:
            continue
        entries.append({
            "filename": fname,
            "size": size,
            "origin": "upload",
            "device": DEVICE_ANY,
            "source_type": "upload",
            "source_id": "",
            "source_url": "",
            "source_key": None,
            "created_at": mtime,
        })
        changed = True

    if changed:
        _save_library(entries)
    return entries


def _save_library(entries: List[Dict]):
    _ensure_wallpaper_dir()
    try:
        tmp = LIBRARY_INDEX_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        os.replace(tmp, LIBRARY_INDEX_PATH)
    except Exception as e:
        logger.warning(f"[壁纸] 图库索引写入失败: {e}")


def list_uploads() -> List[Dict]:
    """手动上传的壁纸列表（新→旧）。上传图库两端共用，选择哪张按设备分别保存。"""
    items = [
        {
            "filename": e.get("filename"),
            "size": e.get("size", 0),
            "created_at": e.get("created_at", 0),
        }
        for e in _load_library()
        if e.get("origin") == "upload"
    ]
    items.sort(key=lambda e: e.get("created_at", 0), reverse=True)
    return items


def list_history(device: Optional[str] = None) -> List[Dict]:
    """自动收录的历史壁纸列表（新→旧）。

    传入 device 时只返回该设备条目和「通用」条目；不传则返回全部。
    """
    wanted = device if device in SUPPORTED_DEVICES else None
    items = []
    for entry in _load_library():
        if entry.get("origin") != "auto":
            continue
        entry_device = _entry_device(entry)
        if wanted and entry_device not in (wanted, DEVICE_ANY):
            continue
        items.append({
            "filename": entry.get("filename"),
            "size": entry.get("size", 0),
            "created_at": entry.get("created_at", 0),
            "device": entry_device,
            "source_type": entry.get("source_type", ""),
            "source_id": entry.get("source_id", ""),
            "source_url": entry.get("source_url", ""),
        })
    items.sort(key=lambda e: e.get("created_at", 0), reverse=True)
    return items


def find_latest_history_for_source(
    cfg: Optional[Dict] = None,
    device: str = DEVICE_PC,
    library: Optional[List[Dict]] = None,
) -> Optional[Dict]:
    """查找某设备当前在线源最近一次预取好的图（即「就绪图」）。

    通用（any）条目也会参与匹配，保证升级前已缓存的图仍可秒开。
    """
    device = normalize_device(device)
    wp = cfg or get_wallpaper_config(device)
    key = _source_key_for_config(wp)
    if key is None:
        return None
    entries = library if library is not None else _load_library()
    matches = [
        e for e in entries
        if e.get("origin") == "auto"
        and e.get("source_key") == key
        and _entry_device(e) in (device, DEVICE_ANY)
    ]
    if not matches:
        return None
    matches.sort(key=lambda e: e.get("created_at", 0), reverse=True)
    return matches[0]


def _prune_library(library: List[Dict]) -> List[Dict]:
    """按设备限制历史图数量，超出 HISTORY_LIMIT 时清理最旧的。

    保护范围：所有设备配置里引用的上传图 / 历史图，以及每个设备的当前就绪图。
    """
    auto = [e for e in library if e.get("origin") == "auto"]
    if len(auto) <= HISTORY_LIMIT:
        return library

    configs = get_all_wallpaper_configs()
    protected = set()
    for cfg in configs.values():
        for field in ("upload_filename", "history_filename"):
            value = cfg.get(field)
            if value:
                protected.add(value)
    for device, cfg in configs.items():
        ready = find_latest_history_for_source(cfg, device, library=library)
        if ready:
            protected.add(ready.get("filename"))

    remove_names = set()
    for device in (*SUPPORTED_DEVICES, DEVICE_ANY):
        bucket = [e for e in auto if _entry_device(e) == device]
        excess = len(bucket) - HISTORY_LIMIT
        if excess <= 0:
            continue
        removable = sorted(
            (e for e in bucket if e.get("filename") not in protected),
            key=lambda e: e.get("created_at", 0),
        )
        for entry in removable[:excess]:
            name = entry.get("filename")
            if name:
                remove_names.add(name)

    for name in remove_names:
        filepath = resolve_safe_wallpaper_path(name)
        if not filepath:
            continue
        try:
            if not os.path.islink(filepath) and os.path.isfile(filepath):
                os.remove(filepath)
        except OSError:
            pass
    return [e for e in library if e.get("filename") not in remove_names]


def record_history(
    content: bytes,
    source_type: str,
    source_id: str,
    source_url: str,
    content_type: str,
    device: str = DEVICE_PC,
) -> Optional[str]:
    """把一张在线壁纸收录进历史图库（同设备内按内容 md5 去重），返回文件名。"""
    if not content or not is_valid_image(content):
        return None
    device = normalize_device(device)
    _ensure_wallpaper_dir()

    md5 = hashlib.md5(content).hexdigest()
    library = _load_library()
    for e in library:
        if e.get("origin") != "auto" or e.get("content_md5") != md5:
            continue
        # 只复用同一设备（或通用）的条目；另一设备的同图会单独收录，避免历史串端
        if _entry_device(e) not in (device, DEVICE_ANY):
            continue
        # 内容去重：刷新来源信息与时间，保证「最近使用」排序与当前源就绪图正确
        e["source_type"] = source_type
        e["source_id"] = source_id
        e["source_url"] = source_url
        e["source_key"] = _compute_source_key(source_type, source_id, source_url)
        e["created_at"] = time.time()
        _save_library(library)
        return e.get("filename")

    ext = _ext_from_content_type(content_type)
    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(WALLPAPER_DIR, filename)
    try:
        with open(filepath, "wb") as f:
            f.write(content)
    except OSError as e:
        logger.warning(f"[壁纸] 历史图写入失败: {e}")
        return None

    library.append({
        "filename": filename,
        "size": len(content),
        "origin": "auto",
        "device": device,
        "source_type": source_type,
        "source_id": source_id,
        "source_url": source_url,
        "source_key": _compute_source_key(source_type, source_id, source_url),
        "content_md5": md5,
        "created_at": time.time(),
    })
    library = _prune_library(library)
    _save_library(library)
    return filename


def is_public_wallpaper_request(method: str, path: str, query_params) -> bool:
    """判断壁纸相关请求是否允许免鉴权访问（供 HTTP 中间件与测试共用）。

    - 仅允许 GET/HEAD 访问不带 url/refresh 参数的 /api/appearance/wallpaper_proxy（登录页展示配置壁纸）；
    - 仅允许 GET/HEAD 访问单段安全文件名的 /api/appearance/wallpaper/uploads/{filename}；
    - 任何 DELETE、显式 url=、refresh=true 或路径穿越均必须走鉴权。
    """
    if method not in ("GET", "HEAD"):
        return False

    if path == "/api/appearance/wallpaper_proxy":
        url_values = query_params.getlist("url") if hasattr(query_params, "getlist") else []
        refresh_values = query_params.getlist("refresh") if hasattr(query_params, "getlist") else []
        if any((v or "").strip() for v in url_values):
            return False
        if any((v or "").strip().lower() not in ("", "0", "false", "no", "off", "f", "n") for v in refresh_values):
            return False
        return True

    prefix = "/api/appearance/wallpaper/uploads/"
    if path.startswith(prefix):
        rel = path[len(prefix):]
        return bool(rel) and "/" not in rel and "\\" not in rel and ".." not in rel

    return False


def resolve_safe_wallpaper_path(filename: str) -> Optional[str]:
    """校验壁纸文件名并将其严格限制在 WALLPAPER_DIR 内的常规图片文件。"""
    if not isinstance(filename, str) or not filename:
        return None
    if any(ord(ch) < 32 for ch in filename):
        return None
    if filename in (".", "..") or "/" in filename or "\\" in filename:
        return None
    if os.path.basename(filename) != filename:
        return None
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None

    real_root = os.path.realpath(WALLPAPER_DIR)
    candidate = os.path.join(WALLPAPER_DIR, filename)
    if os.path.islink(candidate):
        return None
    real_path = os.path.realpath(candidate)
    try:
        if os.path.commonpath([real_root, real_path]) != real_root or real_path == real_root:
            return None
    except ValueError:
        return None
    return real_path


def remove_library_entry(filename: str, origin: str) -> bool:
    """删除图库中某个文件（文件 + 索引）。"""
    _ensure_wallpaper_dir()
    filepath = resolve_safe_wallpaper_path(filename)
    if not filepath:
        return False
    try:
        if os.path.islink(filepath):
            return False
        if os.path.isfile(filepath):
            os.remove(filepath)
    except OSError:
        return False

    library = _load_library()
    library = [e for e in library if not (e.get("filename") == filename and e.get("origin") == origin)]
    _save_library(library)
    return True


def read_local_image(filename: str) -> Optional[Tuple[bytes, str]]:
    """读取本地图库图片，返回 (内容, content_type)。"""
    filepath = resolve_safe_wallpaper_path(filename)
    if not filepath:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(filepath, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_FILE_SIZE:
            return None
        with os.fdopen(fd, "rb") as f:
            fd = -1
            content = f.read(MAX_FILE_SIZE + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if not content or len(content) > MAX_FILE_SIZE:
        return None
    detected_ct = detect_image_content_type(content)
    if detected_ct is None:
        return None
    return content, detected_ct


# ── 后台预取 ──────────────────────────────────────────────

# 随机图源（loliapi 之类）一般是「302 跳到一个随机 CDN 上的随机图」：
# 单次抽签可能正好 404、或撞上 CDN 的反爬/人机校验页，所以失败再抽一次。
FETCH_ATTEMPTS = 2

# 各设备连续预取失败次数（只影响日志频率，不影响行为）
_fail_streak: Dict[str, int] = {device: 0 for device in SUPPORTED_DEVICES}


class WallpaperSourceError(Exception):
    """壁纸源没能给出可用图片。消息本身就是给日志 / 接口看的人话原因。"""


class UnsafeWallpaperUrlError(WallpaperSourceError):
    """壁纸 URL 不合法或指向非公网/受限地址（SSRF 防护拦截）。"""


def _is_public_ip(ip_obj: ipaddress._BaseAddress) -> bool:
    """判断单个 IP 是否严格为可路由公网单播地址（拦截回环/私网/链路本地/CGNAT/映射地址）。"""
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return _is_public_ip(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            return _is_public_ip(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            server_ip, client_ip = ip_obj.teredo
            return _is_public_ip(server_ip) and _is_public_ip(client_ip)
        for nat64_net in _NAT64_NETS:
            if ip_obj in nat64_net:
                return False
        if (
            not ip_obj.is_global
            or ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
            or ip_obj.is_site_local
        ):
            return False
        return True

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if (
            not ip_obj.is_global
            or ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return False
        for blocked_net in _EXTRA_BLOCKED_IPV4_NETS:
            if ip_obj in blocked_net:
                return False
        return True

    return False


def validate_public_http_url(url: str) -> Tuple[str, str, int, List[str]]:
    """校验外部壁纸 URL 并解析出全部公网 IP。

    返回 (scheme, ascii_hostname, port, pinned_public_ips)。
    不合法、解析失败或任一解析结果落入非公网网段均抛出 UnsafeWallpaperUrlError。
    """
    if not isinstance(url, str):
        raise UnsafeWallpaperUrlError("无效的壁纸 URL")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_WALLPAPER_URL_LENGTH:
        raise UnsafeWallpaperUrlError("壁纸 URL 长度无效")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise UnsafeWallpaperUrlError("壁纸 URL 包含非法字符")

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise UnsafeWallpaperUrlError("壁纸 URL 格式无效")
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeWallpaperUrlError("只允许 http/https 壁纸地址")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeWallpaperUrlError("壁纸地址不允许携带认证信息")

    raw_host = parsed.hostname
    if not raw_host or "%" in raw_host:
        raise UnsafeWallpaperUrlError("壁纸地址缺少有效主机名")

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        raise UnsafeWallpaperUrlError("壁纸地址端口无效")
    if not (1 <= port <= 65535):
        raise UnsafeWallpaperUrlError("壁纸地址端口无效")

    normalized_host = raw_host.rstrip(".").lower()
    if not normalized_host or normalized_host == "localhost" or normalized_host.endswith(
        (".localhost", ".local", ".internal")
    ):
        raise UnsafeWallpaperUrlError("不允许访问本地或内网主机")

    # 直接 IP 字面量
    try:
        literal_ip = ipaddress.ip_address(raw_host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not _is_public_ip(literal_ip):
            raise UnsafeWallpaperUrlError("不允许访问非公网 IP 地址")
        return scheme, str(literal_ip), port, [str(literal_ip)]

    try:
        ascii_host = normalized_host.encode("idna").decode("ascii")
    except UnicodeError:
        raise UnsafeWallpaperUrlError("壁纸主机名格式无效")

    try:
        addr_infos = socket.getaddrinfo(ascii_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise UnsafeWallpaperUrlError("壁纸主机名无法解析")

    pinned_ips: List[str] = []
    seen = set()
    for info in addr_infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            raise UnsafeWallpaperUrlError("壁纸主机解析结果无效")
        if not _is_public_ip(ip_obj):
            raise UnsafeWallpaperUrlError("不允许访问解析到非公网地址的主机")
        canonical_ip = str(ip_obj)
        if canonical_ip not in seen:
            seen.add(canonical_ip)
            pinned_ips.append(canonical_ip)

    if not pinned_ips:
        raise UnsafeWallpaperUrlError("壁纸主机未解析到可用公网地址")

    return scheme, ascii_host, port, pinned_ips


def _build_pinned_request_parts(
    url: str, scheme: str, ascii_host: str, port: int, pinned_ip: str
) -> Tuple[str, Dict[str, str], Dict[str, str]]:
    """构造直连已校验公网 IP 的请求 URL、Host 头和 TLS SNI 扩展（防止 DNS 重绑定）。"""
    parsed = urlsplit(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    ip_obj = ipaddress.ip_address(pinned_ip)
    ip_host = f"[{pinned_ip}]" if isinstance(ip_obj, ipaddress.IPv6Address) else pinned_ip
    default_port = 443 if scheme == "https" else 80
    pinned_netloc = ip_host if port == default_port else f"{ip_host}:{port}"
    pinned_url = f"{scheme}://{pinned_netloc}{path}"

    try:
        host_is_v6 = isinstance(ipaddress.ip_address(ascii_host), ipaddress.IPv6Address)
    except ValueError:
        host_is_v6 = False
    host_display = f"[{ascii_host}]" if host_is_v6 else ascii_host
    host_header = host_display if port == default_port else f"{host_display}:{port}"

    headers = {"Host": host_header, "Accept-Encoding": "identity"}
    extensions: Dict[str, str] = {}
    if scheme == "https":
        extensions["sni_hostname"] = ascii_host
    return pinned_url, headers, extensions


async def _fetch_single_hop_pinned(
    client: httpx.AsyncClient, url: str
) -> Tuple[int, httpx.Headers, bytes, str]:
    """校验当前 URL 并直连其已校验公网 IP，流式读取未压缩响应并限制最大字节数。"""
    scheme, ascii_host, port, pinned_ips = await asyncio.to_thread(validate_public_http_url, url)

    last_connect_err: Optional[Exception] = None
    for pinned_ip in pinned_ips:
        pinned_url, headers, extensions = _build_pinned_request_parts(
            url, scheme, ascii_host, port, pinned_ip
        )
        try:
            async with client.stream(
                "GET", pinned_url, headers=headers, extensions=extensions
            ) as resp:
                status_code = resp.status_code
                resp_headers = resp.headers
                if status_code in (301, 302, 303, 307, 308):
                    return status_code, resp_headers, b"", url

                content_encoding = (resp_headers.get("content-encoding") or "").strip().lower()
                if content_encoding and content_encoding != "identity":
                    raise WallpaperSourceError("不支持压缩编码的壁纸响应")

                cl_header = resp_headers.get("content-length")
                if cl_header is not None:
                    try:
                        if int(cl_header) > MAX_FILE_SIZE:
                            raise WallpaperSourceError("壁纸响应体积超过 10MB 限制")
                    except ValueError:
                        pass

                chunks: List[bytes] = []
                total = 0
                async for chunk in resp.aiter_raw(chunk_size=STREAM_CHUNK_SIZE):
                    total += len(chunk)
                    if total > MAX_FILE_SIZE:
                        raise WallpaperSourceError("壁纸响应体积超过 10MB 限制")
                    chunks.append(chunk)
                return status_code, resp_headers, b"".join(chunks), url
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            last_connect_err = e
            continue

    assert last_connect_err is not None
    raise last_connect_err


async def _fetch_safe_public_image_impl(
    url: str, timeout: float, client_kwargs: Optional[Dict] = None
) -> Tuple[bytes, str]:
    current_url = (url or "").strip()
    kwargs = {"timeout": timeout, "follow_redirects": False, "trust_env": False}
    if client_kwargs:
        kwargs.update(client_kwargs)
    async with httpx.AsyncClient(**kwargs) as client:
        for _ in range(MAX_WALLPAPER_REDIRECTS + 1):
            try:
                status_code, resp_headers, body, logical_url = await _fetch_single_hop_pinned(
                    client, current_url
                )
            except UnsafeWallpaperUrlError:
                raise
            except WallpaperSourceError:
                raise
            except httpx.RequestError as e:
                raise WallpaperSourceError(f"请求失败（{type(e).__name__}: {e}）") from e

            if status_code in (301, 302, 303, 307, 308):
                location = (resp_headers.get("location") or "").strip()
                if not location:
                    raise WallpaperSourceError(f"重定向缺少 Location 头（HTTP {status_code}）")
                try:
                    current_url = urljoin(logical_url, location)
                except ValueError as e:
                    raise UnsafeWallpaperUrlError("壁纸重定向地址无效") from e
                continue

            detected_ct = detect_image_content_type(body)
            if status_code == 200 and detected_ct is not None:
                return body, detected_ct

            safe_headers = {}
            if resp_headers.get("content-type"):
                safe_headers["content-type"] = resp_headers.get("content-type")
            pseudo_resp = httpx.Response(
                status_code=status_code,
                headers=safe_headers,
                content=body,
                request=httpx.Request("GET", logical_url),
            )
            raise WallpaperSourceError(describe_bad_image_response(pseudo_resp))

    raise WallpaperSourceError("壁纸源重定向次数过多")


async def fetch_safe_public_image(
    url: str, timeout: float = 10.0, client_kwargs: Optional[Dict] = None
) -> Tuple[bytes, str]:
    """安全拉取公网壁纸图片：逐跳校验公网 IP、固定连接 IP（防 DNS 重绑定）、限制重定向与响应大小与总耗时。"""
    try:
        return await asyncio.wait_for(
            _fetch_safe_public_image_impl(url, timeout, client_kwargs=client_kwargs),
            timeout=timeout,
        )
    except asyncio.TimeoutError as e:
        raise WallpaperSourceError("壁纸代理下载超时") from e


def _html_title(body: bytes) -> str:
    """从 HTML 响应里抠 <title>，用来判断对面回的是 404 页还是反爬校验页。"""
    try:
        text = (body or b"")[:4000].decode("utf-8", "replace")
    except Exception:
        return ""
    match = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()[:60]


def describe_bad_image_response(resp) -> str:
    """把「不是可用图片」的响应翻译成人话：状态码 / 类型 / 体积 / 头部字节 / 网页标题 / 最终 URL。

    日志与接口报错共用，避免只抛一句「返回无效数据」让人没法排查。
    """
    body = resp.content or b""
    status = resp.status_code
    content_type = (resp.headers.get("content-type") or "").split(";")[0].strip() or "(无)"
    size = len(body)
    url = str(resp.url)
    head = " ".join(f"{byte:02x}" for byte in body[:12]) or "(空)"

    if status != 200:
        extra = ""
        if "html" in content_type.lower():
            title = _html_title(body)
            extra = f"，页面标题「{title}」" if title else ""
        return f"源站返回 HTTP {status}（{content_type}，{size} 字节{extra}）：{url}"

    if "html" in content_type.lower() or body[:1] == b"<":
        title = _html_title(body)
        hint = ("，像是 CDN 的反爬/人机校验页"
                if (b"__tst_status" in body or b"EO_Bot" in body) else "，像是错误页")
        return (f"返回的是网页而不是图片（{content_type}，{size} 字节"
                f"{'，标题「' + title + '」' if title else ''}{hint}）：{url}")

    if size == 0:
        return f"响应为空（{content_type}）：{url}"

    return f"响应不是可识别的图片（{content_type}，{size} 字节，头部 {head}）：{url}"


def _log_prefetch_failure(device: str, detail: str) -> None:
    """同一设备连续失败只在第 1 次与每 10 次打 WARNING，其余降 DEBUG（源站抽风时别刷屏）。"""
    streak = _fail_streak.get(device, 0) + 1
    _fail_streak[device] = streak
    text = f"[壁纸] {DEVICE_LABELS[device]}预取失败（连续 {streak} 次）：{detail}"
    if streak == 1 or streak % 10 == 0:
        logger.warning(text)
    else:
        logger.debug(text)


async def _download_online(url: str) -> Tuple[bytes, str]:
    """下载在线壁纸并校验，返回 (内容, content_type)；失败抛 `WallpaperSourceError`。

    失败会按 `FETCH_ATTEMPTS` 重抽（随机源换一次抽签常常就好了）；
    非法或指向非公网的地址不重试，直接抛 `UnsafeWallpaperUrlError`。
    """
    problems: List[str] = []
    for _ in range(FETCH_ATTEMPTS):
        try:
            return await fetch_safe_public_image(url, timeout=15.0)
        except UnsafeWallpaperUrlError:
            raise
        except WallpaperSourceError as e:
            problems.append(str(e))

    # 两次结果常常一模一样，去重后更好读
    raise WallpaperSourceError("；".join(dict.fromkeys(problems)))


async def prefetch_once(device: str = DEVICE_PC) -> bool:
    """按某设备的配置预取一次。本地图无需预取，直接视为就绪。"""
    device = normalize_device(device)
    cfg = get_wallpaper_config(device)
    target = resolve_wallpaper_target(cfg, device)

    if target.startswith("local:"):
        _fail_streak[device] = 0
        return True

    try:
        content, content_type = await _download_online(target)
    except WallpaperSourceError as e:
        _log_prefetch_failure(device, str(e))
        return False

    st = cfg.get("source_type", "api")
    # 本地图缺失时 resolve_wallpaper_target 已回落在在线源，这里同步修正来源类型
    if st not in ("api", "url"):
        st = "api"
    source_id = cfg.get("api_source_id", "") if st == "api" else ""
    source_url = target if st == "url" else ""
    # 落盘 + 图库索引是同步文件 I/O（图片可到 MB 级、library.json 几十 KB）：
    # 丢到线程池，别卡事件循环（与 /wallpaper_proxy 里的调用方式保持一致）。
    filename = await asyncio.to_thread(
        record_history, content, st, source_id, source_url, content_type, device
    )
    if filename:
        _fail_streak[device] = 0
        logger.info(f"[壁纸] {DEVICE_LABELS[device]}后台预取完成并收录历史: {filename}")
        return True
    logger.warning(f"[壁纸] {DEVICE_LABELS[device]}预取到的图片未能收录（历史图落盘失败）")
    return False


def _device_interval(cfg: Dict) -> int:
    """读取某设备的后台下载间隔；0 / 负值表示停止下载。"""
    try:
        return int(cfg.get("refresh_interval", 60))
    except (TypeError, ValueError):
        return 60


async def _prefetch_device(device: str):
    """预取单个设备；成功后按完成时间重新计时，异常只记录不打断循环。"""
    try:
        await prefetch_once(device)
    except Exception as e:
        logger.warning(f"[壁纸] {DEVICE_LABELS[device]}预取异常: {type(e).__name__}: {e}")
    finally:
        _last_prefetch_at[device] = time.monotonic()


async def wallpaper_prefetch_loop():
    """后台预取循环：各设备按自己的 refresh_interval 独立预取；0 = 停止下载。"""
    logger.info("[壁纸] 后台预取循环已启动（电脑端 / 移动端独立）")
    while True:
        now = time.monotonic()
        due: List[str] = []
        waits: List[float] = []
        for device in SUPPORTED_DEVICES:
            interval = _device_interval(get_wallpaper_config(device))
            if interval <= 0:
                continue
            interval = max(interval, 10)
            next_at = _last_prefetch_at.get(device, 0.0) + interval
            if next_at <= now:
                due.append(device)
            else:
                waits.append(next_at - now)

        if due:
            # 两端可能同时到期：并发预取，避免慢速源拖住另一台设备
            await asyncio.gather(*(_prefetch_device(device) for device in due))
            # 预取完立即重新评估，让另一台设备的到期时间不被顺延
            continue

        if not waits:
            # 两个设备都停止后台下载：仅等待配置变更后重新评估
            try:
                await _prefetch_wake.wait()
            finally:
                _prefetch_wake.clear()
            continue

        timeout = max(0.5, min(waits))
        try:
            await asyncio.wait_for(_prefetch_wake.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            _prefetch_wake.clear()


def notify_wallpaper_config_changed(device: Optional[str] = None):
    """配置变更后调用：唤醒预取循环。

    指定 device 时只让该设备立即按新配置重新预取，避免牵连另一台设备的节奏。
    """
    targets = SUPPORTED_DEVICES if device is None else (normalize_device(device),)
    for target in targets:
        _last_prefetch_at[target] = 0.0
    try:
        _prefetch_wake.set()
    except RuntimeError:
        pass
