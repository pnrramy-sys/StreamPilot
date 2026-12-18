import os, re, secrets, asyncio, logging, shutil
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from jose import jwt, JWTError
from sqlalchemy import create_engine, String, Text, DateTime, Integer, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.exc import SQLAlchemyError

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("streampilot")

DATABASE_URL = os.environ["DATABASE_URL"]
SECRET_KEY = os.environ["SECRET_KEY"]
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "/app/data/uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "2048"))
engine = create_engine(DATABASE_URL, pool_pre_ping=True)
Session = sessionmaker(bind=engine, expire_on_commit=False)

class Base(DeclarativeBase): pass

class Source(Base):
    __tablename__ = "sources"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    url: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20), default="url")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Stream(Base):
    __tablename__ = "streams"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    source_id: Mapped[int] = mapped_column(Integer)
    rtmp_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    srt_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="stopped")
    pid: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    log_text: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

Base.metadata.create_all(engine)

# A fresh container cannot safely reattach to old OS process handles.
with Session() as db:
    db.query(Stream).filter(Stream.status == "running").update(
        {Stream.status: "interrupted", Stream.pid: None, Stream.last_error: "Application restarted; start the stream again."}
    )
    db.commit()

app = FastAPI(title="StreamPilot API", version="1.0.0")
processes: dict[int, asyncio.subprocess.Process] = {}
log_buffers: dict[int, list[str]] = {}

def token_for(username: str) -> str:
    return jwt.encode({"sub": username, "exp": datetime.now(timezone.utc) + timedelta(hours=12)}, SECRET_KEY, algorithm="HS256")

def require_user(authorization: Optional[str] = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Authentication required")
    try:
        payload = jwt.decode(authorization[7:], SECRET_KEY, algorithms=["HS256"])
        if payload.get("sub") != "admin": raise ValueError()
    except (JWTError, ValueError):
        raise HTTPException(401, "Invalid or expired token")
    return "admin"

class LoginIn(BaseModel):
    username: str
    password: str

class SourceIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    url: str = Field(min_length=8, max_length=4000)
    kind: str = "youtube"

    @field_validator("url")
    @classmethod
    def valid_url(cls, v):
        p = urlparse(v)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise ValueError("Only http/https URLs are supported")
        return v

class StreamIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    source_id: int
    rtmp_url: Optional[str] = None
    srt_url: Optional[str] = None

    @field_validator("rtmp_url")
    @classmethod
    def valid_rtmp(cls, v):
        if v and not v.startswith(("rtmp://", "rtmps://")): raise ValueError("RTMP destination must start with rtmp:// or rtmps://")
        return v

    @field_validator("srt_url")
    @classmethod
    def valid_srt(cls, v):
        if v and not v.startswith("srt://"): raise ValueError("SRT destination must start with srt://")
        return v

def source_dict(s):
    return {"id": s.id, "name": s.name, "url": s.url, "kind": s.kind, "created_at": s.created_at.isoformat()}

def stream_dict(s):
    return {"id": s.id, "name": s.name, "source_id": s.source_id, "rtmp_url": mask_secret(s.rtmp_url), "srt_url": mask_secret(s.srt_url),
            "has_rtmp": bool(s.rtmp_url), "has_srt": bool(s.srt_url), "status": s.status, "pid": s.pid,
            "last_error": s.last_error, "started_at": s.started_at.isoformat() if s.started_at else None}

def mask_secret(url):
    if not url: return None
    # Keep protocol/host visible but hide path/query, which often contain stream keys.
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}/••••••"

def append_log(stream_id, line):
    buf = log_buffers.setdefault(stream_id, [])
    buf.append(line.rstrip()[:1500])
    del buf[:-250]
    with Session() as db:
        s = db.get(Stream, stream_id)
        if s:
            s.log_text = "\n".join(buf[-100:])
            db.commit()

