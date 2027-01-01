"""Security regression tests for wallpaper proxy, uploads, real audit_middleware, and SSRF/LFI controls."""
import asyncio
import importlib.util
import io
import os
import socket
import ssl
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services import wallpaper_service as ws


def _make_image_bytes(fmt: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(12, 34, 56)).save(buf, format=fmt)
    return buf.getvalue()


PNG_BYTES = _make_image_bytes("PNG")
BMP_BYTES = _make_image_bytes("BMP")


@pytest.fixture
def isolated_wallpaper_dir(tmp_path, monkeypatch):
    wp_dir = tmp_path / "wallpaper"
    wp_dir.mkdir(parents=True, exist_ok=True)
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET_DATA", encoding="utf-8")
    valid_img = wp_dir / "valid.png"
    valid_img.write_bytes(PNG_BYTES)
    lib_json = wp_dir / "library.json"
    lib_json.write_text("[]", encoding="utf-8")

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ws, "WALLPAPER_DIR", str(wp_dir))
    monkeypatch.setattr(ws, "LIBRARY_INDEX_PATH", str(lib_json))

    fake_config_state = {"wallpaper": {"devices": {}}}
    monkeypatch.setattr(ws, "get_config", lambda: fake_config_state)
    monkeypatch.setattr(ws, "save_config", lambda cfg: fake_config_state.update(cfg))

    return tmp_path, wp_dir, secret_file, valid_img


def _load_real_app_with_production_middleware(
    tmp_path, monkeypatch, auth_enabled=True, valid_token="valid-secret-token"
):
    """Load the REAL backend/app/main.py (with its production audit_middleware) and real appearance.py."""
    # Stub only unrelated heavy DB/scheduler/other-router modules so main.py loads cleanly offline.
    sec_mod = types.ModuleType("app.core.security")

    async def _verify(token):
        return bool(token and token == valid_token)

    sec_mod.verify_request_token = _verify
    monkeypatch.setitem(sys.modules, "app.core.security", sec_mod)

    cfg_mod = types.ModuleType("app.services.config_service")

    class _FakeConfigService:
        @staticmethod
        async def get(key, default=None):
            if key == "auth_enabled":
                return auth_enabled
            if key == "audit_enabled":
                return False
            return default

    cfg_mod.ConfigService = _FakeConfigService
    monkeypatch.setitem(sys.modules, "app.services.config_service", cfg_mod)

    # Load real appearance.py
    app_spec = importlib.util.spec_from_file_location(
        "lens_real_appearance",
        BACKEND_DIR / "app" / "api" / "appearance.py",
    )
    appearance = importlib.util.module_from_spec(app_spec)
    assert app_spec and app_spec.loader
    app_spec.loader.exec_module(appearance)
    monkeypatch.setattr(appearance, "WALLPAPER_DIR", ws.WALLPAPER_DIR)

    # Build lightweight stubs for non-appearance imports in app/main.py
    api_pkg = types.ModuleType("app.api")
    root_router = APIRouter()
    root_router.include_router(appearance.router, prefix="/appearance")
    api_pkg.router = root_router
    monkeypatch.setitem(sys.modules, "app.api", api_pkg)

    sys_mod = types.ModuleType("app.api.system")
    sys_mod.CURRENT_VERSION = "v3.4.5"
    monkeypatch.setitem(sys.modules, "app.api.system", sys_mod)

    logger_mod = types.ModuleType("app.utils.logger")
    import logging
    logger_mod.logger = logging.getLogger("lens_test")
    logger_mod.audit_log = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "app.utils.logger", logger_mod)

    sqla_mod = types.ModuleType("sqlalchemy")
    sqla_mod.select = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqla_mod)

    db_sess_mod = types.ModuleType("app.db.session")
    db_sess_mod.engine = None
    db_sess_mod.Base = object
    db_sess_mod.get_db = lambda: None
    monkeypatch.setitem(sys.modules, "app.db.session", db_sess_mod)

    models_pkg = types.ModuleType("app.models")
    models_pkg.__all__ = []
    monkeypatch.setitem(sys.modules, "app.models", models_pkg)

    user_mod = types.ModuleType("app.models.user")
    user_mod.User = object
    monkeypatch.setitem(sys.modules, "app.models.user", user_mod)

    auth_mod = types.ModuleType("app.utils.auth")
    auth_mod.get_password_hash = lambda pw: pw
    monkeypatch.setitem(sys.modules, "app.utils.auth", auth_mod)

    audit_mod = types.ModuleType("app.utils.audit")

    async def _noop_async(*a, **kw):
        return a[0] if a else None

    audit_mod.add_audit_log = _noop_async
    audit_mod.mask_sensitive_data = _noop_async
    monkeypatch.setitem(sys.modules, "app.utils.audit", audit_mod)

    paths_mod = types.ModuleType("app.core.paths")
    paths_mod.DATA_DIR = str(tmp_path)
    paths_mod.WALLPAPER_DIR = ws.WALLPAPER_DIR
    paths_mod.NAV_ICONS_DIR = str(tmp_path / "nav_icons")
    paths_mod.NAV_BACKGROUNDS_DIR = str(tmp_path / "nav_backgrounds")
    paths_mod.ensure_runtime_dirs = lambda: (
        os.makedirs(paths_mod.NAV_ICONS_DIR, exist_ok=True),
        os.makedirs(paths_mod.NAV_BACKGROUNDS_DIR, exist_ok=True),
    )
    monkeypatch.setitem(sys.modules, "app.core.paths", paths_mod)

    # Load real backend/app/main.py so its actual audit_middleware runs verbatim
    main_spec = importlib.util.spec_from_file_location(
        "lens_real_main",
        BACKEND_DIR / "app" / "main.py",
    )
    main_mod = importlib.util.module_from_spec(main_spec)
    assert main_spec and main_spec.loader
    main_spec.loader.exec_module(main_mod)
    return main_mod.app, appearance


