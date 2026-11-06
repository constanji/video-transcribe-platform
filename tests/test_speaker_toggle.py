"""说话人标注开关（transcript_include_speakers）测试。

关 = 纪要源去说话人标签（保留时间戳）+ agent 结果 segments 置 None
（前端回退纯 transcript 文本）；segments 照常落库。
开 + 录音超过分块阈值（默认 60min）= 同样自动去说话人（分块转录的
说话人标签是块内独立聚类的近似值，对下游不可信）；时长未知保持标注。
运行：仓库根 `.venv/Scripts/python.exe -m unittest tests.test_speaker_toggle`
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="speaker-toggle-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
os.environ["STORAGE_ROOT"] = str(Path(_TMP) / "storage")

from apps.api import main as api_main  # noqa: E402
from apps.api import mcp_asr  # noqa: E402

SEGMENTS = [
    {"speaker": "说话人 A", "start_ms": 0, "text": "大家好"},
    {"speaker": "说话人 B", "start_ms": 65_000, "text": "开始吧"},
]


def _set_toggle(enabled: bool | None, threshold_minutes: float | None = None) -> None:
    from apps.api.main import ConfigRecord, SessionLocal

    with SessionLocal() as session:
        record = session.get(ConfigRecord, "transcription")
        if record is None:
            record = ConfigRecord(key="transcription", value_json={})
            session.add(record)
        value: dict = {}
        if enabled is not None:
            value["transcript_include_speakers"] = enabled
        if threshold_minutes is not None:
            value["vllm_chunk_threshold_minutes"] = threshold_minutes
        record.value_json = value
        session.commit()


class SpeakerToggleTest(unittest.TestCase):
    def test_default_on(self):
        _set_toggle(None)
        self.assertTrue(api_main._transcript_include_speakers())

    def test_summary_source_with_speakers(self):
        _set_toggle(True)
        source = api_main._transcript_summary_source(SimpleNamespace(segments_json=SEGMENTS, text="大家好 开始吧"))
        self.assertEqual(source, "[00:00] 说话人 A：大家好\n[01:05] 说话人 B：开始吧")

    def test_summary_source_without_speakers_keeps_timestamps(self):
        _set_toggle(False)
        source = api_main._transcript_summary_source(SimpleNamespace(segments_json=SEGMENTS, text="大家好 开始吧"))
        self.assertEqual(source, "[00:00] 大家好\n[01:05] 开始吧")

    def _payload(self, include_segments: bool = True) -> dict:
        from apps.api.main import SessionLocal

        transcript = SimpleNamespace(text="大家好 开始吧", segments_json=SEGMENTS)
        with (
            patch.object(mcp_asr, "_agent_status", return_value={"status": "completed", "progress": 1.0, "error": None}),
            patch.object(api_main, "_latest_transcript", return_value=transcript),
            SessionLocal() as session,
        ):
            return mcp_asr._agent_result_payload(session, SimpleNamespace(id="t1", video_asset_id=1), include_segments)

    def test_agent_payload_segments_stripped_when_off(self):
        _set_toggle(False)
        payload = self._payload()
        self.assertIsNone(payload["segments"])
        self.assertEqual(payload["transcript"], "大家好 开始吧")

    def test_agent_payload_segments_kept_when_on(self):
        _set_toggle(True)
        payload = self._payload()
        self.assertEqual(payload["segments"], SEGMENTS)

    # ------------------------------------------------------------------
    # 时长自动降级：> 分块阈值（默认 60min）= 分块转录，说话人不可信
    # ------------------------------------------------------------------

    def test_duration_within_threshold_keeps_speakers(self):
        _set_toggle(True)
        self.assertTrue(api_main._transcript_include_speakers(60 * 60))  # 阈值边界（含）内仍标注
        self.assertTrue(api_main._transcript_include_speakers(10 * 60))
        # 45–60min 原先会被降级，阈值上调后单次直转仍保留说话人（实测 53min 为 4 人）
        self.assertTrue(api_main._transcript_include_speakers(53 * 60))

    def test_duration_over_threshold_strips_speakers(self):
        _set_toggle(True)
        self.assertFalse(api_main._transcript_include_speakers(60 * 60 + 1))
        self.assertFalse(api_main._transcript_include_speakers(66 * 60))

    def test_duration_unknown_keeps_speakers(self):
        _set_toggle(True)
        self.assertTrue(api_main._transcript_include_speakers(None))
        self.assertTrue(api_main._transcript_include_speakers(0))

    def test_duration_threshold_follows_setting(self):
        _set_toggle(True, threshold_minutes=30)
        self.assertFalse(api_main._transcript_include_speakers(31 * 60))
        self.assertTrue(api_main._transcript_include_speakers(29 * 60))
        _set_toggle(True)

    def test_global_off_still_wins_over_duration(self):
        _set_toggle(False)
        self.assertFalse(api_main._transcript_include_speakers(10 * 60))

    def test_summary_source_long_recording_no_speakers(self):
        _set_toggle(True)
        source = api_main._transcript_summary_source(
            SimpleNamespace(segments_json=SEGMENTS, text="大家好 开始吧", duration_seconds=66 * 60)
        )
        self.assertEqual(source, "[00:00] 大家好\n[01:05] 开始吧")

    def test_summary_source_short_recording_with_speakers(self):
        _set_toggle(True)
        source = api_main._transcript_summary_source(
            SimpleNamespace(segments_json=SEGMENTS, text="大家好 开始吧", duration_seconds=30 * 60)
        )
        self.assertEqual(source, "[00:00] 说话人 A：大家好\n[01:05] 说话人 B：开始吧")

    def test_agent_payload_long_recording_segments_stripped(self):
        _set_toggle(True)
        transcript = SimpleNamespace(text="大家好 开始吧", segments_json=SEGMENTS, duration_seconds=66 * 60)
        from apps.api.main import SessionLocal

        with (
            patch.object(mcp_asr, "_agent_status", return_value={"status": "completed", "progress": 1.0, "error": None}),
            patch.object(api_main, "_latest_transcript", return_value=transcript),
            SessionLocal() as session,
        ):
            payload = mcp_asr._agent_result_payload(session, SimpleNamespace(id="t1", video_asset_id=1))
        self.assertIsNone(payload["segments"])

    def test_duration_fallback_to_video_asset(self):
        _set_toggle(True)
        from apps.api.main import SessionLocal, VideoAsset

        with SessionLocal() as session:
            video = VideoAsset(source_url="x", normalized_url="x", duration_seconds=3900)  # 65min，超阈值
            session.add(video)
            session.commit()
            transcript = SimpleNamespace(segments_json=SEGMENTS, video_asset_id=video.id)  # 自身无时长
            self.assertEqual(api_main._transcript_duration_seconds(session, transcript), 3900.0)
            self.assertFalse(api_main._transcript_include_speakers(
                api_main._transcript_duration_seconds(session, transcript)
            ))


if __name__ == "__main__":
    unittest.main()