async def resolve_source(source: Source):
    if source.kind == "upload":
        path = (UPLOAD_DIR / source.url).resolve()
        if UPLOAD_DIR.resolve() not in path.parents or not path.is_file():
            raise RuntimeError("Uploaded media file is missing")
        return str(path)
    if source.kind == "youtube":
        # Extract an accessible media URL without downloading the video file.
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
                "format": "best[ext=mp4]/best", "socket_timeout": 20}
        loop = asyncio.get_running_loop()
        def extract():
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(source.url, download=False)
                if not info or not info.get("url"):
                    raise RuntimeError("No single combined media URL found. Use an authorized direct URL or upload a compatible file.")
                return info["url"]
        return await loop.run_in_executor(None, extract)
    return source.url

async def pump_logs(stream_id, proc):
    while True:
        line = await proc.stderr.readline()
        if not line: break
        append_log(stream_id, line.decode("utf-8", "replace"))
    code = await proc.wait()
    processes.pop(stream_id, None)
    with Session() as db:
        s = db.get(Stream, stream_id)
        if s:
            s.pid = None
            s.status = "stopped" if code == 0 else "error"
            if code != 0:
                s.last_error = f"FFmpeg exited with code {code}. See logs."
            db.commit()
    append_log(stream_id, f"[StreamPilot] FFmpeg exited with code {code}")

async def launch_stream(stream_id: int):
    with Session() as db:
        s = db.get(Stream, stream_id)
        if not s: raise HTTPException(404, "Stream not found")
        if s.status == "running": raise HTTPException(409, "Stream is already running")
        source = db.get(Source, s.source_id)
        if not source: raise HTTPException(404, "Source not found")
        snapshot = {"rtmp": s.rtmp_url, "srt": s.srt_url}
    if not snapshot["rtmp"] and not snapshot["srt"]:
        raise HTTPException(400, "Configure at least one output")
    media_url = await resolve_source(source)
    # One FFmpeg process with independent output mappings. No re-encoding.
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info", "-stream_loop", "-1",
           "-re", "-i", media_url, "-map", "0:v?", "-map", "0:a?", "-c", "copy"]
    if snapshot["rtmp"]:
        cmd += ["-f", "flv", snapshot["rtmp"]]
    if snapshot["srt"]:
        cmd += ["-map", "0:v?", "-map", "0:a?", "-c", "copy", "-f", "mpegts", snapshot["srt"]]
    append_log(stream_id, "[StreamPilot] Starting FFmpeg (stream copy; no transcoding).")
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    processes[stream_id] = proc
    with Session() as db:
        s = db.get(Stream, stream_id)
        s.status, s.pid, s.last_error = "running", proc.pid, None
        s.started_at = datetime.now(timezone.utc)
        db.commit()
    asyncio.create_task(pump_logs(stream_id, proc))

@app.get("/api/health")
def health():
    return {"status": "ok", "service": "StreamPilot"}

@app.post("/api/login")
def login(data: LoginIn):
    if not (secrets.compare_digest(data.username, "admin") and secrets.compare_digest(data.password, ADMIN_PASSWORD)):
        raise HTTPException(401, "Incorrect username or password")
    return {"access_token": token_for("admin"), "token_type": "bearer"}

@app.get("/api/sources")
def list_sources(user=Depends(require_user)):
    with Session() as db: return [source_dict(s) for s in db.scalars(select(Source).order_by(Source.id.desc())).all()]

@app.post("/api/sources")
def add_source(data: SourceIn, user=Depends(require_user)):
    if data.kind not in ("youtube", "url"): raise HTTPException(400, "Unsupported source type")
    with Session() as db:
        s = Source(name=data.name, url=data.url, kind=data.kind)
        db.add(s); db.commit(); db.refresh(s)
        return source_dict(s)