# ── Path Confinement / LFI / Arbitrary Delete / Format Consistency Tests ───


def test_resolve_safe_wallpaper_path_blocks_traversal_symlinks_and_non_images(isolated_wallpaper_dir):
    tmp_path, wp_dir, secret_file, valid_img = isolated_wallpaper_dir
    symlink_img = wp_dir / "link.png"
    os.symlink(secret_file, symlink_img)
    fake_img = wp_dir / "spoofed.png"
    fake_img.write_text("<html>not a png</html>", encoding="utf-8")

    assert ws.resolve_safe_wallpaper_path("valid.png") == os.path.realpath(valid_img)
    assert ws.resolve_safe_wallpaper_path("/etc/passwd") is None
    assert ws.resolve_safe_wallpaper_path("../secret.txt") is None
    assert ws.resolve_safe_wallpaper_path("..\\secret.txt") is None
    assert ws.resolve_safe_wallpaper_path("library.json") is None
    assert ws.resolve_safe_wallpaper_path("sub/valid.png") is None
    assert ws.resolve_safe_wallpaper_path("link.png") is None
    assert ws.read_local_image("/etc/passwd") is None
    assert ws.read_local_image("../secret.txt") is None
    assert ws.read_local_image("library.json") is None
    assert ws.read_local_image("link.png") is None
    assert ws.read_local_image("spoofed.png") is None
    assert ws.remove_library_entry("../secret.txt", "upload") is False
    assert secret_file.exists()


