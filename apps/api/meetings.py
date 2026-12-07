from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import Session

# MOSS 对低电平噪声块可能吐整段「时间戳+说话人标签流」（[0.12][S02][0.14]…几百组，无正文），
# 或只剩头部标签（"[0.00][S01][0.50]"）。逐条与兜底两处都要拦，别当字幕下发。
_TAG_ONLY_RE = re.compile(r"^(?:\[[^\]\[]*\]\s*)+$")

router = APIRouter()

MEETING_FORMATS = {".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".webm": "audio", ".mp4": "video", ".mov": "video"}


class CreateMeetingRequest(BaseModel):
    title: str | None = None
    mode: str = Field(pattern="^(live|recording)$")
    language: str = "zh"
    audio_source: str = Field(default="mic", pattern="^(mic|system|both)$")
    # 转录热词（逗号/顿号分隔）：ASR 层识别加权，仅本次会议的转录生效（纪要用 business_context）。
    hotwords: str | None = Field(default=None, max_length=500)


def normalize_hotwords(value: str | None) -> str | None:
    """热词清洗：中英文分隔符归一为逗号，去空段与首尾空白。"""
    if not value:
        return None
    parts = [part.strip() for part in re.split(r"[,，、;；\n\r]+", value)]
    words = [part for part in parts if part]
    return ",".join(words)[:500] or None


class CreateApiKeyRequest(BaseModel):
    name: str | None = None


class SummaryMeetingRequest(BaseModel):
    template_id: str | None = None
    business_context: str | None = None


class RenameMeetingRequest(BaseModel):
    title: str = Field(min_length=1, max_length=500)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hash_api_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def mask_key(prefix: str) -> str:
    return f"{prefix}****"


def _origin_host(value: str | None) -> str:
    if not value:
        return ""
    parsed = urlparse(value)
    return (parsed.hostname or "").lower()


def is_local_browser(request: Any) -> bool:
    headers = getattr(request, "headers", None)
    getter = getattr(headers, "get", None)
    origin = _origin_host(getter("origin") if getter else None)
    referer = _origin_host(getter("referer") if getter else None)
    url = getattr(request, "url", None)
    host = (getattr(url, "hostname", None) or "").lower()
    allowed = {"localhost", "127.0.0.1", host}
    return origin in allowed or referer in allowed


def extract_api_key(authorization: str | None, x_api_key: str | None, query_key: str | None = None) -> str:
    if x_api_key:
        return x_api_key.strip()
    if query_key:
        return query_key.strip()
    if authorization:
        scheme, _, remainder = authorization.partition(" ")
        if scheme.lower() == "bearer" and remainder:
            return remainder.strip()
        return authorization.strip()
    return ""


def require_meeting_key(
    request: Request,
    session: Session,
    raw_key: str,
) -> Any | None:
    from .main import ApiKey, User

    keys = list(session.scalars(select(ApiKey).where(ApiKey.revoked.is_(False))).all())
    if raw_key:
        hashed = hash_api_key(raw_key)
        match = next((item for item in keys if item.hashed == hashed), None)
        if not match:
            raise HTTPException(401, "API Key 无效")
        match.last_used_at = _now()
        session.commit()
        return match
    # 过渡期放行：系统既没有任何 API Key、也没有任何用户（全新库首次启动）。
    if not keys and session.scalar(select(User.id).limit(1)) is None:
        return None
    # 本地开发放行：必须显式设置 AUTH_LOCAL_BYPASS=1（服务器不设即关）。
    if os.getenv("AUTH_LOCAL_BYPASS") == "1" and is_local_browser(request):
        return None
    raise HTTPException(401, "请提供 API Key 或登录（Authorization: Bearer 或 X-API-Key）")


def get_meeting_or_404(session: Session, meeting_id: str):
    from .main import Meeting

    meeting = session.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(404, "会议不存在")
    return meeting


def ensure_meeting_video(session: Session, meeting) -> Any:
    from .main import MediaVariant, VideoAsset

    if meeting.video_asset_id:
        video = session.get(VideoAsset, meeting.video_asset_id)
        if video:
            return video
    video = VideoAsset(
        source_url=f"meeting://{meeting.id}",
        normalized_url=f"meeting://{meeting.id}",
        platform="meeting",
        source_platform="meeting",
        platform_video_id=meeting.id,
        title=meeting.title,
        author="会议纪要",
        parse_status="uploaded",
        last_processed_at=_now(),
        user_id=meeting.user_id,
    )
    session.add(video)
    session.flush()
    session.add(MediaVariant(
        video_asset_id=video.id,
        format="webm",
        quality="会议录音",
        media_type="audio",
        download_status="available",
    ))
    meeting.video_asset_id = video.id
    session.commit()
    session.refresh(video)
    return video


def meeting_dict(session: Session, meeting) -> dict[str, Any]:
    from .main import ProcessingJob, Summary, Transcript, _latest_transcript, _video_detail, job_dict, summary_dict

    video = None
    if meeting.video_asset_id:
        from .main import VideoAsset
        video = session.get(VideoAsset, meeting.video_asset_id)
    transcript = _latest_transcript(session, meeting.video_asset_id) if meeting.video_asset_id else None
    summary = None
    job = None
    if meeting.video_asset_id:
        summary = session.scalars(
            select(Summary).where(Summary.video_asset_id == meeting.video_asset_id).order_by(Summary.created_at.desc())
        ).first()
        job = session.scalars(
            select(ProcessingJob).where(ProcessingJob.video_asset_id == meeting.video_asset_id).order_by(ProcessingJob.created_at.desc())
        ).first()
    live_segments = list(meeting.live_segments_json or [])
    transcript_payload = None
    # 旧终稿在重新转录、纪要失败或取消时仍然可用，不应随会议状态被隐藏。
    if transcript and transcript.text.strip():
        transcript_payload = {
            "id": transcript.id,
            "model": transcript.model,
            "language": transcript.language,
            "text": transcript.text,
            "segments": transcript.segments_json,
            "created_at": transcript.created_at.isoformat(),
        }
    elif live_segments:
        text = "\n".join(str(item.get("text") or "") for item in live_segments).strip()
        transcript_payload = {
            "id": None,
            "model": "MOSS-live",
            "language": meeting.language,
            "text": text,
            "segments": live_segments,
            "created_at": meeting.updated_at.isoformat() if meeting.updated_at else None,
        }
    return {
        "id": meeting.id,
        "title": meeting.title,
        "mode": meeting.mode,
        "status": meeting.status,
        # 来源标记：api_key_id 非空即 agent（MCP ASR 中间层）发起
        "source": "agent" if meeting.api_key_id else "web",
        "language": meeting.language,
        "audio_source": meeting.audio_source,
        "hotwords": meeting.hotwords,
        "video_id": meeting.video_asset_id,
        "error_message": meeting.error_message,
        "live_segments": live_segments,
        "transcript": transcript_payload,
        "summary": summary_dict(summary) if summary else None,
        "job": job_dict(job) if job else None,
        "video": _video_detail(video, session) if video else None,
        "created_at": meeting.created_at.isoformat(),
        "updated_at": meeting.updated_at.isoformat() if meeting.updated_at else meeting.created_at.isoformat(),
        "ws_url": f"/api/v1/meetings/{meeting.id}/live",
    }


def require_moss_ready() -> dict[str, Any]:
    from .main import ensure_asr_available

    # 按后端选择探测：vLLM 转录池（无推理锁）或本机 MOSS（含僵尸锁回收：
    # 本平台已失败/已取消的任务若还在 MOSS 侧占着推理锁，直接取消抢回）。
    return ensure_asr_available()


def start_final_transcribe(session: Session, meeting) -> Any:
    from .main import _create_media_job, _has_active_job

    video = ensure_meeting_video(session, meeting)
    if _has_active_job(session, video.id, "transcribe"):
        raise HTTPException(409, "终稿转录正在进行中")
    job = _create_media_job(session, video, "transcribe", "会议终稿转录已创建")
    meeting.status = "processing"
    meeting.error_message = None
    meeting.updated_at = _now()
    session.commit()
    threading_start_final(meeting.id, job.id, meeting.language, meeting.hotwords)
    return job


def threading_start_final(meeting_id: str, job_id: str, language: str, hotwords: str | None = None) -> None:
    import threading

    from .main import Meeting, ProcessingJob, SessionLocal, execute_transcribe_job

    def worker() -> None:
        execute_transcribe_job(job_id, language, hotwords)
        with SessionLocal() as session:
            meeting = session.get(Meeting, meeting_id)
            job = session.get(ProcessingJob, job_id)
            if not meeting or not job:
                return
            if job.status == "completed":
                meeting.status = "ready"
                meeting.error_message = None
            elif job.status == "failed":
                meeting.status = "failed"
                meeting.error_message = job.error_message
            meeting.updated_at = _now()
            session.commit()

    threading.Thread(target=worker, daemon=True, name=f"meeting-final-{meeting_id[:8]}").start()


def finalize_live_meeting(session: Session, meeting) -> None:
    """live 会议没有落盘音频时，用已收的 live_segments 直接归档为 ready。

    用于 /stop、启动对账与僵尸清扫，避免会议永久停留在 processing。
    """
    from .main import _complete_job, _create_media_job, _save_transcript

    segments = [item for item in (meeting.live_segments_json or []) if str(item.get("text") or "").strip()]
    if not segments:
        meeting.status = "failed"
        meeting.error_message = "实时会议没有可归档的片段"
        meeting.updated_at = _now()
        session.commit()
        return
    video = ensure_meeting_video(session, meeting)
    job = _create_media_job(session, video, "transcribe", "实时会议片段已归档")
    text = "\n".join(str(item.get("text") or "") for item in segments).strip()
    _save_transcript(
        session,
        job,
        {"text": text, "segments": segments, "model": "MOSS-live", "audio_seconds": None},
        meeting.language,
    )
    _complete_job(session, job, "实时片段已归档")
    meeting.status = "ready"
    meeting.error_message = None
    meeting.updated_at = _now()
    session.commit()


def start_summary(session: Session, meeting, template_id: str | None, business_context: str | None = None) -> Any:
    from .main import _create_media_job, _has_active_job, _latest_transcript, _summary_ready, current_transcription, execute_summary_job

    settings = current_transcription()
    if not _summary_ready(settings):
        raise HTTPException(400, "总结模型未配置")
    if meeting.status != "ready":
        raise HTTPException(409, "请等待终稿转录完成后再总结")
    if not meeting.video_asset_id or not _latest_transcript(session, meeting.video_asset_id):
        raise HTTPException(409, "还没有转录结果，请先完成转录")
    video = ensure_meeting_video(session, meeting)
    if _has_active_job(session, video.id, "summarize"):
        raise HTTPException(409, "会议纪要正在生成中")
    job = _create_media_job(session, video, "summarize", "根据会议转录生成纪要")
    meeting.status = "summarizing"
    meeting.error_message = None
    meeting.updated_at = _now()
    session.commit()

    import threading

    from .main import Meeting, ProcessingJob, SessionLocal

    def worker() -> None:
        execute_summary_job(job.id, template_id, meeting.language, True, business_context)
        with SessionLocal() as session_inner:
            current = session_inner.get(Meeting, meeting.id)
            stored = session_inner.get(ProcessingJob, job.id)
            if not current or not stored:
                return
            if stored.status == "completed":
                current.status = "ready"
                current.error_message = None
            elif stored.status == "failed":
                # 纪要失败不影响已经完成的终稿，保留 ready 才能直接重试总结。
                current.status = "ready"
                current.error_message = stored.error_message
            elif stored.status == "cancelled":
                current.status = "ready"
                current.error_message = "纪要生成已取消"
            current.updated_at = _now()
            session_inner.commit()

    threading.Thread(target=worker, daemon=True, name=f"meeting-summary-{meeting.id[:8]}").start()
    return job


class MossBusy(RuntimeError):
    """MOSS 推理锁被长任务占住，未能及时返回结果。可退避重试。"""

    def __init__(self, retry_after: float = 2.0):
        self.retry_after = retry_after
        super().__init__("moss busy")


def moss_sync(pcm16: str, sample_rate: int, language: str, offset_ms: float, hotwords: str | None = None) -> dict[str, Any]:
    from .main import moss_service_url

    url = moss_service_url()
    # 实时块不该等太久：MOSS 侧抢不到锁会在 ~3s 内回 503 busy，60s 作为真实推理的上限足够。
    timeout = float(os.getenv("MOSS_SYNC_TIMEOUT", "60"))
    with httpx.Client(timeout=timeout) as client:
        response = client.post(
            f"{url}/v1/transcriptions/sync",
            json={
                "pcm16": pcm16,
                "sample_rate": sample_rate,
                "language": language,
                "offset_ms": offset_ms,
                **({"hotwords": hotwords} if hotwords else {}),
            },
        )
    if response.status_code == 503:
        try:
            payload = response.json()
        except Exception:
            payload = {}
        if isinstance(payload, dict) and payload.get("busy"):
            raise MossBusy(float(payload.get("retry_after") or 2.0))
    if response.status_code >= 400:
        detail = response.text
        try:
            detail = response.json().get("detail") or detail
        except Exception:
            pass
        raise RuntimeError(str(detail))
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


_live_locks: dict[str, threading.Lock] = {}
_live_locks_guard = threading.Lock()


def _live_lock(meeting_id: str) -> threading.Lock:
    with _live_locks_guard:
        return _live_locks.setdefault(meeting_id, threading.Lock())


def append_live_segments(meeting_id: str, segments: list[dict[str, Any]]) -> None:
    from .main import Meeting, SessionLocal

    if not segments:
        return
    # 同一会议串行写入，避免「读-改-写」在并发下丢片段。
    with _live_lock(meeting_id):
        with SessionLocal() as session:
            meeting = session.get(Meeting, meeting_id)
            if not meeting:
                return
            current = list(meeting.live_segments_json or [])
            current.extend(segments)
            meeting.live_segments_json = current
            meeting.updated_at = _now()
            session.commit()


def touch_meeting(meeting_id: str) -> None:
    """仅刷新 updated_at，用于 WS 心跳，避免长时间静默的会议被僵尸清扫误判。"""
    from .main import Meeting, SessionLocal

    with SessionLocal() as session:
        meeting = session.get(Meeting, meeting_id)
        if meeting:
            meeting.updated_at = _now()
            session.commit()


def get_db():
    from .main import SessionLocal
    with SessionLocal() as session:
        yield session


def meeting_auth(
    request: Request,
    session: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    token: str | None = Query(default=None),
):
    """双通道认证：先 JWT（Bearer header 或 ?token=），再 ApiKey，最后过渡期放行。

    返回 (kind, principal)：('user', User) / ('api_key', ApiKey) / ('anon', None)。
    """
    from .auth import resolve_principal

    if not authorization and token:
        authorization = f"Bearer {token}"
    return resolve_principal(request, session, authorization, x_api_key)


def _principal_user(session: Session, kind: str, principal: Any) -> Any | None:
    """把认证结果折算成用户：api_key 取其归属者；anon（过渡期）返回 None 表示不限。"""
    if kind == "user":
        return principal
    if kind == "api_key" and getattr(principal, "user_id", None):
        from .main import User

        return session.get(User, principal.user_id)
    return None


def _owner_label(owner: Any) -> str | None:
    """归属人显示名：优先昵称，回退登录名。"""
    return (owner.display_name or owner.username) if owner is not None else None


def _meeting_scope(session: Session, auth: tuple[str, Any]) -> list:
    """会议数据隔离：admin 全见；普通用户（含 API Key 归属者）只看自己；anon 过渡期全见。"""
    from .main import Meeting

    user = _principal_user(session, *auth)
    if user is None or user.role == "admin":
        return []
    return [Meeting.user_id == user.id]


def get_owned_meeting(session: Session, auth: tuple[str, Any], meeting_id: str):
    """取会议并校验归属；不存在或越权一律 404（不暴露存在性）。"""
    from .main import Meeting

    meeting = session.get(Meeting, meeting_id)
    user = _principal_user(session, *auth)
    if meeting is None or (user is not None and user.role != "admin" and meeting.user_id != user.id):
        raise HTTPException(404, "会议不存在")
    return meeting


def get_readable_meeting(session: Session, auth: tuple[str, Any], meeting_id: str):
    """读权限：归属者/admin 可见；Agent 来源会议对所有登录用户只读可见
    （其 user_id 是 API Key 服务账号，按归属过滤会挡住真实使用者）。
    写操作仍走 get_owned_meeting，越权改/删/重试依旧 404。"""
    from .main import Meeting

    meeting = session.get(Meeting, meeting_id)
    if meeting is None:
        raise HTTPException(404, "会议不存在")
    user = _principal_user(session, *auth)
    if user is None or user.role == "admin" or meeting.user_id == user.id or meeting.api_key_id:
        return meeting
    raise HTTPException(404, "会议不存在")


@router.post("/api/v1/meetings")
def create_meeting(payload: CreateMeetingRequest, request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    from .main import Meeting

    language = payload.language or "zh"
    if language not in {"zh", "auto", "en"}:
        raise HTTPException(400, "不支持的转录语言")
    # 标题面向用户，用本地时间；_now() 是 UTC，直接格式化会差时区（曾显示 01:49 实为 09:49）
    stamp = _now().astimezone().strftime("会议 %Y-%m-%d %H:%M")
    owner = _principal_user(session, *auth)
    meeting = Meeting(
        title=(payload.title or "").strip() or stamp,
        mode=payload.mode,
        language=language,
        audio_source=payload.audio_source,
        status="created",
        live_segments_json=[],
        hotwords=normalize_hotwords(payload.hotwords),
        user_id=owner.id if owner else None,
    )
    session.add(meeting)
    session.flush()
    ensure_meeting_video(session, meeting)
    session.refresh(meeting)
    return meeting_dict(session, meeting)


@router.get("/api/v1/meetings")
def list_meetings(
    request: Request,
    q: str = "",
    source: str = "all",
    user_id: str = "",
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    from .main import Meeting, Summary, Transcript, User, VideoAsset, _latest_transcript

    source = (source or "all").strip().lower()
    if source not in {"all", "web", "agent"}:
        raise HTTPException(400, "source 仅支持 all / web / agent")
    owner_filter = (user_id or "").strip()
    scope = _meeting_scope(session, auth)
    if source == "agent":
        # Agent 来源会议（MCP/REST 转写）的 user_id 是 API Key 归属的服务账号，
        # 按归属过滤会让真实使用者永远看不见；「Agent 平台」子页对所有登录用户只读共享。
        user = _principal_user(session, *auth)
        if user is not None and user.role != "admin":
            scope = []
        scope = [*scope, Meeting.api_key_id.is_not(None)]
    elif source == "web":
        scope = [*scope, Meeting.api_key_id.is_(None)]
    # 按用户筛选仅对 admin（或 anon 过渡期）生效；普通用户始终只看自己。
    if owner_filter:
        user = _principal_user(session, *auth)
        if user is None or user.role == "admin":
            scope = [*scope, Meeting.user_id == owner_filter]
    # 检索：标题 / 转录正文 / 纪要正文（含实时分段），任一命中即返回。
    keyword = (q or "").strip()
    if keyword:
        like = f"%{keyword}%"
        transcript_hit = select(Transcript.video_asset_id).where(Transcript.text.ilike(like))
        summary_hit = select(Summary.video_asset_id).where(Summary.content_markdown.ilike(like))
        scope = [
            *scope,
            or_(
                Meeting.title.ilike(like),
                Meeting.video_asset_id.in_(transcript_hit),
                Meeting.video_asset_id.in_(summary_hit),
                cast(Meeting.live_segments_json, String).ilike(like),
            ),
        ]
    meetings = session.scalars(select(Meeting).where(*scope).order_by(Meeting.updated_at.desc())).all()
    # 归属人名字：admin 视角列表与用户筛选需要，一次批量取避免逐行回查。
    owner_ids = {meeting.user_id for meeting in meetings if meeting.user_id}
    owners: dict[str, Any] = {}
    if owner_ids:
        for row in session.scalars(select(User).where(User.id.in_(owner_ids))):
            owners[row.id] = row
    items: list[dict[str, Any]] = []
    for meeting in meetings:
        video = session.get(VideoAsset, meeting.video_asset_id) if meeting.video_asset_id else None
        transcript = _latest_transcript(session, meeting.video_asset_id) if meeting.video_asset_id else None
        summary = None
        if meeting.video_asset_id:
            summary = session.scalars(
                select(Summary).where(Summary.video_asset_id == meeting.video_asset_id).order_by(Summary.created_at.desc()).limit(1)
            ).first()
        has_summary = summary is not None
        live_segments = list(meeting.live_segments_json or [])
        has_transcript = bool((transcript and transcript.text and transcript.text.strip()) or live_segments)
        duration = None
        if video is not None and video.duration_seconds:
            duration = video.duration_seconds
        elif transcript is not None and transcript.duration_seconds:
            duration = transcript.duration_seconds
        # 悬停预览摘录：转录优先终稿正文，缺失时用实时分段拼接；纪要取最新一篇开头。
        transcript_text = (transcript.text or "").strip() if transcript is not None else ""
        if not transcript_text and live_segments:
            transcript_text = " ".join(str(seg.get("text") or "").strip() for seg in live_segments).strip()
        summary_text = (summary.content_markdown or "").strip() if summary is not None else ""
        items.append(
            {
                "id": meeting.id,
                "title": meeting.title,
                "status": meeting.status,
                "mode": meeting.mode,
                "language": meeting.language,
                # 来源标记：api_key_id 非空即 agent（MCP ASR 中间层）发起
                "source": "agent" if meeting.api_key_id else "web",
                # 归属人：admin 历史页按用户筛选/展示用
                "user_id": meeting.user_id,
                "user_name": _owner_label(owners.get(meeting.user_id or "")),
                # 会议的结果面板（转录+纪要工作室）直接读 video asset，列表带上 id 免得逐个回查。
                "video_id": meeting.video_asset_id,
                "duration_seconds": duration,
                "has_transcript": has_transcript,
                "has_summary": has_summary,
                "transcript_preview": transcript_text[:160] or None,
                "summary_preview": summary_text[:160] or None,
                "error_message": meeting.error_message,
                "created_at": meeting.created_at.isoformat(),
                "updated_at": meeting.updated_at.isoformat(),
            }
        )
    return items


@router.get("/api/v1/meetings/{meeting_id}")
def get_meeting(meeting_id: str, request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    meeting = get_readable_meeting(session, auth, meeting_id)
    payload = meeting_dict(session, meeting)
    # 面板据此隐藏重命名/重试/生成纪要：Agent 来源的会议对非归属者只读。
    user = _principal_user(session, *auth)
    payload["editable"] = user is None or user.role == "admin" or meeting.user_id == user.id
    return payload


@router.patch("/api/v1/meetings/{meeting_id}")
def rename_meeting(meeting_id: str, payload: RenameMeetingRequest, request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    from .main import VideoAsset

    meeting = get_owned_meeting(session, auth, meeting_id)
    title = payload.title.strip()
    if not title:
        raise HTTPException(400, "会议名称不能为空")
    meeting.title = title
    meeting.updated_at = _now()
    # 关联的视频资产同步改名：历史任务列表/文件弹窗/纪要落盘标题保持一致。
    if meeting.video_asset_id:
        video = session.get(VideoAsset, meeting.video_asset_id)
        if video is not None:
            video.title = title
    session.commit()
    return meeting_dict(session, meeting)


@router.post("/api/v1/meetings/{meeting_id}/audio")
async def upload_meeting_audio(
    meeting_id: str,
    request: Request,
    file: UploadFile = File(...),
    transcribe: bool = Query(True),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    from .main import MEETING_DIR, MediaVariant, _uploaded_media_info, job_dict

    meeting = get_owned_meeting(session, auth, meeting_id)
    original_name = Path((file.filename or "recording.webm").replace("\\", "/")).name
    extension = Path(original_name).suffix.lower() or ".webm"
    media_type = MEETING_FORMATS.get(extension)
    if not media_type:
        raise HTTPException(400, "仅支持 MP3、WAV、M4A、MP4、WebM 和 MOV 文件")
    folder = MEETING_DIR / meeting.id
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"audio{extension}"
    temp_dest = folder / f".upload-{secrets.token_hex(6)}.part"
    size = 0
    try:
        with temp_dest.open("wb") as target:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 500 * 1024 * 1024:
                    raise HTTPException(413, "单个文件不能超过 500MB")
                target.write(chunk)
    except Exception:
        temp_dest.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    if size == 0:
        temp_dest.unlink(missing_ok=True)
        raise HTTPException(400, "不能上传空文件")
    previous_path = Path(meeting.audio_path) if meeting.audio_path else None
    os.replace(temp_dest, dest)
    if previous_path and previous_path != dest:
        previous_path.unlink(missing_ok=True)
    duration = _uploaded_media_info(dest, media_type)
    video = ensure_meeting_video(session, meeting)
    video.title = meeting.title
    video.duration_seconds = duration
    video.parse_status = "uploaded"
    video.last_processed_at = _now()
    variant = session.scalars(select(MediaVariant).where(MediaVariant.video_asset_id == video.id)).first()
    if variant is None:
        variant = MediaVariant(video_asset_id=video.id, download_status="downloaded")
        session.add(variant)
    variant.format = extension[1:]
    variant.quality = "会议录音"
    variant.media_type = media_type
    variant.local_path = str(dest)
    variant.file_size = size
    variant.download_status = "downloaded"
    meeting.audio_path = str(dest)
    meeting.updated_at = _now()
    if not transcribe:
        # 停止/转录解耦：只落盘不转录时进入 recorded 态。
        # 不改的话状态停在 ws 断开时写的 processing，历史列表会永远显示「转录中」。
        meeting.status = "recorded"
    session.commit()
    job = None
    if transcribe:
        require_moss_ready()
        job = start_final_transcribe(session, meeting)
    session.refresh(meeting)
    payload = meeting_dict(session, meeting)
    if job:
        payload["job"] = job_dict(job)
    return payload


@router.post("/api/v1/meetings/{meeting_id}/stop")
def stop_meeting(meeting_id: str, request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    meeting = get_owned_meeting(session, auth, meeting_id)
    if meeting.status == "ready":
        return meeting_dict(session, meeting)
    if meeting.audio_path and Path(meeting.audio_path).exists():
        require_moss_ready()
        start_final_transcribe(session, meeting)
    else:
        # 没有落盘音频（例如实时会议中途放弃上传）：用已收片段归档，避免永久停在 processing。
        finalize_live_meeting(session, meeting)
    session.refresh(meeting)
    return meeting_dict(session, meeting)


@router.post("/api/v1/meetings/{meeting_id}/retry-transcribe")
def retry_transcribe(meeting_id: str, request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    """重跑终稿转录：供任务失败/中断后由前端重试，不必重录。"""
    from .main import MediaVariant, _has_active_job, job_dict

    meeting = get_owned_meeting(session, auth, meeting_id)
    if _has_active_job(session, meeting.video_asset_id):
        raise HTTPException(409, "终稿转录正在进行中")
    has_audio = bool(meeting.audio_path and Path(meeting.audio_path).exists())
    if not has_audio:
        variant = session.scalars(select(MediaVariant).where(MediaVariant.video_asset_id == meeting.video_asset_id)).first()
        has_audio = bool(
            variant
            and (variant.source_url or (variant.local_path and Path(variant.local_path).exists()))
        )
    if not has_audio:
        raise HTTPException(400, "找不到可转录的录音文件，请重新导入音频")
    require_moss_ready()
    job = start_final_transcribe(session, meeting)
    session.refresh(meeting)
    payload = meeting_dict(session, meeting)
    payload["job"] = job_dict(job)
    return payload


def _purge_meeting_files(local_paths: list[str], folder: Path) -> None:
    """后台清理会议媒体文件与目录：DB 记录已先行删除，失败不阻塞响应。"""
    import logging

    for raw in local_paths:
        try:
            Path(raw).unlink(missing_ok=True)
        except OSError as exc:
            logging.getLogger(__name__).warning("删除会议媒体文件失败 %s: %s", raw, exc)
    shutil.rmtree(folder, ignore_errors=True)


@router.delete("/api/v1/meetings/{meeting_id}")
def delete_meeting(meeting_id: str, request: Request, background_tasks: BackgroundTasks, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    """删除会议及其绑定的视频资产（转录/纪要/媒体文件同属这场会议）。"""
    from .main import MEETING_DIR, MediaVariant, ProcessingJob, Summary, Transcript, VideoAsset, _has_active_job

    meeting = get_owned_meeting(session, auth, meeting_id)
    if _has_active_job(session, meeting.video_asset_id):
        raise HTTPException(409, "转录任务仍在运行，请完成或取消后再删除")
    video = session.get(VideoAsset, meeting.video_asset_id) if meeting.video_asset_id else None
    pending_paths: list[str] = []
    if video is not None:
        video_id = video.id
        session.query(ProcessingJob).filter(ProcessingJob.video_asset_id == video_id).delete(synchronize_session=False)
        session.query(Transcript).filter(Transcript.video_asset_id == video_id).delete(synchronize_session=False)
        session.query(Summary).filter(Summary.video_asset_id == video_id).delete(synchronize_session=False)
        for variant in session.scalars(select(MediaVariant).where(MediaVariant.video_asset_id == video_id)).all():
            if variant.local_path:
                pending_paths.append(variant.local_path)
            session.delete(variant)
        session.delete(video)
    folder = MEETING_DIR / meeting.id
    # 文件清理放后台：大音频/纪要目录 rmtree 是删除慢的主因，DB 记录先删、立即返回。
    background_tasks.add_task(_purge_meeting_files, pending_paths, folder)
    session.delete(meeting)
    session.commit()
    return {"deleted": meeting_id}


@router.post("/api/v1/meetings/{meeting_id}/summaries")
def summarize_meeting(meeting_id: str, payload: SummaryMeetingRequest | None = None, request: Request = None, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    from .main import job_dict

    meeting = get_owned_meeting(session, auth, meeting_id)
    body = payload or SummaryMeetingRequest()
    job = start_summary(session, meeting, body.template_id, (body.business_context or "").strip() or None)
    session.refresh(meeting)
    result = meeting_dict(session, meeting)
    result["job"] = job_dict(job)
    return result


@router.get("/api/v1/api-keys")
def list_api_keys(request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    from .main import ApiKey

    owner = _principal_user(session, *auth)
    query = select(ApiKey).where(ApiKey.revoked.is_(False))
    if owner is not None and owner.role != "admin":
        query = query.where(ApiKey.user_id == owner.id)
    items = session.scalars(query.order_by(ApiKey.created_at.desc())).all()
    return [
        {
            "id": item.id,
            "name": item.name,
            "prefix": item.prefix,
            "masked": mask_key(item.prefix),
            "created_at": item.created_at.isoformat(),
            "last_used_at": item.last_used_at.isoformat() if item.last_used_at else None,
        }
        for item in items
    ]


@router.post("/api/v1/api-keys")
def create_api_key(payload: CreateApiKeyRequest, request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    from .main import ApiKey

    plaintext = f"mk_{secrets.token_urlsafe(24)}"
    owner = _principal_user(session, *auth)
    item = ApiKey(
        name=(payload.name or "").strip() or "会议纪要 API Key",
        prefix=plaintext[:12],
        hashed=hash_api_key(plaintext),
        user_id=owner.id if owner else None,
    )
    session.add(item)
    session.commit()
    session.refresh(item)
    return {
        "id": item.id,
        "name": item.name,
        "prefix": item.prefix,
        "masked": mask_key(item.prefix),
        "key": plaintext,
        "created_at": item.created_at.isoformat(),
        "hint": "请立即复制，明文只展示一次",
    }


@router.delete("/api/v1/api-keys/{key_id}")
def revoke_api_key(key_id: str, request: Request, session: Session = Depends(get_db), auth=Depends(meeting_auth)):
    from .main import ApiKey

    owner = _principal_user(session, *auth)
    item = session.get(ApiKey, key_id)
    if not item or item.revoked:
        raise HTTPException(404, "密钥不存在")
    if owner is not None and owner.role != "admin" and item.user_id != owner.id:
        raise HTTPException(404, "密钥不存在")
    item.revoked = True
    session.commit()
    return {"deleted": key_id}


@router.websocket("/api/v1/meetings/{meeting_id}/live")
async def live_meeting(websocket: WebSocket, meeting_id: str, api_key: str | None = Query(default=None), token: str | None = Query(default=None)):
    from .auth import resolve_principal
    from .main import Meeting, SessionLocal

    await websocket.accept()
    with SessionLocal() as session:
        meeting = session.get(Meeting, meeting_id)
        if not meeting:
            await websocket.send_json({"type": "error", "message": "会议不存在"})
            await websocket.close(code=1008)
            return
        authorization = websocket.headers.get("authorization")
        if not authorization and token:
            authorization = f"Bearer {token}"
        try:
            class WsRequest:
                headers = websocket.headers
                url = websocket.url
            kind, principal = resolve_principal(WsRequest(), session, authorization, websocket.headers.get("x-api-key") or api_key)
            owner = _principal_user(session, kind, principal)
            if owner is not None and owner.role != "admin" and meeting.user_id != owner.id:
                raise HTTPException(404, "会议不存在")
        except HTTPException as exc:
            await websocket.send_json({"type": "error", "message": exc.detail})
            await websocket.close(code=1008)
            return
        if meeting.mode != "live":
            await websocket.send_json({"type": "error", "message": "当前会议不是实时模式"})
            await websocket.close(code=1008)
            return
        meeting.status = "recording"
        meeting.updated_at = _now()
        session.commit()
        language = meeting.language
        hotwords = (meeting.hotwords or "").strip() or None
        # 已入库的 seq 集合：客户端重连后重发未确认块时用于幂等去重。
        processed = {int(item.get("seq") or 0) for item in (meeting.live_segments_json or [])}
    await websocket.send_json({"type": "ready", "meeting_id": meeting_id})
    pending: list[dict[str, Any]] = []
    last_flush = time.time()

    async def flush_live() -> None:
        nonlocal pending, last_flush
        if not pending:
            last_flush = time.time()
            return
        batch, pending = pending, []
        last_flush = time.time()
        error: Exception | None = None
        for attempt in range(3):
            try:
                await asyncio.to_thread(append_live_segments, meeting_id, batch)
                return
            except Exception as exc:
                error = exc
                await asyncio.sleep(0.2 * (attempt + 1))
        # 不确认未落库的片段：恢复 pending 并断开，让客户端用同一 seq 重连重发。
        pending = batch + pending
        raise RuntimeError(f"实时转写片段保存失败：{error}")

    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            data = message.get("text")
            if not data:
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "消息不是合法 JSON"})
                continue
            kind = payload.get("type")
            if kind == "ping":
                await websocket.send_json({"type": "pong"})
                await asyncio.to_thread(touch_meeting, meeting_id)
                continue
            if kind == "stop":
                await flush_live()
                await websocket.send_json({"type": "stopped"})
                break
            if kind != "audio":
                continue
            pcm16 = str(payload.get("pcm16") or "")
            if not pcm16:
                continue
            seq = int(payload.get("seq") or 0)
            offset_ms = float(payload.get("offset_ms") or 0)
            sample_rate = int(payload.get("sample_rate") or 16000)
            if seq and seq in processed:
                # 该块此前已处理过（重连重发）：回空确认，让客户端继续推进。
                await websocket.send_json({"type": "segment", "seq": seq, "text": "", "segments": []})
                continue
            try:
                result = await asyncio.to_thread(moss_sync, pcm16, sample_rate, language, offset_ms, hotwords)
            except MossBusy as exc:
                # 推理锁被长任务占住：让客户端退避重试，而不是卡住整条串行循环。
                await websocket.send_json({"type": "busy", "seq": seq, "retry_after": exc.retry_after})
                continue
            except Exception as exc:
                await websocket.send_json({"type": "error", "seq": seq, "message": str(exc)})
                continue
            # 防御：MOSS 对纯噪声块可能返回只剩头部标签的文本（如 "[0.00][S01][0.50]"），别当字幕下发。
            segments = [
                item
                for item in (result.get("segments") or [])
                if str(item.get("text") or "").strip() and not _TAG_ONLY_RE.match(str(item.get("text")).strip())
            ]
            if not segments and str(result.get("text") or "").strip():
                # 兜底同样要过 tag-only 检查：整块退化为标签流时逐条过滤会把 segments 全拦空，
                # 而顶层 text 就是同一堵标签墙——不过检查会把垃圾原样下发进直播
                # 并随 finalize 归档进终稿（2026-12-07 实测泄漏）。
                _fallback_text = str(result["text"]).strip()
                if not _TAG_ONLY_RE.match(_fallback_text):
                    segments = [{
                        "text": _fallback_text,
                        "start_ms": offset_ms,
                        "end_ms": offset_ms,
                        "speaker": None,
                        "is_final": True,
                    }]
            for item in segments:
                item["seq"] = seq
                item["is_partial"] = False
            if seq:
                processed.add(seq)
            if segments:
                pending.extend(segments)
                # 即时下发字幕；落库做节流，避免每个块都全量重写 JSON 列。
                if len(pending) >= 4 or (time.time() - last_flush) > 1.5:
                    await flush_live()
                await websocket.send_json({
                    "type": "segment",
                    "seq": seq,
                    "text": " ".join(item["text"] for item in segments),
                    "segments": segments,
                })
            else:
                await websocket.send_json({"type": "segment", "seq": seq, "text": "", "segments": []})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
        except Exception:
            pass
    finally:
        await flush_live()
        with SessionLocal() as session:
            meeting = session.get(Meeting, meeting_id)
            if meeting and meeting.status == "recording":
                meeting.status = "processing"
                meeting.updated_at = _now()
                session.commit()


def register_meeting_routes(app) -> None:
    app.include_router(router)


# ---------------------------------------------------------------------------
# 业务背景/热词落库：user_id + session_key 双维度（读取时 session 级优先于 user 级）。
# 供 agent-web 经 Java 平台代理拉初始值/回写，source 记 "user"；模型走 MCP save_context。
# 归属域：33 登录用户 / ApiKey 归属用户；服务端凭证（ApiKey、admin）可通过 X-Owner-Id
# 透传平台侧真实用户标识（Java 代理必传），普通登录用户不允许指定他人归属域。
# ---------------------------------------------------------------------------

CTX_USER_SCOPE = "__user__"    # 用户级长期默认的哨兵（NULL 不参与唯一索引判重，故用哨兵）
CTX_ANON_SCOPE = "__anon__"    # 未标识归属（本地调试过渡期）
CTX_TENANT_SCOPE = "__tenant__"  # 租户共享行的 userId 段哨兵：user_id={tenantId}:__tenant__
CTX_CONTENT_MAX = 20000
CTX_KEY_MAX = 128
CTX_SCENE_PREFIX = "scene:"    # 场景档案键命名空间（scene:内部例会 / scene:外部客户会议…）
CTX_SCENE_NAME_MAX = 40

class ContextConflictError(ValueError):
    """并发写入撞唯一约束且回查无行。"""


class ContextStaleError(ValueError):
    """乐观锁不匹配：档案已被他人覆盖，调用方基于的是过期版本。"""


def tenant_scope_of(user_scope: str) -> str | None:
    """{tenantId}:{userId} -> {tenantId}:__tenant__（租户共享归属域）。
    非平台归属域（无冒号，如 33 本地用户 UUID / __anon__）没有租户段，返回 None。"""
    if ":" not in (user_scope or ""):
        return None
    tenant = user_scope.split(":", 1)[0]
    if not tenant:
        return None
    return f"{tenant}:{CTX_TENANT_SCOPE}"[:128]


def scene_scope(name: str) -> str:
    """场景档案键：`scene:{名}`。名裁空白、限 40 字；空名抛 ValueError。
    与真实会话快照键（Java 会话 id）天然可区分——会话 id 不会带 scene: 前缀。"""
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("场景名不能为空")
    return f"{CTX_SCENE_PREFIX}{cleaned[:CTX_SCENE_NAME_MAX]}"[:CTX_KEY_MAX]


def _scope_token(value: str | None, fallback: str) -> str:
    """归属/会话键清洗：空白回退哨兵，超长截断（防止唯一键无限长）。"""
    text = (value or "").strip()
    if not text:
        return fallback
    return text[:CTX_KEY_MAX]


def _context_scope_user(session: Session, auth: tuple[str, Any], owner_header: str | None) -> str:
    kind, principal = auth
    if owner_header:
        # 透传归属域仅限服务端凭证：Java 代理持 ApiKey，浏览器用户只能操作自己的
        if kind == "api_key" or (kind == "user" and getattr(principal, "role", "") == "admin"):
            return _scope_token(owner_header, CTX_ANON_SCOPE)
        raise HTTPException(403, "无权指定归属域（X-Owner-Id）")
    user = _principal_user(session, *auth)
    return user.id if user else CTX_ANON_SCOPE


def _find_context(session: Session, user_scope: str, session_scope: str):
    from .main import BusinessContext

    return session.scalar(
        select(BusinessContext).where(BusinessContext.user_id == user_scope, BusinessContext.session_key == session_scope)
    )


def _context_dict(row) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "content": row.content,
        "hotwords": row.hotwords,
        "source": row.source,
        "updated_at": row.updated_at.isoformat(),
    }


def _merge_hotwords(row, value: str | None) -> str | None:
    """热词语义（REST/MCP 统一）：None = 保留现有（防全量替换静默清空）；空串 = 清空；其余规范化。"""
    if value is None:
        return row.hotwords if row is not None else None
    return normalize_hotwords(value)


def upsert_context_row(
    user_scope: str,
    session_scope: str,
    content: str,
    hotwords: str | None,
    source: str,
    base_updated_at: str | None = None,
) -> dict[str, Any]:
    """按 (user_scope, session_scope) 精确 upsert 一行，自带并发兜底：撞唯一约束后回查转更新重试一次。

    - base_updated_at（ISO 字符串，可选）：乐观锁。调用方声称基于该 updated_at 的版本做的修改；
      与库中当前值不一致 → ContextStaleError（档案已被他人覆盖，须重读后再改），不落库不快照。
    - 覆盖已有内容前，把旧版整行快照进 business_context_history（防截断摘要重建全文这类不可逆覆盖）。
    """
    from sqlalchemy.exc import IntegrityError

    from .main import BusinessContext, BusinessContextHistory, SessionLocal

    for _attempt in range(2):
        with SessionLocal() as session:
            row = _find_context(session, user_scope, session_scope)
            if row is not None and base_updated_at is not None:
                current = row.updated_at.isoformat() if row.updated_at else None
                if current != base_updated_at:
                    raise ContextStaleError(
                        f"档案已被他人修改（当前 updated_at={current}，你基于的版本是 {base_updated_at}）。"
                        "请重新 get_context 读取最新全文后再修改，禁止凭旧摘要重建。"
                    )
            hotwords_final = _merge_hotwords(row, hotwords)
            if row is None:
                session.add(
                    BusinessContext(user_id=user_scope, session_key=session_scope, content=content, hotwords=hotwords_final, source=source)
                )
            else:
                # 覆盖前快照旧版（热词也一并留档，便于整行回捞）
                session.add(
                    BusinessContextHistory(
                        user_id=user_scope,
                        session_key=session_scope,
                        content=row.content,
                        hotwords=row.hotwords,
                        source=row.source,
                        replaced_by=source,
                    )
                )
                row.content = content
                row.hotwords = hotwords_final
                row.source = source
                row.updated_at = _now()
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                continue
            return _context_dict(_find_context(session, user_scope, session_scope))
    raise ContextConflictError("业务背景写入冲突，请重试")


class UpsertContextRequest(BaseModel):
    content: str = Field(min_length=1, max_length=CTX_CONTENT_MAX)
    hotwords: str | None = Field(default=None, max_length=500)
    session_key: str | None = Field(default=None, max_length=CTX_KEY_MAX)
    scene: str | None = Field(default=None, max_length=CTX_SCENE_NAME_MAX)
    # user = 长期默认（session_key 忽略）；session = 会话级快照（必须给 session_key）
    # scene 传场景名时优先写场景档案（键 scene:{名}），scope 忽略
    scope: str = Field(default="user", pattern="^(user|session)$")


@router.get("/api/v1/recording-context")
def get_recording_context(
    request: Request,
    session_key: str | None = Query(default=None, max_length=CTX_KEY_MAX),
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    """拉取业务背景：user 级 + 会话级各自返回，merged 为生效值（会话级优先，回退用户级，再回退租户共享，带 scope 标注来源）。"""
    user_scope = _context_scope_user(session, auth, x_owner_id)
    key = _scope_token(session_key, "")
    tenant_scope = tenant_scope_of(user_scope)
    user_row = _find_context(session, user_scope, CTX_USER_SCOPE)
    tenant_row = _find_context(session, tenant_scope, CTX_USER_SCOPE) if tenant_scope else None
    session_row = _find_context(session, user_scope, key) if key else None
    merged_row = session_row if session_row is not None else (user_row if user_row is not None else tenant_row)
    merged = _context_dict(merged_row)
    if merged is not None:
        if merged_row is session_row:
            merged["scope"] = "session"
        elif merged_row is user_row:
            merged["scope"] = "user"
        else:
            merged["scope"] = "tenant"
    return {
        "user": _context_dict(user_row),
        "tenant": _context_dict(tenant_row),
        "session": _context_dict(session_row),
        "merged": merged,
    }


@router.put("/api/v1/recording-context")
def upsert_recording_context(
    payload: UpsertContextRequest,
    request: Request,
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    content = payload.content.strip()
    if not content:
        raise HTTPException(400, "content 不能为空")
    user_scope = _context_scope_user(session, auth, x_owner_id)
    try:
        scene_key = scene_scope(payload.scene) if payload.scene else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if scene_key is not None:
        # 场景模式：只写个人归属域下的该场景档案；重新 share 可把新版本再发布到租户
        try:
            return upsert_context_row(user_scope, scene_key, content, payload.hotwords, "user")
        except ContextConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
    session_key = _scope_token(payload.session_key, "")
    if payload.scope == "session" and not session_key:
        raise HTTPException(400, "scope=session 时必须提供 session_key")
    target = session_key if payload.scope == "session" else CTX_USER_SCOPE
    try:
        return upsert_context_row(user_scope, target, content, payload.hotwords, "user")
    except ContextConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/api/v1/recording-context")
def delete_recording_context(
    request: Request,
    session_key: str | None = Query(default=None, max_length=CTX_KEY_MAX),
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    """清空业务背景：不传 session_key 清用户级默认，传则清对应会话级快照。"""
    user_scope = _context_scope_user(session, auth, x_owner_id)
    key = _scope_token(session_key, "")
    row = _find_context(session, user_scope, key if key else CTX_USER_SCOPE)
    if row is not None:
        session.delete(row)
        session.commit()
    return {"deleted": row is not None}


@router.get("/api/v1/recording-context/history")
def list_recording_context_history(
    request: Request,
    session_key: str | None = Query(default=None, max_length=CTX_KEY_MAX),
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    limit: int = Query(default=20, ge=1, le=100),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    """列出业务背景被覆盖前的旧版快照（最新在前）。session_key 不传时含 '__user__' 与场景档案（scene:*）。"""
    from .main import BusinessContextHistory

    user_scope = _context_scope_user(session, auth, x_owner_id)
    key = _scope_token(session_key, "")
    stmt = select(BusinessContextHistory).where(BusinessContextHistory.user_id == user_scope)
    if key:
        stmt = stmt.where(BusinessContextHistory.session_key == key)
    else:
        stmt = stmt.where(or_(BusinessContextHistory.session_key == CTX_USER_SCOPE, BusinessContextHistory.session_key.like(f"{CTX_SCENE_PREFIX}%")))
    rows = session.scalars(stmt.order_by(BusinessContextHistory.created_at.desc()).limit(limit)).all()
    return {
        "history": [
            {
                "session_key": r.session_key,
                "content": r.content,
                "hotwords": r.hotwords,
                "source": r.source,
                "replaced_by": r.replaced_by,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
    }


def _context_mutation_scope(session: Session, auth: tuple[str, Any], x_owner_id: str | None) -> str:
    """归属域解析（同 _context_scope_user），但额外拒绝 33 本地登录用户做租户级操作——
    租户共享/租户行修改必须经 32 平台代理（ApiKey + X-Owner-Id），由平台校验租户管理员。"""
    kind, principal = auth
    if kind == "user" and getattr(principal, "role", "") != "admin" and not x_owner_id:
        raise HTTPException(403, "租户级操作请通过平台（设置页）进行")
    return _context_scope_user(session, auth, x_owner_id)


@router.get("/api/v1/recording-context/scenes")
def list_recording_scenes(
    request: Request,
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    """列出场景档案：个人行 + 本租户共享行（scope: user|tenant，租户行带 shared_by）。"""
    from .main import BusinessContext

    user_scope = _context_scope_user(session, auth, x_owner_id)
    tenant_scope = tenant_scope_of(user_scope)
    items: list[dict[str, Any]] = []
    for scope_label, scope in (("user", user_scope), ("tenant", tenant_scope)):
        if not scope:
            continue
        rows = session.scalars(
            select(BusinessContext)
            .where(BusinessContext.user_id == scope, BusinessContext.session_key.like(f"{CTX_SCENE_PREFIX}%"))
            .order_by(BusinessContext.updated_at.desc())
        ).all()
        for row in rows:
            items.append(
                {
                    "scene": row.session_key.removeprefix(CTX_SCENE_PREFIX),
                    "summary": (row.content or "")[:200],
                    "hotwords": row.hotwords,
                    "source": row.source,
                    "scope": scope_label,
                    "updated_at": row.updated_at.isoformat(),
                }
            )
    return {"scenes": items}


@router.get("/api/v1/recording-context/scene")
def get_recording_scene(
    request: Request,
    name: str = Query(max_length=CTX_SCENE_NAME_MAX),
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    """读单个场景档案全文：个人优先，回退租户共享（带 scope 标注）。"""
    from .main import BusinessContext

    try:
        key = scene_scope(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    user_scope = _context_scope_user(session, auth, x_owner_id)
    tenant_scope = tenant_scope_of(user_scope)
    row = _find_context(session, user_scope, key)
    scope_label = "user"
    if row is None and tenant_scope:
        row = _find_context(session, tenant_scope, key)
        scope_label = "tenant"
    if row is None:
        raise HTTPException(404, "场景档案不存在")
    return {
        "scene": name.strip()[:CTX_SCENE_NAME_MAX],
        "content": row.content,
        "hotwords": row.hotwords,
        "source": row.source,
        "scope": scope_label,
        "updated_at": row.updated_at.isoformat(),
    }


@router.delete("/api/v1/recording-context/scene")
def delete_recording_scene(
    request: Request,
    name: str = Query(max_length=CTX_SCENE_NAME_MAX),
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    """删除个人场景档案（租户共享行请走 share unpublish）。"""
    from .main import BusinessContext

    try:
        key = scene_scope(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    user_scope = _context_scope_user(session, auth, x_owner_id)
    row = _find_context(session, user_scope, key)
    if row is not None:
        session.delete(row)
        session.commit()
    return {"deleted": row is not None}


class ShareContextRequest(BaseModel):
    scene: str | None = Field(default=None, max_length=CTX_SCENE_NAME_MAX)
    session_key: str | None = Field(default=None, max_length=CTX_KEY_MAX)
    action: str = Field(pattern="^(publish|unpublish)$")


@router.post("/api/v1/recording-context/share")
def share_recording_context(
    payload: ShareContextRequest,
    request: Request,
    x_owner_id: str | None = Header(default=None, alias="X-Owner-Id"),
    session: Session = Depends(get_db),
    auth=Depends(meeting_auth),
):
    """把个人业务背景（场景档案或用户级默认）共享给租户 / 取消共享。

    publish = 整份快照复制到 {tenantId}:__tenant__ 同 key 行（source 记 shared_by:原归属域），
    后续各自编辑互不联动；再次 publish 即以个人当前版本重新发布（覆盖留档照常）。
    unpublish = 删除租户共享行。仅行的 owner（经平台代理）可操作；33 本地登录用户请走平台设置页。
    """
    from .main import BusinessContext

    if payload.scene and payload.session_key:
        raise HTTPException(400, "scene 与 session_key 二选一")
    try:
        key = scene_scope(payload.scene) if payload.scene else (_scope_token(payload.session_key, "") or CTX_USER_SCOPE)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    user_scope = _context_mutation_scope(session, auth, x_owner_id)
    tenant_scope = tenant_scope_of(user_scope)
    if not tenant_scope:
        raise HTTPException(400, "当前归属域没有租户段，无法共享")
    if payload.action == "publish":
        row = _find_context(session, user_scope, key)
        if row is None:
            raise HTTPException(404, "要共享的背景不存在")
        result = upsert_context_row(tenant_scope, key, row.content, row.hotwords, f"shared_by:{user_scope}")
        return {"shared": True, "scope": "tenant", "session_key": key, "updated_at": result["updated_at"]}
    tenant_row = _find_context(session, tenant_scope, key)
    if tenant_row is not None:
        # 只有共享方（或平台管理员经代理）能撤下自己租户的共享行
        if tenant_row.source and not tenant_row.source.startswith(f"shared_by:{user_scope}"):
            raise HTTPException(403, "该共享行不是当前归属域发布的，无法取消")
        session.delete(tenant_row)
        session.commit()
    return {"shared": False, "scope": "tenant", "session_key": key}
