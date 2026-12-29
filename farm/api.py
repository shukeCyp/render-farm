"""Private network API for the LAN Blender render farm."""

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
import zipfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Literal

import anyio
from fastapi import Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from fastapi_offline import FastAPIOffline
from pydantic import BaseModel, Field

from .hub import PROBE, ROOT, lan_subnet, private
from .render import is_sequence, validate
from .store import GIB, MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, Queue, show

APP_VERSION = "0.3.5"
STATIC = Path(__file__).with_name("static")
WINDOWS_BUNDLE_FILES = (
    "farm/__init__.py",
    "farm/render.py",
    "farm/worker.py",
    "windows/run_worker.py",
    "windows/node_gui.py",
    "windows/README-Windows节点.md",
)
Card = Literal["CPU", "LOCAL"]
Kind = Literal["blender", "ffmpeg"]
JobID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
CmdID = Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")]
Lease = Annotated[str, Header(alias="X-Lease", pattern=r"^[0-9a-f]{48}$")]
binary = {
    "requestBody": {
        "required": True,
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    }
}
bearer = HTTPBearer(auto_error=False, description="输入此设备的访问密钥，不需要写 Bearer。")


class Job(BaseModel):
    id: str
    name: str
    kind: Kind
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    gpu: Literal["auto", "CPU", "LOCAL"]
    assigned_gpu: Card | None
    attempts: int
    created_at: float
    updated_at: float
    started_at: float = 0.0
    finished_at: float = 0.0
    duration_sec: float = 0.0
    wait_sec: float = 0.0
    input_bytes: int
    result_bytes: int
    options: dict[str, int | str | bool]
    error: str | None
    has_log: bool = False
    stop_partial: bool = False
    note: str = ""


class JobLog(Job):
    worker: str = ""
    log: str = ""


class FailReport(BaseModel):
    summary: str = Field(default="", max_length=500)
    log: str = Field(default="", max_length=131072)


class Claim(BaseModel):
    gpu: Card
    kinds: list[Kind] = Field(min_length=1, max_length=2)
    label: str = Field(default="", max_length=96)
    platform: Literal["", "windows", "linux", "macos"] = ""
    blender: str = Field(default="", max_length=128)
    disk_free_gb: float = Field(default=0.0, ge=0.0, le=1_000_000.0)
    version: str = Field(default="", max_length=32)
    uptime_sec: float = Field(default=0.0, ge=0.0)
    last_cleanup: float = Field(default=0.0, ge=0.0)
    paused: bool | None = None
    status_note: str | None = Field(default=None, max_length=240)


class CommandAck(BaseModel):
    ok: bool = True
    message: str = Field(default="", max_length=240)


class Enroll(BaseModel):
    name: str = Field(default="", max_length=64)


class WindowsReport(BaseModel):
    hostname: str = Field(default="", max_length=64)
    step: str = Field(default="", max_length=64)
    status: Literal["failed", "ok"] = "failed"
    message: str = Field(min_length=1, max_length=2000)
    detail: str = Field(default="", max_length=4000)
    device: str = Field(default="0", max_length=16)
    blender: str = Field(default="", max_length=200)
    gpu: str = Field(default="", max_length=200)
    source: Literal["script", "manual"] = "script"


def _scrub_tokens(text: str) -> str:
    return re.sub(r"rf_[A-Za-z0-9_-]{8,}", "rf_***", text or "")