def test_production_middleware_enforces_auth_and_blocks_lfi_ssrf_and_unauth_delete(
    isolated_wallpaper_dir, monkeypatch
):
    tmp_path, wp_dir, secret_file, valid_img = isolated_wallpaper_dir
    app, _ = _load_real_app_with_production_middleware(tmp_path, monkeypatch)
    client = TestClient(app)

    # Unauthenticated LFI attempts -> 401 from real audit_middleware
    r1 = client.get("/api/appearance/wallpaper_proxy", params={"url": f"local:{secret_file}"})
    assert r1.status_code == 401
    assert "TOP_SECRET_DATA" not in r1.text

    r2 = client.get("/api/appearance/wallpaper_proxy", params={"url": "local:../secret.txt"})
    assert r2.status_code == 401

    # Unauthenticated SSRF attempt -> 401
    r3 = client.get(
        "/api/appearance/wallpaper_proxy",
        params={"url": "http://127.0.0.1:6565/api/server/current"},
    )
    assert r3.status_code == 401

    # Unauthenticated refresh=true -> 401
    r4 = client.get("/api/appearance/wallpaper_proxy", params={"refresh": "true"})
    assert r4.status_code == 401

    # Unauthenticated HPP -> 401
    r5 = client.get("/api/appearance/wallpaper_proxy?url=&url=local:/etc/passwd")
    assert r5.status_code == 401

    # Unauthenticated DELETE upload -> 401 (previously bypassed via startswith)
    r_del_unauth = client.delete("/api/appearance/wallpaper/uploads/valid.png")
    assert r_del_unauth.status_code == 401
    assert valid_img.exists()

    # Forged Upgrade: websocket header MUST NOT bypass auth middleware on any HTTP endpoint
    ws_headers = {"Upgrade": "websocket"}
    assert (
        client.get(
            "/api/appearance/wallpaper_proxy",
            params={"url": f"local:{secret_file}"},
            headers=ws_headers,
        ).status_code
        == 401
    )
    assert (
        client.delete("/api/appearance/wallpaper/uploads/valid.png", headers=ws_headers).status_code
        == 401
    )
    assert (
        client.put(
            "/api/appearance/wallpaper/config",
            json={"source_type": "url", "custom_url": "https://example.com/a.png"},
            headers=ws_headers,
        ).status_code
        == 401
    )
    assert valid_img.exists()

    # Authenticated LFI attempts -> 400 (never 200)
    headers = {"Authorization": "Bearer valid-secret-token"}
    r6 = client.get("/api/appearance/wallpaper_proxy", params={"url": f"local:{secret_file}"}, headers=headers)
    assert r6.status_code == 400
    assert "TOP_SECRET_DATA" not in r6.text

    r7 = client.get("/api/appearance/wallpaper_proxy", params={"url": "local:../secret.txt"}, headers=headers)
    assert r7.status_code == 400

    r8 = client.get("/api/appearance/wallpaper_proxy", params={"url": "local:library.json"}, headers=headers)
    assert r8.status_code == 400

    # Authenticated valid local image works with nosniff
    r9 = client.get("/api/appearance/wallpaper_proxy", params={"url": "local:valid.png"}, headers=headers)
    assert r9.status_code == 200
    assert r9.content == PNG_BYTES
    assert r9.headers["x-content-type-options"] == "nosniff"


