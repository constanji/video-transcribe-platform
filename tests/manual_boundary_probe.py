"""阈值边界实测：在 33 生产 api 容器内运行。

用生产 DB 的真实 transcription 设置 + 真实 16k wav 文件，跑
_run_vllm_transcription 里的原始判定表达式与真实切分器：
  whole_file = not audio_seconds or audio_seconds <= threshold_minutes * 60
覆盖阈值前 1 秒 / 阈值整点 / 阈值 +0.5s / 阈值 +1s / 阈值 +1min 五个边界点。
"""
import os
import sys
import wave
from pathlib import Path

sys.path.insert(0, "/app")
sys.path.insert(0, os.getcwd())

from apps.api.main import (  # noqa: E402
    DEFAULT_VLLM_CHUNK_THRESHOLD_MINUTES,
    _split_wav16k,
    _vllm_chunk_settings,
    _wav_duration_seconds,
    current_transcription,
)

RATE = 16000
settings = current_transcription()
threshold_minutes = float(
    settings.get("vllm_chunk_threshold_minutes") or DEFAULT_VLLM_CHUNK_THRESHOLD_MINUTES
)
chunk_seconds, overlap, concurrency = _vllm_chunk_settings(settings)
print("=== 生产 transcription 设置 ===")
print(f"vllm_chunk_threshold_minutes = {settings.get('vllm_chunk_threshold_minutes')!r} -> {threshold_minutes} min")
print(f"vllm_chunk_minutes = {settings.get('vllm_chunk_minutes')!r} -> chunk {chunk_seconds}s")
print(f"vllm_chunk_overlap_seconds = {settings.get('vllm_chunk_overlap_seconds')!r} -> overlap {overlap}s")
print(f"vllm_chunk_concurrency = {settings.get('vllm_chunk_concurrency')!r} -> {concurrency}")
print(f"transcript_include_speakers = {settings.get('transcript_include_speakers')!r}")
print(f"判定阈值(秒) = {threshold_minutes * 60}")
print()


def make_wav(path: Path, seconds: float) -> None:
    silent_sec = b"\x00\x00" * RATE
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        for _ in range(int(seconds)):
            handle.writeframes(silent_sec)
        handle.writeframes(b"\x00\x00" * int(round((seconds % 1) * RATE)))


print("=== 边界点实测（真实 wav + 原始判定表达式）===")
T = threshold_minutes
cases = [
    (f"{T - 1}:59", T * 60 - 1),
    (f"{T}:00", T * 60),
    (f"{T}:00.5", T * 60 + 0.5),
    (f"{T}:01", T * 60 + 1),
    (f"{T + 1}:00", (T + 1) * 60),
]
for label, seconds in cases:
    path = Path(f"/tmp/bnd_{seconds}.wav")
    make_wav(path, seconds)
    duration = _wav_duration_seconds(path)
    whole = not duration or duration <= threshold_minutes * 60
    if whole:
        print(f"{label:>8}: wav实测 {duration:>7}s -> 整段直转（单请求，说话人单次聚类）")
    else:
        chunks = _split_wav16k(path, chunk_seconds, overlap)
        offsets = [round(offset, 1) for _, offset in chunks]
        head = ", ".join(str(v) for v in offsets[:5])
        more = f" ... 共{len(offsets)}块" if len(offsets) > 5 else ""
        print(f"{label:>8}: wav实测 {duration:>7}s -> 分块 {len(chunks)} 块（切点偏移s: {head}{more}）")
    path.unlink(missing_ok=True)
print()
print("=== 结论口径 ===")
print(f"边界 = {threshold_minutes}min（含）：<= {threshold_minutes}min 整段直转，> {threshold_minutes}min 进 _split_wav16k")
