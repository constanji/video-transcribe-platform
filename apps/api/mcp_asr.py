"""MCP ASR 中间层：把会议转录/纪要能力以 MCP 工具形式暴露给 goodeep-agent。

设计文档：docs/mcp-asr-integration-design.md（阶段 1，2026-11-02 定稿）
- 音频传递：agent 平台 file_id → MinIO 预签名 GET URL → 工具入参 → 本模块下载落盘 storage/meetings/
- task_id = meeting_id，复用平台 Meeting/ProcessingJob/Summary 全套状态机，不新建任务表
- 认证：/mcp 入口 ASGI 中间件校验 X-API-Key（复用 api_keys 表，与 meetings 面同一套签发/吊销）
- 纪要：提交时带 template_id，转录完成后自动触发 start_summary（agent 轮询 result 一次取全）
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from sqlalchemy import select
from sqlalchemy.orm import Session

mcp = FastMCP("asr")

# 与 meetings.MEETING_FORMATS 对齐的白名单（设计决策：仅放开这 6 个扩展名）
AGENT_AUDIO_FORMATS = {
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
    ".webm": "audio",
    ".mp4": "video",
    ".mov": "video",
}
AGENT_AUDIO_MAX_BYTES = 500 * 1024 * 1024  # 与会议上传上限一致
_DOWNLOAD_MAX_SECONDS = 600  # 跨机下载预算：500MB 内网带宽通常分钟级
_POLL_INTERVAL = 2.0

# 下载进度（内存态，进程重启丢失可接受：阶段名仍准确）
_download_progress: dict[str, str] = {}
_download_progress_guard = threading.Lock()


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# /mcp 入口认证（ASGI 层，FastMCP 挂载前包装）
# ---------------------------------------------------------------------------

async def _auth_error_response(send) -> None:
    body = b'{"detail":"X-API-Key invalid or missing"}'
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": 401, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _check_api_key(raw_key: str) -> bool:
    """与 meetings.require_meeting_key 同一套规则：有效 key 放行；全新空库与本地 bypass 放行。"""
    from .main import ApiKey, SessionLocal, User

    with SessionLocal() as session:
        if raw_key:
            from .meetings import hash_api_key

            match = session.scalar(
                select(ApiKey).where(ApiKey.hashed == hash_api_key(raw_key), ApiKey.revoked.is_(False))
            )
            if match is not None:
                match.last_used_at = _now()
                session.commit()
                return True
            return False
        # 过渡期放行：无任何 ApiKey 且无任何用户（全新库）。
        if session.scalar(select(ApiKey.id).limit(1)) is None and session.scalar(select(User.id).limit(1)) is None:
            return True
        # 本地调试放行：显式 AUTH_LOCAL_BYPASS=1（服务器不设即关）。
        return os.getenv("AUTH_LOCAL_BYPASS") == "1"


def _api_key_auth_wrapper(inner):
    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
            raw = (headers.get("x-api-key") or headers.get("authorization") or "").strip()
            if raw.lower().startswith("bearer "):
                raw = raw[7:].strip()
            if not _check_api_key(raw):
                await _auth_error_response(send)
                return
        await inner(scope, receive, send)

    return wrapped


# ---------------------------------------------------------------------------
# 归属：MCP 调用方（ApiKey）→ 平台用户
# ---------------------------------------------------------------------------

def _key_principal(session: Session) -> tuple[Any | None, Any | None]:
    """从工具调用的 HTTP header 反查 (ApiKey, User)；查不到返回 (None, None)。"""
    from .main import ApiKey, User

    headers = get_http_headers() or {}
    raw = (headers.get("x-api-key") or "").strip()
    auth = (headers.get("authorization") or "").strip()
    if not raw and auth.lower().startswith("bearer "):
        raw = auth[7:].strip()
    if not raw:
        return None, None
    from .meetings import hash_api_key

    match = session.scalar(select(ApiKey).where(ApiKey.hashed == hash_api_key(raw), ApiKey.revoked.is_(False)))
    if match is None:
        return None, None
    user = session.get(User, match.user_id) if match.user_id else None
    return match, user


def _key_owner(session: Session):
    """兼容辅助：只取归属用户。"""
    return _key_principal(session)[1]


# 平台归属域固定格式 {tenantId}:{userId}（与 Java OwnerScope.current() /
# 前端 ownerScope() 字节级同源）。模型偶尔会自创归属标识（如
# default:{sessionId}），一律不采纳——回落 DEFAULT_OWNER_SCOPE。
_PLATFORM_SCOPE_RE = re.compile(r"^\d+:\d+$")


def _resolve_owner_scope(owner: str | None) -> str:
    """把工具入参 owner 解析成可信归属域。

    - 合法格式（{tenantId}:{userId}）：原样采信。
    - 省略/格式不对：回落 deploy.env 的 DEFAULT_OWNER_SCOPE（单平台部署的
      平台归属域兜底）；未配置该 env 才报错。
    绝不回落到 API Key 的本地用户 id——那是与平台归属域不同源的孤儿域
    （2026-11-05/11-16 三次事故根因）。
    """
    owner = (owner or "").strip()
    if _PLATFORM_SCOPE_RE.match(owner):
        return owner
    fallback = (os.environ.get("DEFAULT_OWNER_SCOPE") or "").strip()
    if fallback:
        return fallback
    if not owner:
        raise ToolError("owner 不能为空：请传归属标识（格式 {tenantId}:{userId}），或联系管理员配置 DEFAULT_OWNER_SCOPE")
    raise ToolError(f"owner 格式不正确（应为 {{tenantId}}:{{userId}}）：{owner[:60]}")


def _get_agent_meeting(session: Session, task_id: str):
    """取会议并按 ApiKey 归属校验（与 get_owned_meeting 同语义）。"""
    from .main import Meeting

    meeting = session.get(Meeting, task_id)
    user = _key_owner(session)
    if meeting is None or (user is not None and user.role != "admin" and meeting.user_id != user.id):
        raise ToolError("任务不存在")
    return meeting


# ---------------------------------------------------------------------------
# 状态映射：平台状态 → agent 侧状态
# ---------------------------------------------------------------------------

def _progress_pct(value) -> int | None:
    """平台 ProcessingJob.progress 是 0-1 比率（_transcribe_progress 的 overall 等），
    agent 侧契约统一为 0-100 整数——前端/模型直接按百分数渲染。"""
    if value is None:
        return None
    try:
        return max(0, min(100, round(float(value) * 100)))
    except (TypeError, ValueError):
        return None


def _agent_status(session: Session, meeting) -> dict[str, Any]:
    from .main import ProcessingJob

    status = (meeting.status or "").lower()
    job = None
    if meeting.video_asset_id:
        job = session.scalars(
            select(ProcessingJob)
            .where(ProcessingJob.video_asset_id == meeting.video_asset_id)
            .order_by(ProcessingJob.created_at.desc())
        ).first()
    if status == "downloading":
        with _download_progress_guard:
            progress = _download_progress.get(meeting.id)
        return {"status": "downloading", "progress": None, "stage": progress or "下载音频中", "error": None}
    if status in {"created", "recorded", "processing"}:
        return {"status": "transcribing", "progress": _progress_pct(getattr(job, "progress", None)), "stage": getattr(job, "current_stage", None), "error": None}
    if status == "summarizing":
        return {"status": "summarizing", "progress": _progress_pct(getattr(job, "progress", None)), "stage": getattr(job, "current_stage", None), "error": None}
    if status == "ready":
        return {"status": "completed", "progress": 100, "stage": None, "error": None}
    if status == "failed":
        return {"status": "failed", "progress": None, "stage": None, "error": meeting.error_message or "转录失败"}
    # cancelled / 其他未知态
    return {"status": "cancelled" if status == "cancelled" else status, "progress": None, "stage": None, "error": meeting.error_message}


# ---------------------------------------------------------------------------
# 后台流水线：下载 → 登记 → 终稿转录 → （可选）自动纪要
# ---------------------------------------------------------------------------

def _ext_from_url(audio_url: str, content_type: str) -> str:
    path = unquote(urlparse(audio_url).path)
    ext = Path(path).suffix.lower()
    if ext in AGENT_AUDIO_FORMATS:
        return ext
    mapping = {"audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/x-m4a": ".m4a", "audio/mp4": ".m4a", "audio/webm": ".webm", "video/mp4": ".mp4", "video/quicktime": ".mov"}
    return mapping.get((content_type or "").split(";")[0].strip().lower(), "")


def _download_to(session: Session, meeting, audio_url: str) -> tuple[Path, int, float | None]:
    """流式下载到会议音频目录；500MB 上限 + 扩展名白名单。返回最终落盘路径。"""
    from .main import MEETING_DIR, TEMP_DIR, _uploaded_media_info

    dest_ext = ""
    size = 0
    temp_dest = TEMP_DIR / f"agent-{secrets.token_hex(6)}.part"
    try:
        with httpx.stream("GET", audio_url, timeout=httpx.Timeout(30, read=120), follow_redirects=True) as response:
            if response.status_code >= 400:
                raise ToolError(f"音频下载失败：HTTP {response.status_code}")
            content_type = response.headers.get("content-type", "")
            declared = response.headers.get("content-length")
            if declared and int(declared) > AGENT_AUDIO_MAX_BYTES:
                raise ToolError("音频超过 500MB 上限")
            dest_ext = _ext_from_url(audio_url, content_type)
            if not dest_ext:
                raise ToolError("无法识别音频格式：URL 扩展名与 Content-Type 均不在支持列表（mp3/wav/m4a/webm/mp4/mov）")
            with temp_dest.open("wb") as target:
                for chunk in response.iter_bytes(1024 * 1024):
                    size += len(chunk)
                    if size > AGENT_AUDIO_MAX_BYTES:
                        raise ToolError("音频超过 500MB 上限")
                    target.write(chunk)
    except httpx.HTTPError as exc:
        temp_dest.unlink(missing_ok=True)
        raise ToolError(f"音频下载失败：{exc.__class__.__name__}: {exc}") from exc
    except Exception:
        temp_dest.unlink(missing_ok=True)
        raise
    if size == 0:
        temp_dest.unlink(missing_ok=True)
        raise ToolError("音频文件为空")
    folder = MEETING_DIR / meeting.id
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"audio{dest_ext}"
    os.replace(temp_dest, dest)
    with _download_progress_guard:
        _download_progress[meeting.id] = f"下载完成 {size // (1024 * 1024)}MB，探测时长"
    duration = _uploaded_media_info(dest, AGENT_AUDIO_FORMATS[dest_ext])
    return dest, size, duration


def _register_audio(session: Session, meeting, dest: Path, size: int, duration: float | None) -> None:
    """复刻 meetings.upload_meeting_audio 的落库段：video/variant/audio_path。"""
    from .main import MediaVariant
    from .meetings import MEETING_FORMATS, ensure_meeting_video

    media_type = MEETING_FORMATS[dest.suffix.lower()]
    from .meetings import ensure_meeting_video

    video = ensure_meeting_video(session, meeting)
    video.title = meeting.title
    video.duration_seconds = duration
    video.parse_status = "uploaded"
    video.last_processed_at = _now()
    variant = session.scalars(select(MediaVariant).where(MediaVariant.video_asset_id == video.id)).first()
    if variant is None:
        variant = MediaVariant(video_asset_id=video.id, download_status="downloaded")
        session.add(variant)
    variant.format = dest.suffix[1:]
    variant.quality = "会议录音"
    variant.media_type = media_type
    variant.local_path = str(dest)
    variant.file_size = size
    variant.download_status = "downloaded"
    meeting.audio_path = str(dest)
    meeting.updated_at = _now()


def _wait_transcribe(session: Session, meeting, timeout_seconds: float) -> str:
    """轮询最新 transcribe job 直到终态；返回终态字符串。"""
    from .main import ProcessingJob

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        session.expire_all()
        job = session.scalars(
            select(ProcessingJob)
            .where(ProcessingJob.video_asset_id == meeting.video_asset_id, ProcessingJob.job_type == "transcribe")
            .order_by(ProcessingJob.created_at.desc())
        ).first()
        if job is not None and job.status in {"completed", "failed", "cancelled"}:
            return job.status
        time.sleep(_POLL_INTERVAL)
    return "timeout"


def _run_agent_pipeline(meeting_id: str, audio_url: str, template_id: str | None, business_context: str | None) -> None:
    """后台线程：下载 → 登记 → 终稿转录 → 等完成 → 自动纪要。任何失败落 meeting.error_message。"""
    from .main import Meeting, SessionLocal

    with SessionLocal() as session:
        meeting = session.get(Meeting, meeting_id)
        if meeting is None:
            return
        try:
            dest, size, duration = _download_to(session, meeting, audio_url)
            _register_audio(session, meeting, dest, size, duration)
            meeting.status = "recorded"
            meeting.updated_at = _now()
            session.commit()

            from .meetings import require_moss_ready, start_final_transcribe

            require_moss_ready()
            start_final_transcribe(session, meeting)
            session.commit()

            # 转录时长预算与 main.py 一致：至少 2h，长音频按 15 倍放宽
            budget = max(7200.0, 15.0 * (duration or 0.0))
            final = _wait_transcribe(session, meeting, budget)
            session.expire_all()
            meeting = session.get(Meeting, meeting_id)
            if final != "completed":
                if meeting.status not in {"failed", "cancelled"}:
                    meeting.status = "failed"
                    meeting.error_message = f"转录未完成（{final}）"
                    meeting.updated_at = _now()
                    session.commit()
                return
            # 转录完成 → 自动纪要（start_summary 内部自起线程并把 meeting 置 summarizing→ready）
            if template_id:
                from .meetings import start_summary

                start_summary(session, meeting, template_id, business_context)
        except ToolError as exc:
            meeting.status = "failed"
            meeting.error_message = str(exc)
            meeting.updated_at = _now()
            session.commit()
        except Exception as exc:  # 兜底：不让流水线异常静默丢状态
            meeting.status = "failed"
            meeting.error_message = f"agent 转录流水线异常：{exc.__class__.__name__}: {exc}"
            meeting.updated_at = _now()
            session.commit()
        finally:
            with _download_progress_guard:
                _download_progress.pop(meeting_id, None)


# ---------------------------------------------------------------------------
# MCP 工具（3 个，契约见设计文档 §3）
# ---------------------------------------------------------------------------

def _submit_transcription(
    session: Session,
    *,
    audio_url: str,
    title: str | None,
    language: str,
    template_id: str | None,
    business_context: str | None,
    hotwords: str | None,
    api_key=None,
    owner=None,
) -> str:
    """创建 Meeting 并起后台流水线，返回 task_id（= meeting_id）。

    MCP transcribe 工具与 REST /api/v1/agent/transcriptions 共用；
    校验失败抛 ValueError（MCP 转 ToolError，REST 转 HTTPException 400），
    principal 由调用方显式传入（MCP 从 header 反查，REST 从 meeting_auth 依赖取）。
    """
    from .main import Meeting, SummaryTemplate
    from .meetings import ensure_meeting_video, normalize_hotwords

    parsed = urlparse(audio_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("audio_url 必须是 http(s) 预签名 GET URL")
    if language not in {"zh", "auto", "en"}:
        raise ValueError("language 仅支持 zh / auto / en")
    if template_id is not None and session.get(SummaryTemplate, template_id) is None:
        raise ValueError(f"纪要模板不存在：{template_id}")
    stamp = _now().astimezone().strftime("会议 %Y-%m-%d %H:%M")
    meeting = Meeting(
        title=(title or "").strip() or stamp,
        mode="recording",
        language=language,
        audio_source="mic",
        status="downloading",
        live_segments_json=[],
        hotwords=normalize_hotwords(hotwords),
        user_id=owner.id if owner else None,
        # agent 来源标记：api_key_id 非空即 agent 发起（预留字段复用，零迁移）
        api_key_id=api_key.id if api_key else None,
    )
    session.add(meeting)
    session.flush()
    ensure_meeting_video(session, meeting)
    session.refresh(meeting)
    task_id = meeting.id

    threading.Thread(
        target=_run_agent_pipeline,
        args=(task_id, audio_url, template_id, business_context),
        daemon=True,
        name=f"agent-asr-{task_id[:8]}",
    ).start()
    return task_id


@mcp.tool
def transcribe(
    audio_url: str,
    title: str | None = None,
    language: str = "zh",
    template_id: str | None = None,
    business_context: str | None = None,
    hotwords: str | None = None,
) -> dict[str, Any]:
    """提交会议音频转写任务（异步）。audio_url 为可内网访问的预签名 GET URL；返回 task_id 后用 asr_status 轮询、asr_result 取结果。提供 template_id 时转录完成后自动生成纪要。浏览器内录音（麦克风/系统声音）由前端处理：用户说「开始录音」时前端会直接弹出录音面板，你无法也不会被要求开麦；若用户口头请求录音但面板未出现，请引导用户点击输入框旁的麦克风按钮。"""
    from .main import SessionLocal

    try:
        with SessionLocal() as session:
            api_key, owner = _key_principal(session)
            task_id = _submit_transcription(
                session,
                audio_url=audio_url,
                title=title,
                language=language,
                template_id=template_id,
                business_context=business_context,
                hotwords=hotwords,
                api_key=api_key,
                owner=owner,
            )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    return {"task_id": task_id, "status": "downloading"}


@mcp.tool
def status(task_id: str) -> dict[str, Any]:
    """查询转写任务进度。status: downloading/transcribing/summarizing/completed/failed/cancelled。"""
    from .main import SessionLocal

    with SessionLocal() as session:
        meeting = _get_agent_meeting(session, task_id)
        payload = _agent_status(session, meeting)
    payload["task_id"] = task_id
    return payload


def _agent_result_payload(session: Session, meeting, include_segments: bool = True) -> dict[str, Any]:
    """MCP result 工具与 REST .../result 共用的结果组装。

    include_speakers 关闭（转写设置）时 segments 一律返回 None——前端按
    纯 transcript 文本组装（与旧行为一致），说话人精度问题对下游不可见；
    开关打开但录音超过分块阈值（默认 60min，必然分块转录、说话人标签为
    块内独立聚类的近似对齐）同样返回 None；segments 仍落库，控制台查看不受影响。
    """
    from .main import (
        Summary,
        VideoAsset,
        _latest_transcript,
        _transcript_duration_seconds,
        _transcript_include_speakers,
        summary_dict,
    )

    state = _agent_status(session, meeting)
    if state["status"] not in {"completed", "failed", "cancelled"}:
        return {"task_id": meeting.id, "status": state["status"], "progress": state["progress"], "error": None}
    transcript = _latest_transcript(session, meeting.video_asset_id) if meeting.video_asset_id else None
    summary = None
    if meeting.video_asset_id:
        summary = session.scalars(
            select(Summary).where(Summary.video_asset_id == meeting.video_asset_id).order_by(Summary.created_at.desc())
        ).first()
    duration = _transcript_duration_seconds(session, transcript) if transcript is not None else None
    want_segments = include_segments and _transcript_include_speakers(duration)
    return {
        "task_id": meeting.id,
        "status": state["status"],
        "error": state["error"],
        "transcript": transcript.text if transcript else None,
        "segments": transcript.segments_json if (transcript and want_segments) else None,
        "summary": summary_dict(summary)["content_markdown"] if summary else None,
    }


@mcp.tool
def result(task_id: str, include_segments: bool = True) -> dict[str, Any]:
    """取转写结果（须任务完成）。返回转写全文；include_segments 时带分段；提供过模板时带纪要 markdown。"""
    from .main import SessionLocal

    with SessionLocal() as session:
        meeting = _get_agent_meeting(session, task_id)
        return _agent_result_payload(session, meeting, include_segments)


# ---------------------------------------------------------------------------
# 业务背景/热词：模型读写（business_contexts 表，会话级快照 + 用户级长期沉淀）。
# owner 语义：透传平台侧真实用户标识（前端录音指令中注入），保证按平台用户隔离；
# 未提供时回退 ApiKey 归属用户，再回退 '__anon__'（仅本地调试会出现）。
# 与 REST 的语义差异（有意设计，勿混用排障）：save_context 是模型沉淀通道，带
# session_key 时双写会话级快照 + 用户级长期版本；REST PUT 是精确单层写入。
# ---------------------------------------------------------------------------


def _find_context_row(session: Session, user_scope: str, session_scope: str):
    from .meetings import _find_context

    return _find_context(session, user_scope, session_scope)


@mcp.tool
def get_context(session_key: str | None = None, owner: str | None = None, list_scenes: bool = False) -> dict[str, Any]:
    """读取业务背景与热词。list_scenes=true：返回该用户全部场景档案清单（scene 名 + 摘要 + 热词 + 更新时间），供判断本场会议属于哪个场景。否则读取当前生效背景（会话级优先，回退用户级长期版本）。owner 传指令中给出的归属标识。"""
    from .main import BusinessContext, SessionLocal
    from .meetings import (
        CTX_ANON_SCOPE,
        CTX_KEY_MAX,
        CTX_SCENE_PREFIX,
        CTX_USER_SCOPE,
        _scope_token,
        tenant_scope_of,
    )

    with SessionLocal() as session:
        _key_principal(session)
    user_scope = _resolve_owner_scope(owner)
    tenant_scope = tenant_scope_of(user_scope)
    if list_scenes:
        # 个人场景 + 租户共享场景都进清单（个人优先展示在前），模型匹配场景时可命中租户共享档案
        items: list[dict[str, Any]] = []
        for scope_label, scope in (("user", user_scope), ("tenant", tenant_scope)):
            if not scope:
                continue
            rows = session.scalars(
                select(BusinessContext)
                .where(
                    BusinessContext.user_id == scope,
                    BusinessContext.session_key.like(f"{CTX_SCENE_PREFIX}%"),
                )
                .order_by(BusinessContext.updated_at.desc())
            ).all()
            for row in rows:
                items.append(
                    {
                        "scene": row.session_key.removeprefix(CTX_SCENE_PREFIX),
                        "summary": (row.content or "")[:200],
                        "hotwords": row.hotwords,
                        "scope": scope_label,
                        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                    }
                )
        return {"scenes": items}
    key = _scope_token(session_key, "")[:CTX_KEY_MAX]
    row = _find_context_row(session, user_scope, key) if key else None
    scope = None
    if row is not None:
        scope = "session"
    elif tenant_scope and key:
        # 个人场景/会话miss → 回退租户共享的同名键（租户共享场景档案对所有人生效）
        row = _find_context_row(session, tenant_scope, key)
        scope = "tenant" if row is not None else None
    if row is None:
        row = _find_context_row(session, user_scope, CTX_USER_SCOPE)
        scope = "user" if row is not None else None
    if row is None and tenant_scope:
        # 用户级也miss → 回退租户共享默认
        row = _find_context_row(session, tenant_scope, CTX_USER_SCOPE)
        scope = "tenant" if row is not None else None
    return {
        "content": row.content if row else None,
        "hotwords": row.hotwords if row else None,
        "source": row.source if row else None,
        "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
        "scope": scope,
    }


@mcp.tool
def save_context(
    content: str,
    hotwords: str | None = None,
    session_key: str | None = None,
    scene: str | None = None,
    owner: str | None = None,
    base_updated_at: str | None = None,
) -> dict[str, Any]:
    """保存业务背景（含本次修正），供后续会话复用。content 传修正扩充后的完整版本（上限 20000 字）。owner 传指令中给出的归属标识。

    防覆盖规则（必读）：必须先 get_context 读取最新全文，把返回的 updated_at 原样传入
    base_updated_at；若档案在此期间被别人改过，本调用会报错并要求重读。禁止凭 list_scenes
    的摘要或记忆重建全文写回——旧版虽有历史留档，但盲写覆盖本身是被禁止的。

    落库目标三选一：
    - scene 传场景名（如「内部例会」）：修正只写该场景档案（scene:{名}），不碰用户级默认——
      同名再调即对该场景做修正编辑（读→改→写回完整版本）；会话快照照写（同会话二轮可读）。
    - session_key 传会话键（不传 scene）：同时写会话级快照与用户级长期版本（原语义）。
    - 两者都不传：只写用户级长期版本。
    hotwords 未传时保留现有值，传空串清空。修正只追加新事实，不删除既有条目。
    """
    from .main import SessionLocal
    from .meetings import (
        CTX_ANON_SCOPE,
        CTX_CONTENT_MAX,
        CTX_KEY_MAX,
        CTX_USER_SCOPE,
        ContextConflictError,
        ContextStaleError,
        _scope_token,
        scene_scope,
        upsert_context_row,
    )

    text = (content or "").strip()
    if not text:
        raise ToolError("content 不能为空")
    if len(text) > CTX_CONTENT_MAX:
        raise ToolError(f"content 超过 {CTX_CONTENT_MAX} 字上限")
    try:
        scene_key = scene_scope(scene) if scene else None
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    key = _scope_token(session_key, "")[:CTX_KEY_MAX]
    with SessionLocal() as session:
        _key_principal(session)
    user_scope = _resolve_owner_scope(owner)
    scopes: list[str] = []
    try:
        if scene_key is not None:
            # 场景模式：写会话快照（若有）+ 场景档案，绝不写用户级——
            # 单场会议的修正不能无差别升级成跨场景长期默认
            if key:
                upsert_context_row(user_scope, key, text, hotwords, "model", base_updated_at)
                scopes.append("session")
            upsert_context_row(user_scope, scene_key, text, hotwords, "model", base_updated_at)
            scopes.append("scene")
        else:
            for target in ([key, CTX_USER_SCOPE] if key else [CTX_USER_SCOPE]):
                upsert_context_row(user_scope, target, text, hotwords, "model", base_updated_at)
                scopes.append("session" if target != CTX_USER_SCOPE else "user")
    except ContextStaleError as exc:
        raise ToolError(f"写回被拒（乐观锁）：{exc}") from exc
    except ContextConflictError as exc:
        raise ToolError(str(exc)) from exc
    result: dict[str, Any] = {"saved": True, "scopes": scopes}
    if scene_key is not None:
        result["scene"] = (scene or "").strip()[:40]
    return result


# ---------------------------------------------------------------------------
# 挂载：/mcp → streamable-http app（带 API Key 中间件）
# ---------------------------------------------------------------------------

# 无状态模式：agent 平台客户端 initialize 后不回传 mcp-session-id（400 Missing session ID），
# 且三个工具本身无会话依赖（提交/查询/取结果），stateless 下任意 MCP 客户端均可直连。
mcp_app = mcp.http_app(transport="streamable-http", path="/", stateless_http=True)
mcp_asgi = _api_key_auth_wrapper(mcp_app)


@contextlib.asynccontextmanager
async def mcp_lifespan(app):  # noqa: ANN001
    """合并 FastMCP session manager 的 lifespan（mount 子应用的生命周期不会自动执行）。"""
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(mcp_app.lifespan(mcp_app))
        yield


def mount_asr_mcp(parent_app) -> None:
    """在主 FastAPI 上挂载 /mcp 端点（main.py 启动时调用一次）。

    Starlette 的 Mount("/mcp") 只匹配 /mcp/ 及更深层路径，纯 /mcp 会落到父路由
    并被 redirect_slashes 307 到 /mcp/；部分 MCP 客户端（如 agent 平台）不跟随
    重定向导致握手失败。补一条 /mcp 精确路由（子路径归一为 /）直接处理。
    """

    class _ExactNoSlashRoot:
        """纯 ASGI 包装实例（Starlette Route 对函数 endpoint 会做 request 包装，不适用）。"""

        def __init__(self, app):
            self._app = app

        async def __call__(self, scope, receive, send):  # noqa: ANN001
            await self._app(dict(scope, path="/"), receive, send)

    parent_app.mount("/mcp", mcp_asgi)
    from starlette.routing import Route as StarletteRoute

    parent_app.router.routes.append(
        StarletteRoute("/mcp", _ExactNoSlashRoot(mcp_asgi), methods=["GET", "POST", "DELETE"])
    )