def test_configured_wallpaper_login_flow_and_bmp_upload_read_consistency(
    isolated_wallpaper_dir, monkeypatch
):
    tmp_path, _, _, _ = isolated_wallpaper_dir
    ws.save_wallpaper_config("pc", {"source_type": "upload", "upload_filename": "valid.png"})
    app, _ = _load_real_app_with_production_middleware(tmp_path, monkeypatch)
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-secret-token"}

    # Login page no-url configured wallpaper works without auth
    r = client.get("/api/appearance/wallpaper_proxy?device=pc&_ts=12345")
    assert r.status_code == 200
    assert r.content == PNG_BYTES

    # GET valid upload works without auth; library.json blocked
    r_ok = client.get("/api/appearance/wallpaper/uploads/valid.png")
    assert r_ok.status_code == 200
    assert r_ok.content == PNG_BYTES

    r_json = client.get("/api/appearance/wallpaper/uploads/library.json")
    assert r_json.status_code == 400

    # BMP upload succeeds AND is readable via upload/proxy routes (format consistency)
    r_up_bmp = client.post(
        "/api/appearance/wallpaper/upload",
        files={"file": ("sample.bmp", BMP_BYTES, "image/bmp")},
        headers=headers,
    )
    assert r_up_bmp.status_code == 200
    bmp_name = r_up_bmp.json()["filename"]
    r_get_bmp = client.get(f"/api/appearance/wallpaper/uploads/{bmp_name}")
    assert r_get_bmp.status_code == 200
    assert r_get_bmp.headers["content-type"] == "image/bmp"

    # Spoofed non-image upload rejected
    r_up_bad = client.post(
        "/api/appearance/wallpaper/upload",
        files={"file": ("evil.png", b"\x89PNG\r\n\x1a\n<script>alert(1)</script>", "image/png")},
        headers=headers,
    )
    assert r_up_bad.status_code == 400

    # Oversized upload rejected via route streaming limit (413)
    monkeypatch.setattr(ws, "MAX_FILE_SIZE", 1024)
    r_up_big = client.post(
        "/api/appearance/wallpaper/upload",
        files={"file": ("big.png", PNG_BYTES + b"\x00" * 2048, "image/png")},
        headers=headers,
    )
    assert r_up_big.status_code == 413

    # Pre-multipart middleware rejects oversized Content-Length before form parsing (413)
    r_up_cl = client.post(
        "/api/appearance/wallpaper/upload",
        content=b"x",
        headers={
            **headers,
            "Content-Type": "multipart/form-data; boundary=abc",
            "Content-Length": str(ws.MAX_FILE_SIZE + 512 * 1024),
        },
    )
    assert r_up_cl.status_code == 413

    # Pre-multipart middleware rejects oversized body exceeding max_multipart_body (413)
    r_up_huge = client.post(
        "/api/appearance/wallpaper/upload",
        files={"file": ("huge.png", PNG_BYTES + b"\x00" * (300 * 1024), "image/png")},
        headers=headers,
    )
    assert r_up_huge.status_code == 413

    # Pre-multipart middleware also rejects chunked/streaming body with no Content-Length (413)
    def _chunked_multipart():
        yield b"--abc\r\nContent-Disposition: form-data; name=\"file\"; filename=\"stream.png\"\r\nContent-Type: image/png\r\n\r\n"
        for _ in range(10):
            yield b"\x00" * (40 * 1024)
        yield b"\r\n--abc--\r\n"

    r_up_chunked = client.post(
        "/api/appearance/wallpaper/upload",
        content=_chunked_multipart(),
        headers={
            **headers,
            "Content-Type": "multipart/form-data; boundary=abc",
        },
    )
    assert r_up_chunked.status_code == 413


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "GIF", "BMP"])
def test_detect_image_content_type_rejects_truncated_images_and_missing_pillow(fmt, monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(10, 20, 30)).save(buf, format=fmt)
    full_bytes = buf.getvalue()
    assert ws.detect_image_content_type(full_bytes) is not None

    truncated = full_bytes[:-12]
    assert ws.detect_image_content_type(truncated) is None

    # Fail closed when Pillow is unavailable
    monkeypatch.setattr(ws, "Image", None)
    assert ws.detect_image_content_type(full_bytes) is None


def test_detect_image_content_type_validates_all_animation_frames_and_bounds(monkeypatch):
    from PIL import GifImagePlugin

    frames = [Image.new("RGB", (64, 64), color=(10 * i, 20, 30)) for i in range(5)]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    anim_gif = buf.getvalue()

    assert ws.detect_image_content_type(anim_gif) == "image/gif"
    # Truncating final frame must fail validation
    assert ws.detect_image_content_type(anim_gif[:-12]) is None

    # Exceeding MAX_IMAGE_FRAMES must fail with early termination (never scanning all frames)
    monkeypatch.setattr(ws, "MAX_IMAGE_FRAMES", 2)
    seen_frames = []
    orig_seek = GifImagePlugin.GifImageFile._seek

    def traced_seek(self, frame, *args, **kwargs):
        seen_frames.append(frame)
        return orig_seek(self, frame, *args, **kwargs)

    monkeypatch.setattr(GifImagePlugin.GifImageFile, "_seek", traced_seek)
    assert ws.detect_image_content_type(anim_gif) is None
    assert max(seen_frames) <= 2


