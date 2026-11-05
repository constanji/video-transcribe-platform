"""说话人标注开关（transcript_include_speakers）测试。

关 = 纪要源去说话人标签（保留时间戳）+ agent 结果 segments 置 None
（前端回退纯 transcript 文本）；segments 照常落库。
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


def _set_toggle(enabled: bool | None) -> None:
    from apps.api.main import ConfigRecord, SessionLocal

    with SessionLocal() as session:
        record = session.get(ConfigRecord, "transcription")
        if record is None:
            record = ConfigRecord(key="transcription", value_json={})
            session.add(record)
        if enabled is None:
            record.value_json = {}
        else:
            record.value_json = {"transcript_include_speakers": enabled}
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


if __name__ == "__main__":
    unittest.main()