def _read_reports(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_reports(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows[-50:], ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, path)


class Node(BaseModel):
    gpu: Card
    kinds: list[Kind] = Field(min_length=1, max_length=2)
    busy: bool


class RunningJob(BaseModel):
    id: str
    name: str
    kind: Kind
    options: dict[str, int | str | bool]
    started_at: float
    elapsed_sec: float


class Pool(BaseModel):
    nodes: list[Node]
    queue: int
    mode: str
    blender_only: bool = False
    running_jobs: list[RunningJob] = Field(default_factory=list)


errors = {
    "render": "渲染失败，请检查输入格式、素材是否打包和节点日志",
    "timeout": "渲染超时，请降低采样数或缩短素材",
    "large": "输出超过 32 GiB，请分段提交或降低分辨率",
    "transfer": "传输失败，请检查网络或剩余空间",
}


@asynccontextmanager
async def upload(request, q, maximum, *, incoming=False):
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/octet-stream":
        raise HTTPException(415, "请直接上传 application/octet-stream 文件")
    length = request.headers.get("content-length")
    if not length or not length.isdecimal():
        raise HTTPException(411, "请提供 Content-Length")
    size = int(length)
    if size <= 0 or size > maximum:
        raise HTTPException(413, f"文件大小必须在 1 字节到 {maximum // GIB} GiB 之间")
    # One event loop, with no await between checking and reserving disk capacity.
    reservations = request.app.state.uploads
    if len(reservations) >= 8:
        raise HTTPException(429, "同时上传过多，请稍后重试")
    reserved = sum(reservations.values())
    if shutil.disk_usage(q.files).free < size + reserved + GIB:
        raise HTTPException(507, "调度机磁盘空间不足")
    with q.db() as db:
        q.space(db, size + reserved, incoming=incoming)
    part = q.files / (secrets.token_hex(16) + ".part")
    reservations[part] = size
    try:
        total = 0
        async with asyncio.timeout(7200), await anyio.open_file(part, "xb") as f:
            async for chunk in request.stream():
                total += len(chunk)
                if total > size:
                    raise HTTPException(413, "上传超过声明长度")
                await f.write(chunk)
        if total != size:
            raise HTTPException(400, "文件传输不完整")
        yield part
    except TimeoutError as exc:
        raise HTTPException(408, "传输超时") from exc
    finally:
        reservations.pop(part, None)
        part.unlink(missing_ok=True)


def _lan_allowed(request, network, subnet):
    """Only direct connections to a known IPv4 origin, with no proxy or browser cross-site writes."""
    host, port = network
    headers = request.headers
    if not request.client or request.scope["scheme"] != "http":
        return False
    try:
        peer = ipaddress.IPv4Address(request.client.host)
    except ipaddress.AddressValueError:
        return False
    is_internal = request.scope["path"].startswith("/internal")
    if is_internal:
        auth_header = headers.get("authorization", "")
        if not auth_header.startswith("Bearer ") or len(auth_header) <= 7:
            return False
    if str(peer) == "127.0.0.1":
        authority = f"127.0.0.1:{port}"
    elif peer in subnet or (is_internal and private(str(peer))):
        authority = f"{host}:{port}"
    else:
        return False
    if headers.getlist("host") != [authority]:
        return False
    if any(h.startswith("x-forwarded-") or h in {"x-real-ip", "forwarded", "via"} for h in headers):
        return False
    if "origin" in headers and headers.getlist("origin") != [f"http://{authority}"]:
        return False
    return not (
        request.method not in {"GET", "HEAD"} and headers.get("sec-fetch-site") not in (None, "same-origin")
    )


def _find_windows_exe(state_dir: Path) -> Path | None:
    for candidate in (state_dir / "render-node.exe", ROOT / "dist" / "render-node.exe"):
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


_EXE_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def _exe_sha256(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key not in _EXE_HASH_CACHE:
        h = hashlib.sha256()
        with path.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        _EXE_HASH_CACHE.clear()
        _EXE_HASH_CACHE[key] = h.hexdigest()
    return _EXE_HASH_CACHE[key]


def create_app(directory=None, mode=None, network=None, *, lan=False):
    mode = mode or os.environ.get("FARM_MODE", "team")
    desktop = bool(network and mode == "mine")
    if lan and not desktop:
        raise ValueError("仅个人桌面模式可以启用内网直接访问")
    subnet = lan_subnet(network[0]) if lan else None
    InputKind = Literal["blender"] if desktop else Kind
    InputGPU = Literal["auto"] if mode == "mine" else Literal["auto", "LOCAL", "CPU"]
    q = Queue(Path(directory or os.environ.get("FARM_STATE", ".state/team")))

    @asynccontextmanager
    async def lifespan(app):
        async def maintain():
            while True:
                await asyncio.sleep(15)
                try:
                    await asyncio.to_thread(q.maintain)
                except (OSError, sqlite3.OperationalError):
                    logging.getLogger(__name__).exception("队列清理暂时失败，15 秒后重试")

        q.maintain(startup=True)
        task = asyncio.create_task(maintain())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPIOffline(
        title="渲染农场 · 局域网集群" if mode == "mine" else "渲染农场 · 成员接口",
        version="1.0",
        lifespan=lifespan,
        description=(
            "局域网同网段电脑直接提交整镜头 Blender 连渲任务，由在线 Windows / 本机 NVIDIA 显卡节点自动并行渲染并打包 ZIP 返回。查看 [Agent 调用说明](/agent.md)。"
            if lan
            else "仅供本人的设备使用。auto 在已接入的局域网 NVIDIA 显卡节点间分配。"
            if mode == "mine"
            else "在 Authorize 中输入成员密钥。先看节点，再上传文件。auto 只分配 GPU，本机试跑请选择 CPU。"
        )
        + "可排队等待节点，结果保留 72 小时。时间为 Unix 秒。仅提交有权处理的可信素材。",
        redoc_url=None,
        swagger_ui_parameters={"validatorUrl": None, "defaultModelsExpandDepth": -1},
    )
    app.state.queue = q
    app.state.uploads = {}
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def headers(request, call_next):
        if lan:
            if not _lan_allowed(request, network, subnet):
                return JSONResponse({"detail": "仅允许本机和同一网段的设备直接访问"}, status_code=403)
        elif mode == "mine":
            peer = request.client.host if request.client else ""
            local = (
                peer == "127.0.0.1"
                and request.url.hostname == "127.0.0.1"
                and request.scope["scheme"] == "http"
            )
            external = bool(
                network
                and request.scope["scheme"] == "https"
                and private(peer)
                and request.headers.get("host") == f"{network[0]}:{network[1]}"
            )
            if (
                not (local or external)
                or request.url.path.startswith("/internal")
                or any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-real-ip"))
            ):
                return JSONResponse({"detail": "仅限本人已配对的设备"}, status_code=403)
            request.state.device = external
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if lan:
            response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        script = "'self' 'unsafe-inline'" if request.url.path.startswith("/docs") else "'self'"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; script-src {script}; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
        )
        return response

    def auth(role):
        def check(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
            name = q.auth(credentials.credentials if credentials else "", role)
            if mode == "mine":
                if (request.state.device and name.startswith("pc-")) or (
                    not request.state.device and name == "local"
                ):
                    return "local"
                raise HTTPException(403, "本机密钥和其他电脑的配对密钥不可混用")
            return name

        return check

    def local_owner():
        return "local"

    def lan_worker(request: Request):
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        return q.auth(token, "worker")

    member = local_owner if lan else auth("member")
    worker = lan_worker if lan else auth("worker")

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/windows", include_in_schema=False)
    def windows_setup():
        return FileResponse(STATIC / "windows.html")

    @app.get("/windows/exe-info", include_in_schema=False)
    def windows_exe_info(request: Request):
        scheme = "http" if lan else ("https" if network else request.url.scheme)
        base = f"{scheme}://{network[0]}:{network[1]}" if network else str(request.base_url).rstrip("/")
        exe = _find_windows_exe(q.path)
        if not exe:
            return {"available": False, "version": APP_VERSION, "size": 0, "sha256": "", "url": base}
        return {
            "available": True,
            "version": APP_VERSION,
            "size": exe.stat().st_size,
            "sha256": _exe_sha256(exe),
            "url": f"{base}/windows/render-node.exe",
        }

    @app.get("/windows/render-node.exe", include_in_schema=False)
    def windows_exe_download():
        exe = _find_windows_exe(q.path)
        if not exe:
            raise HTTPException(
                404,
                "主控机尚未缓存 render-node.exe。请在主控管理端点击「拉取最新 Windows EXE」或从 GitHub Releases 下载。",
            )
        return FileResponse(
            exe,
            filename="render-node.exe",
            media_type="application/octet-stream",
        )

    @app.get("/windows/bundle.zip", include_in_schema=False)
    def windows_bundle():
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in WINDOWS_BUNDLE_FILES:
                p = ROOT / rel
                if p.is_file():
                    zf.write(p, rel)
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="render-farm-windows-node.zip"'},
        )

    if lan:
        report_file = q.path / "windows-reports.json"
        peers_file = q.path / "windows-peers.json"

        @app.post("/windows/enroll", include_in_schema=False)
        def windows_enroll(request: Request, req: Enroll | None = None):
            peer = request.client.host if request.client else ""
            raw = re.sub(r"[^a-zA-Z0-9_-]+", "-", (req.name if req else "").strip()).strip("-")
            base_name = raw[:48] if raw else "win-" + secrets.token_hex(4)
            clean = base_name
            try:
                peers = json.loads(peers_file.read_text(encoding="utf-8"))
                if not isinstance(peers, dict):
                    peers = {}
            except (OSError, ValueError):
                peers = {}
            # Never kick an existing worker belonging to a different LAN host (e.g. cloned Windows hostnames).
            owner_peer = peers.get(clean)
            if owner_peer and peer and owner_peer != peer:
                suffix = "-" + peer.rsplit(".", 1)[-1]
                clean = base_name[: 48 - len(suffix)].rstrip("-") + suffix
                if peers.get(clean) and peers.get(clean) != peer:
                    suffix = "-" + secrets.token_hex(3)
                    clean = base_name[: 48 - len(suffix)].rstrip("-") + suffix
            with q.db() as db:
                row = db.execute("SELECT role FROM keys WHERE name=?", (clean,)).fetchone()
                if row and row["role"] != "worker":
                    clean = (clean[:42] + "-node") if len(clean) > 42 else clean + "-node"
            token = q.key(clean, "worker", rotate=True)
            if peer:
                peers[clean] = peer
                tmp = peers_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(peers, ensure_ascii=False), encoding="utf-8")
                tmp.chmod(0o600)
                os.replace(tmp, peers_file)
            return {"name": clean, "token": token, "url": f"http://{network[0]}:{network[1]}"}

        @app.post("/windows/report", include_in_schema=False)
        def windows_report_create(report: WindowsReport, request: Request):
            entry = {
                "id": secrets.token_hex(8),
                "ts": time.time(),
                "peer": request.client.host if request.client else "",
                "hostname": _scrub_tokens(report.hostname.strip())[:64],
                "step": _scrub_tokens(report.step.strip())[:64] or "未知步骤",
                "status": report.status,
                "message": _scrub_tokens(report.message.strip())[:2000],
                "detail": _scrub_tokens(report.detail.strip())[:4000],
                "device": report.device.strip()[:16],
                "blender": _scrub_tokens(report.blender.strip())[:200],
                "gpu": _scrub_tokens(report.gpu.strip())[:200],
                "source": report.source,
            }
            rows = _read_reports(report_file)
            rows.append(entry)
            _write_reports(report_file, rows)
            return {"ok": True, "id": entry["id"], "entry": entry}

        @app.get("/windows/reports", include_in_schema=False)
        def windows_report_list():
            return {"reports": list(reversed(_read_reports(report_file)))}

        @app.delete("/windows/reports", include_in_schema=False)
        def windows_report_clear():
            _write_reports(report_file, [])
            return {"ok": True}

    @app.get("/healthz", include_in_schema=False)
    def health():
        with q.db() as db:
            db.execute("SELECT 1")
        return {"ok": True, "mode": mode, **({"lan": True} if lan else {})}

    if lan:

        @app.get("/agent.md", include_in_schema=False, response_class=PlainTextResponse)
        def agent_guide():
            """Plain text keeps the guide readable in browsers as well as HTTP clients."""
            guide = (ROOT / "docs" / "Agent内网.md").read_text(encoding="utf-8")
            return guide.replace("{{BASE}}", f"http://{network[0]}:{network[1]}")

    if mode == "mine":

        @app.post(
            "/v1/check",
            summary="零 CU 自检，不创建任务",
            tags=["设备"],
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/octet-stream": {
                            "schema": {"type": "string", "example": PROBE.decode("ascii")}
                        }
                    },
                }
            },
        )
        async def check_bytes(request: Request, owner=Depends(member)):
            """用 application/octet-stream 发送 ASCII 文本 render-farm-probe-v1，校验上传字节。"""
            if request.headers.get("content-length") != str(len(PROBE)) or await request.body() != PROBE:
                raise HTTPException(400, "只接收固定自检测例")
            return {"ok": True, "bytes": len(PROBE), "sha256": hashlib.sha256(PROBE).hexdigest()}

    if desktop:

        @app.get(
            "/v1/sample.blend",
            summary="下载内置 240 × 160 立方体测试场景",
            tags=["设备"],
            response_class=FileResponse,
        )
        def sample(owner=Depends(member)):
            return FileResponse(
                ROOT / "试跑素材" / "样片.blend",
                filename="sample.blend",
                media_type="application/octet-stream",
            )

    if desktop and not lan:
        from .pairing import exchange

        @app.get("/render_agent.py", include_in_schema=False)
        def client_script():
            return FileResponse(
                ROOT / "docs" / "render_agent.py", filename="render_agent.py", media_type="text/plain"
            )

        @app.post("/v1/pair", summary="使用一次性配对码领取设备密钥", tags=["设备"])
        def pair(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
            """仅在已核对指纹的内网 HTTPS 连接中使用。配对码作为 Bearer 发送，成功后只返回一次 token。推荐使用 render_agent.py pair 自动领取和保管。"""
            if not request.state.device or not credentials:
                raise HTTPException(403, "请使用其他电脑的 HTTPS 配对入口")
            try:
                return {"token": exchange(q, credentials.credentials)}
            except ValueError as exc:
                raise HTTPException(401, "配对链接无效、已过期或已领取") from exc

    @app.get(
        "/v1/pool",
        summary="查看已绑定会话和等待数" if mode == "mine" else "查看在线设备和全队等待数",
        tags=["设备"],
    )
    def pool(owner=Depends(member)) -> Pool:
        return {**q.pool(), "mode": mode, "blender_only": bool(mode == "mine" and network)}

    @app.post(
        "/v1/jobs",
        status_code=202,
        summary="上传一个任务",
        tags=["任务"],
        openapi_extra=binary,
        responses={413: {"description": "空文件或超过 32 GiB"}, 429: {"description": "已有 5 个活跃任务"}},
    )
    async def submit(
        request: Request,
        kind: InputKind = "blender",
        name: str = Query(min_length=1, max_length=140, description="带扩展名的文件名，例 scene.blend"),
        gpu: Annotated[
            InputGPU,
            Query(
                description="任务分配完全由主控服务统一调度，调用方无权指定节点或设备（仅支持 auto）"
                if mode == "mine"
                else "目标设备，auto 仅分配 GPU，本机试跑选 CPU"
            ),
        ] = "auto",
        engine: Literal["cycles", "eevee", "workbench"] = Query(
            "cycles", description="默认 Cycles CUDA。EEVEE 和 Workbench 还需要后台图形环境"
        ),
        width: int | None = Query(None, ge=16, le=8192, description="Blender 宽度，与高度同时提供"),
        height: int | None = Query(
            None,
            ge=16 if desktop else 0,
            le=8192,
            description="Blender 高度 16–8192，与宽度同时提供。"
            + ("" if desktop else "视频可选 0、720、1080、2160"),
        ),
        scale: int | None = Query(None, ge=1, le=200, description="场景分辨率百分比"),
        denoise: bool | None = Query(None, description="Cycles 降噪"),
        transparent: bool | None = Query(None, description="透明背景"),
        seed: int | None = Query(None, ge=0, le=2147483647, description="Cycles 随机种子"),
        camera: str | None = Query(None, min_length=1, max_length=128, description="相机对象名称"),
        frame: int = Query(
            1,
            ge=1,
            le=1048574,
            description="连渲起始帧（需与 frame_end 同时使用；省略则按场景起止帧整镜头连渲）"
            if lan
            else "Blender 帧号（连渲时为起始帧）",
        ),
        frame_end: int | None = Query(
            None,
            ge=1,
            le=1048574,
            description="连渲结束帧；设置后在同进程内连续渲染 frame..frame_end 并打包为 ZIP 返回",
        ),
        frame_step: int | None = Query(None, ge=1, le=100, description="连渲帧步长（默认 1）"),
        all_frames: bool | None = Query(
            None,
            description="内网模式默认 true，按场景自带起止帧在单进程内整镜头连渲并打包为 ZIP 返回（与 frame_end 互斥）"
            if lan
            else "设为 true 时按场景自带起止帧在单进程内整镜头连渲并打包为 ZIP 返回（与 frame_end 互斥）",
        ),
        samples: int = Query(32, ge=1, le=4096, description="采样数。Workbench 支持 1、5、8、11、16、32"),
        owner=Depends(member),
    ) -> Job:
        """上传已打包的 .blend（最大 32 GiB），单进程整镜头或帧段连渲并打包 ZIP 返回。"""
        fields = {
            "width": width,
            "scale": scale,
            "denoise": denoise,
            "transparent": transparent,
            "seed": seed,
            "camera": camera,
            "frame_end": frame_end,
            "frame_step": frame_step,
            "all_frames": all_frames,
        }
        extra_params = set(request.query_params) - {
            "name",
            "kind",
            "gpu",
            "frame",
            "samples",
            "engine",
            "height",
            *fields,
        }
        if extra_params:
            if extra_params & {"node", "worker", "target", "host", "device", "priority", "assign", "schedule"}:
                raise HTTPException(422, "任务分配完全由主控服务控制，调用方无权指定节点或调度参数")
            raise HTTPException(422, "不支持的参数，请查看 /docs")
        if network and mode == "mine" and kind != "blender":
            raise HTTPException(422, "个人管理端仅接收 Blender 场景")
        if any(ord(c) < 32 or c in "/\\" for c in name):
            raise HTTPException(422, "文件名不能含目录或控制字符")
        if mode == "mine":
            # Coordinator exclusively controls all scheduling in mine/LAN mode.
            gpu = "auto"
        suffix = Path(name).suffix.lower()
        if kind == "ffmpeg":
            if any(v is not None for v in fields.values()) or engine != "cycles":
                raise HTTPException(422, "视频不支持 Blender 参数")
            height = height or 0
            if suffix not in {".mov", ".mp4"} or height not in {0, 720, 1080, 2160}:
                raise HTTPException(422, "仅支持 mp4/mov，高度为 0、720、1080 或 2160")
            options = {"height": height}
        else:
            if suffix != ".blend":
                raise HTTPException(422, "请上传已打包的 .blend 文件")
            options = {"samples": samples}
            if lan:
                if all_frames and frame_end is not None:
                    raise HTTPException(422, "all_frames 与 frame_end 不能同时指定")
                if all_frames is False:
                    raise HTTPException(
                        422,
                        "已关闭单帧渲染：请直接上传整镜头（默认 all_frames=true），或同时指定 frame 与 frame_end 连渲帧段，结果打包为 .zip 返回",
                    )
                if frame_end is not None:
                    options["frame"] = frame
                    options["frame_end"] = frame_end
                elif "frame" in request.query_params and not all_frames:
                    raise HTTPException(
                        422,
                        "已关闭单帧渲染：请直接上传整镜头（默认 all_frames=true），或同时指定 frame 与 frame_end 连渲帧段，结果打包为 .zip 返回",
                    )
                else:
                    options["all_frames"] = True
            else:
                options["frame"] = frame
                if frame_end is not None:
                    options["frame_end"] = frame_end
                if all_frames is not None:
                    options["all_frames"] = all_frames
            if "engine" in request.query_params or network:
                options["engine"] = engine
            options.update(
                {
                    k: v
                    for k, v in (fields | {"height": height}).items()
                    if k not in {"frame_end", "all_frames"} and v is not None
                }
            )
            try:
                validate("blender", options, "LOCAL" if gpu == "auto" else gpu)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        with q.db() as db:
            q.capacity(db, owner)
        async with upload(request, q, MAX_INPUT_BYTES, incoming=True) as part:
            if not lan and member(request, await bearer(request)) != owner:
                raise HTTPException(403, "身份已变更")
            return q.submit(owner, name, kind, gpu, options, part)

    @app.get("/v1/jobs", summary="列出我的最近任务", tags=["任务"])
    def listing(limit: int = Query(100, ge=1, le=200), owner=Depends(member)) -> list[Job]:
        with q.db() as db:
            return [
                show(row)
                for row in db.execute(
                    "SELECT * FROM jobs WHERE owner=? ORDER BY created_at DESC LIMIT ?", (owner, limit)
                )
            ]

    @app.get("/v1/jobs/{job_id}", summary="查看我的任务", tags=["任务"])
    def detail(job_id: JobID, owner=Depends(member)) -> Job:
        with q.db() as db:
            return show(q.owned(db, owner, job_id))

    @app.get("/v1/jobs/{job_id}/log", summary="查看我的任务日志", tags=["任务"])
    def job_log(job_id: JobID, owner=Depends(member)) -> JobLog:
        with q.db() as db:
            return show(q.owned(db, owner, job_id), include_worker=True, include_log=True)

    @app.delete("/v1/jobs/{job_id}", summary="取消等待中或执行中的任务", tags=["任务"])
    def cancel(job_id: JobID, owner=Depends(member)) -> Job:
        return q.cancel(owner, job_id)

    @app.post(
        "/v1/jobs/{job_id}/stop-partial",
        summary="提前结束运行中的序列任务并打包返回已渲染帧",
        tags=["任务"],
    )
    def stop_partial(job_id: JobID, owner=Depends(member)) -> Job:
        return q.request_stop_partial(owner, job_id)

    @app.get(
        "/v1/jobs/{job_id}/result",
        summary="下载我的结果",
        tags=["任务"],
        response_class=FileResponse,
        responses={
            200: {
                "description": "整镜头 / 帧段 PNG 序列 ZIP" if lan else ("单帧 RGBA PNG 或整镜头 ZIP" if desktop else "PNG、ZIP 或 MP4 文件"),
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            },
            409: {"description": "结果尚不可用"},
        },
    )
    def result(job_id: JobID, owner=Depends(member)):
        with q.db() as db:
            row = q.owned(db, owner, job_id)
            if row["status"] != "succeeded":
                raise HTTPException(409, "结果尚不可用")
            options = json.loads(row["options"])
            suffix = ".mp4" if row["kind"] == "ffmpeg" else (".zip" if is_sequence(options) else ".png")
            return FileResponse(
                q.files / (job_id + ".out"), filename=job_id + suffix, media_type="application/octet-stream"
            )

    @app.post("/internal/claim", include_in_schema=False)
    def claim(request: Request, node: Claim, name=Depends(worker)):
        peer = request.client.host if request.client else ""
        return q.claim(
            name,
            node.gpu,
            node.kinds,
            label=node.label,
            platform=node.platform,
            ip=peer,
            blender=node.blender,
            disk_free_gb=node.disk_free_gb,
            version=node.version,
            uptime_sec=node.uptime_sec,
            last_cleanup=node.last_cleanup,
            paused=node.paused,
            status_note=node.status_note,
        )

    @app.post("/internal/command/{cmd_id}/ack", include_in_schema=False)
    def command_ack(cmd_id: CmdID, ack: CommandAck, name=Depends(worker)):
        q.ack_command(name, cmd_id, ok=ack.ok, message=ack.message)
        return {"ok": True}

    @app.get("/internal/{job_id}/source", include_in_schema=False)
    def source(job_id: JobID, lease: Lease, name=Depends(worker)):
        with q.db() as db:
            q.leased(db, name, job_id, lease)
        return FileResponse(q.files / (job_id + ".src"), media_type="application/octet-stream")

    @app.post("/internal/{job_id}/renew", include_in_schema=False)
    def renew(job_id: JobID, lease: Lease, name=Depends(worker)):
        stop_requested = q.renew(name, job_id, lease)
        return {"ok": True, "stop_partial": stop_requested}

    @app.post("/internal/{job_id}/fail", include_in_schema=False)
    def fail(
        job_id: JobID,
        lease: Lease,
        code: Literal["timeout", "transfer", "render", "large"],
        report: Annotated[FailReport | None, Body()] = None,
        name=Depends(worker),
    ):
        summary = _scrub_tokens(report.summary).strip() if report and report.summary else ""
        log_text = _scrub_tokens(report.log) if report and report.log else ""
        q.finish(name, job_id, lease, error=summary or errors[code], log=log_text)
        return {"ok": True}

    @app.put("/internal/{job_id}/result", include_in_schema=False)
    async def finish(
        request: Request,
        job_id: JobID,
        lease: Lease,
        note: str = Query(default="", max_length=300),
        name=Depends(worker),
    ):
        with q.db() as db:
            q.leased(db, name, job_id, lease)
        async with upload(request, q, MAX_OUTPUT_BYTES, incoming=False) as part:
            if lan:
                lan_worker(request)
            else:
                worker(request, await bearer(request))
            q.finish(name, job_id, lease, part=part, note=_scrub_tokens(note))
        return {"ok": True}

    return app