# ── SSRF Validation, Redirect Re-Validation, NAT64, Compression & Size Tests ──


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "http://127.0.0.1:6565/api/server/current",
        "http://localhost/admin",
        "http://foo.localhost/img.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal.png",
        "http://172.16.0.5/internal.png",
        "http://192.168.1.1/router.png",
        "http://100.64.0.1/cgnat.png",
        "http://0.0.0.0/img.png",
        "http://[::1]/img.png",
        "http://[::1/malformed.png",
        "http://[::ffff:127.0.0.1]/img.png",
        "http://[64:ff9b::127.0.0.1]/img.png",
        "http://[64:ff9b::93.184.216.34]/img.png",
        "http://[64:ff9b:1::93.184.216.34]/img.png",
        "http://[fe80::1]/img.png",
        "http://user:pass@93.184.216.34/img.png",
        "http://93.184.216.34/img.png\r\nX-Injected: 1",
    ],
)
def test_validate_public_http_url_blocks_private_nat64_and_malformed_urls(bad_url):
    with pytest.raises(ws.UnsafeWallpaperUrlError):
        ws.validate_public_http_url(bad_url)


def test_validate_public_http_url_blocks_dns_to_private_ip(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(ws.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ws.UnsafeWallpaperUrlError):
        ws.validate_public_http_url("https://rebind.example.com/wall.png")


def test_authenticated_ssrf_and_config_update_blocked(isolated_wallpaper_dir, monkeypatch):
    tmp_path, _, _, _ = isolated_wallpaper_dir
    app, _ = _load_real_app_with_production_middleware(tmp_path, monkeypatch)
    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-secret-token"}

    r = client.get(
        "/api/appearance/wallpaper_proxy",
        params={"url": "http://127.0.0.1:6565/api/server/current"},
        headers=headers,
    )
    assert r.status_code == 400

    r_cfg_ssrf = client.put(
        "/api/appearance/wallpaper/config",
        json={"source_type": "url", "custom_url": "http://169.254.169.254/latest/meta-data/"},
        headers=headers,
    )
    assert r_cfg_ssrf.status_code == 400

    r_cfg_lfi = client.put(
        "/api/appearance/wallpaper/config",
        json={"source_type": "upload", "upload_filename": "../../etc/passwd"},
        headers=headers,
    )
    assert r_cfg_lfi.status_code == 400


def test_fetch_safe_public_image_blocks_redirect_compression_and_oversize(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        if host == "cdn.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        raise socket.gaierror("unexpected host")

    monkeypatch.setattr(ws.socket, "getaddrinfo", fake_getaddrinfo)
    seen_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/redirect-internal":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:6565/secret"})
        if request.url.path == "/good.png":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                stream=httpx.ByteStream(PNG_BYTES),
            )
        if request.url.path == "/gzip.png":
            return httpx.Response(
                200,
                headers={"Content-Type": "image/png", "Content-Encoding": "gzip"},
                stream=httpx.ByteStream(PNG_BYTES),
            )
        if request.url.path == "/huge.png":
            return httpx.Response(
                200,
                headers={"Content-Type": "image/png", "Content-Length": str(ws.MAX_FILE_SIZE + 1)},
                stream=httpx.ByteStream(PNG_BYTES),
            )
        if request.url.path == "/bad-html":
            return httpx.Response(
                500,
                headers={"Content-Type": "text/html", "Content-Encoding": "identity"},
                stream=httpx.ByteStream(b"<html><title>Err</title></html>"),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    # 1. Redirect to loopback blocked before connecting to 127.0.0.1
    with pytest.raises(ws.UnsafeWallpaperUrlError):
        asyncio.run(
            ws.fetch_safe_public_image(
                "https://cdn.example.com/redirect-internal",
                client_kwargs={"transport": transport},
            )
        )
    assert len(seen_requests) == 1
    assert seen_requests[0].url.host == "93.184.216.34"
    assert seen_requests[0].headers["host"] == "cdn.example.com"
    assert seen_requests[0].headers["accept-encoding"] == "identity"
    assert seen_requests[0].extensions.get("sni_hostname") == "cdn.example.com"

    # 2. Valid public image returns verified image/png MIME (ignoring upstream text/html)
    body, ct = asyncio.run(
        ws.fetch_safe_public_image(
            "https://cdn.example.com/good.png",
            client_kwargs={"transport": transport},
        )
    )
    assert body == PNG_BYTES
    assert ct == "image/png"

    # 3. Compressed response rejected to prevent decompression bombs
    with pytest.raises(ws.WallpaperSourceError):
        asyncio.run(
            ws.fetch_safe_public_image(
                "https://cdn.example.com/gzip.png",
                client_kwargs={"transport": transport},
            )
        )

    # 4. Oversized response rejected
    with pytest.raises(ws.WallpaperSourceError):
        asyncio.run(
            ws.fetch_safe_public_image(
                "https://cdn.example.com/huge.png",
                client_kwargs={"transport": transport},
            )
        )

    # 5. Bad non-image response cleanly raises WallpaperSourceError
    with pytest.raises(ws.WallpaperSourceError):
        asyncio.run(
            ws.fetch_safe_public_image(
                "https://cdn.example.com/bad-html",
                client_kwargs={"transport": transport},
            )
        )


def test_real_tls_sni_pinning_with_httpx_and_httpcore(tmp_path, monkeypatch):
    """Integration test: real TLS handshake to pinned 127.0.0.1 with SNI + cert SAN verification."""
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=wallpaper-tls.test",
            "-addext",
            "subjectAltName=DNS:wallpaper-tls.test",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    observed = {"sni": None, "host": None}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            observed["host"] = self.headers.get("Host")
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG_BYTES)))
            self.end_headers()
            self.wfile.write(PNG_BYTES)

        def log_message(self, format, *args):
            pass

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    def _sni_cb(ssl_sock, server_name, ctx):
        observed["sni"] = server_name

    server_ctx.sni_callback = _sni_cb

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    client_ctx = ssl.create_default_context(cafile=str(cert_path))

    try:
        # 1. Matching SNI & SAN succeeds via real pinned-IP TLS handshake
        monkeypatch.setattr(
            ws,
            "validate_public_http_url",
            lambda u: ("https", "wallpaper-tls.test", port, ["127.0.0.1"]),
        )
        body, ct = asyncio.run(
            ws.fetch_safe_public_image(
                f"https://wallpaper-tls.test:{port}/ok.png",
                timeout=5.0,
                client_kwargs={"verify": client_ctx},
            )
        )
        assert body == PNG_BYTES
        assert ct == "image/png"
        assert observed["sni"] == "wallpaper-tls.test"
        assert observed["host"] == f"wallpaper-tls.test:{port}"

        # 2. Mismatched SNI fails TLS certificate hostname verification
        monkeypatch.setattr(
            ws,
            "validate_public_http_url",
            lambda u: ("https", "wrong-host.test", port, ["127.0.0.1"]),
        )
        with pytest.raises(ws.WallpaperSourceError):
            asyncio.run(
                ws.fetch_safe_public_image(
                    f"https://wrong-host.test:{port}/ok.png",
                    timeout=5.0,
                    client_kwargs={"verify": client_ctx},
                )
            )
    finally:
        httpd.shutdown()
        httpd.server_close()