@app.post("/api/sources/upload")
async def upload_source(name: str, file: UploadFile = File(...), user=Depends(require_user)):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".mp4", ".mkv", ".mov", ".webm", ".ts", ".m4v"):
        raise HTTPException(400, "Unsupported media extension")
    dest_name = f"{secrets.token_hex(16)}{suffix}"
    dest = UPLOAD_DIR / dest_name
    size = 0
    try:
        with dest.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_MB * 1024 * 1024: raise HTTPException(413, "Upload exceeds configured size limit")
                out.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True); raise
    with Session() as db:
        s = Source(name=name[:160], url=dest_name, kind="upload")
        db.add(s); db.commit(); db.refresh(s)
        return source_dict(s)

@app.delete("/api/sources/{source_id}")
def delete_source(source_id: int, user=Depends(require_user)):
    with Session() as db:
        s = db.get(Source, source_id)
        if not s: raise HTTPException(404, "Source not found")
        if db.query(Stream).filter(Stream.source_id == source_id, Stream.status == "running").first():
            raise HTTPException(409, "Stop streams using this source first")
        if s.kind == "upload": (UPLOAD_DIR / s.url).unlink(missing_ok=True)
        db.delete(s); db.commit()
        return {"ok": True}

@app.get("/api/streams")
def list_streams(user=Depends(require_user)):
    with Session() as db: return [stream_dict(s) for s in db.scalars(select(Stream).order_by(Stream.id.desc())).all()]

@app.post("/api/streams")
async def create_stream(data: StreamIn, user=Depends(require_user)):
    if not data.rtmp_url and not data.srt_url: raise HTTPException(400, "Add an RTMP or SRT destination")
    with Session() as db:
        if not db.get(Source, data.source_id): raise HTTPException(404, "Source not found")
        s = Stream(name=data.name, source_id=data.source_id, rtmp_url=data.rtmp_url, srt_url=data.srt_url)
        db.add(s); db.commit(); db.refresh(s)
        sid = s.id
    try:
        await launch_stream(sid)
    except Exception as e:
        with Session() as db:
            s = db.get(Stream, sid); s.status = "error"; s.last_error = str(e)[:1000]; db.commit()
        raise HTTPException(400, str(e))
    with Session() as db: return stream_dict(db.get(Stream, sid))

@app.post("/api/streams/{stream_id}/start")
async def start_existing_stream(stream_id: int, user=Depends(require_user)):
    try:
        await launch_stream(stream_id)
    except HTTPException:
        raise
    except Exception as e:
        with Session() as db:
            s = db.get(Stream, stream_id)
            if s:
                s.status, s.last_error = "error", str(e)[:1000]
                db.commit()
        raise HTTPException(400, str(e))
    with Session() as db:
        return stream_dict(db.get(Stream, stream_id))

@app.post("/api/streams/{stream_id}/stop")
async def stop_stream(stream_id: int, user=Depends(require_user)):
    proc = processes.get(stream_id)
    if proc and proc.returncode is None:
        proc.terminate()
        try: await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError: proc.kill(); await proc.wait()
    with Session() as db:
        s = db.get(Stream, stream_id)
        if not s: raise HTTPException(404, "Stream not found")
        s.status, s.pid = "stopped", None; db.commit()
        return stream_dict(s)

@app.delete("/api/streams/{stream_id}")
async def delete_stream(stream_id: int, user=Depends(require_user)):
    if stream_id in processes: await stop_stream(stream_id, user)
    with Session() as db:
        s = db.get(Stream, stream_id)
        if not s: raise HTTPException(404, "Stream not found")
        db.delete(s); db.commit()
        return {"ok": True}

@app.get("/api/streams/{stream_id}/logs")
def stream_logs(stream_id: int, user=Depends(require_user)):
    with Session() as db:
        s = db.get(Stream, stream_id)
        if not s: raise HTTPException(404, "Stream not found")
        return {"logs": s.log_text or ""}

app.mount("/assets", StaticFiles(directory="/app/frontend"), name="assets")

@app.get("/")
def index():
    return FileResponse("/app/frontend/index.html")
