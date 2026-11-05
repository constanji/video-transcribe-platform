"""vLLM 转写进度推进测试（00b2d44 墙钟平滑）。

背景：≤45min 音频永远单块，旧实现只在块完成时写一次 progress，用户全程看到 30%
直到跳 100%。00b2d44 改为 wait(timeout=2) 轮询 + 墙钟推进到 0.65。

本测试用假转录池（sleep 模拟耗时）跑真实 `_run_vllm_transcription`，从 DB 旁路采样
job.progress，断言：
1. 单块长任务能观察到 0.30 与完成之间的中间值（不再卡死）；
2. 全过程 progress 单调不减（不允许回退）。

运行：仓库根目录下 `.venv/Scripts/python.exe -m pytest tests/test_vllm_progress.py -q`
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="vllm-progress-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
os.environ["STORAGE_ROOT"] = str(Path(_TMP) / "storage")

from apps.api import main as api_main  # noqa: E402


def _make_wav(path: Path, seconds: float, rate: int = 16000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def _make_job(audio_seconds: float):
    """建 video + job，返回 (job_id, video_id)。"""
    from apps.api.main import ProcessingJob, SessionLocal, VideoAsset

    with SessionLocal() as session:
        video = VideoAsset(
            source_url="file://e2e.wav",
            normalized_url="file://e2e.wav",
            title="进度测试",
            duration_seconds=audio_seconds,
        )
        session.add(video)
        session.flush()
        job = ProcessingJob(video_asset_id=video.id, job_type="transcribe", status="queued", logs_json=[])
        session.add(job)
        session.commit()
        return job.id, video.id


class _ProgressProbe:
    """后台采样 job.progress（独立 session，避免与工作线程共用）。"""

    def __init__(self, job_id: str) -> None:
        from apps.api.main import SessionLocal

        self.job_id = job_id
        self.SessionLocal = SessionLocal
        self.samples: list[tuple[float, float]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        started = time.monotonic()
        while not self._stop.is_set():
            try:
                with self.SessionLocal() as session:
                    from apps.api.main import ProcessingJob

                    job = session.get(ProcessingJob, self.job_id)
                    if job is not None:
                        value = float(job.progress or 0.0)
                        if not self.samples or self.samples[-1][1] != value:
                            self.samples.append((time.monotonic() - started, value))
            except Exception:  # noqa: BLE001 - 采样失败（SQLite 锁）重试即可
                pass
            time.sleep(0.05)

    def __enter__(self) -> "_ProgressProbe":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


def _run_with_fake_pool(
    job_id: str,
    video_id: str,
    delays: list[float],
    audio_seconds: float,
    chunks: list[tuple[Path, float]] | None = None,
    threshold_minutes: float | None = None,
) -> None:
    """在独立线程跑 `_run_vllm_transcription`，假池按 delays 逐个 sleep。"""
    from apps.api.main import SessionLocal

    counter = {"n": 0}
    lock = threading.Lock()

    def fake_transcribe(pool_url, path, timeout, hotwords):  # noqa: ANN001
        with lock:
            idx = counter["n"]
            counter["n"] += 1
        time.sleep(delays[idx % len(delays)])
        return "{}"

    def fake_segments(raw, duration_ms, raw_speaker=True):  # noqa: ANN001
        return [{"speaker": 0, "start_ms": 0.0, "end_ms": min(2000.0, duration_ms), "text": "测试文本"}]

    def fake_convert(src, dst):  # noqa: ANN001
        _make_wav(Path(dst), 1.0)
        return True

    with SessionLocal() as session:
        from apps.api.main import ProcessingJob, VideoAsset

        job = session.get(ProcessingJob, job_id)
        video = session.get(VideoAsset, video_id)
        settings: dict = {}
        if threshold_minutes is not None:
            settings["vllm_chunk_threshold_minutes"] = threshold_minutes
        patches = [
            patch.object(api_main, "vllm_asr_url", lambda s: "http://pool.invalid"),
            patch.object(api_main, "vllm_pool_offline", lambda: False),
            patch.object(api_main, "merge_settings", lambda kind, value: dict(settings)),
            patch.object(api_main, "_resolve_transcribe_media", lambda *a, **k: {"host_path": "/tmp/fake.mp4", "media_url": None, "referer": None, "download_options": {}}),
            patch.object(api_main, "_convert_to_wav16k", fake_convert),
            # 必须回真时长：它决定 whole_file 分支，否则 _split_wav16k 永远不被调用
            patch.object(api_main, "_wav_duration_seconds", lambda path: audio_seconds),
            patch.object(api_main, "_transcribe_chunk_once", fake_transcribe),
            patch.object(api_main, "_segments_from_moss_text", fake_segments),
        ]
        if chunks is not None:
            patches.append(patch.object(api_main, "_split_wav16k", lambda *a, **k: chunks))
        for p in patches:
            p.start()
        try:
            api_main._run_vllm_transcription(session, job, video, "zh", None)
        finally:
            for p in patches:
                p.stop()


class VllmProgressTest(unittest.TestCase):
    def test_single_chunk_reports_intermediate_progress(self) -> None:
        """≤45min（单块）也必须有中间进度：修复前全程 0.30。"""
        audio_seconds = 240.0  # 墙钟预估 240/48 = 5s
        job_id, video_id = _make_job(audio_seconds)
        with _ProgressProbe(job_id) as probe:
            _run_with_fake_pool(job_id, video_id, delays=[9.0], audio_seconds=audio_seconds)  # 真实耗时 > 预估，采到多级中间值
        values = [v for _, v in probe.samples]
        intermediates = [v for v in values if 0.30 < v < 0.65]
        self.assertGreaterEqual(
            len(set(intermediates)), 2, f"中间进度不足（卡死）：{values}"
        )
        self.assertGreater(max(values), 0.60, f"未推进到 0.6 以上：{values}")

    def test_progress_is_monotonic(self) -> None:
        """块完成信号与墙钟推进交错时，进度不得回退（UI 会倒退）。"""
        audio_seconds = 96.0  # 墙钟预估 max(5, 96/48) = 5s
        job_id, video_id = _make_job(audio_seconds)
        chunks = [(Path("/tmp/fake.wav"), 0.0), (Path("/tmp/fake.wav"), 10.0), (Path("/tmp/fake.wav"), 20.0)]
        with _ProgressProbe(job_id) as probe:
            # 阈值压到 3s 强制走分块分支（真实阈值 45min 会让 96s 音频整段直转）。
            # 快块 2.5s 落、慢块 9s 落：快块完成时墙钟已推到 0.58，真实块进度只有
            # 0.30+0.38×1/3=0.427 —— 回退就在这里暴露。
            _run_with_fake_pool(
                job_id,
                video_id,
                delays=[2.5, 9.0, 9.0],
                audio_seconds=audio_seconds,
                chunks=chunks,
                threshold_minutes=0.05,
            )
        values = [v for _, v in probe.samples]
        drops = [(a, b) for a, b in zip(values, values[1:]) if b < a - 1e-9]
        self.assertEqual(drops, [], f"进度出现回退：{values}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
