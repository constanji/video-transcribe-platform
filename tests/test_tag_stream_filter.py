"""标签流泄漏回归（2026-12-07 实测故障）。

低电平噪声块上 MOSS 偶发输出整段「时间戳+说话人标签流」
（[0.12][S02][0.14][0.30][0.30][S01]…几百组，无任何正文）。
故障链路：moss 服务端 _strip_moss_header 每行只剥一组标签拦不住 →
meetings WS 逐条过滤把 segments 全拦空 → 兜底分支「顶层 text 非空就原样下发」
没再做 tag-only 检查，标签墙进了直播并随 finalize 归档进终稿。

两层防御：
- services/moss-transcriber `_segments_from_funasr`：剥完头部后整段仍为纯标签 → 丢弃
- apps/api/meetings `_TAG_ONLY_RE`：逐条过滤 + 兜底分支统一检查

运行：仓库根 `.venv/Scripts/python.exe -m unittest tests.test_tag_stream_filter
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.api.meetings import _TAG_ONLY_RE  # noqa: E402

# moss-transcriber 的 main.py 与 apps/api/main.py 同名，用 importlib 按路径加载
_spec = importlib.util.spec_from_file_location(
    "moss_main", ROOT / "services" / "moss-transcriber" / "main.py"
)
moss_main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(moss_main)

# 实测泄漏的标签墙形状（截取；真实案例几百组）
WALL = "[0.12][S02][0.14]" + "[0.30][0.30][S01]" * 200 + "[25.21][S01][25.29]"


class TestTagOnlyRegex(unittest.TestCase):
    def test_matches_header_only(self):
        self.assertTrue(_TAG_ONLY_RE.match("[0.00][S01][0.50]"))

    def test_matches_degenerate_wall(self):
        self.assertTrue(_TAG_ONLY_RE.match(WALL))

    def test_not_match_real_text(self):
        self.assertFalse(_TAG_ONLY_RE.match("你好[0.5]"))
        self.assertFalse(_TAG_ONLY_RE.match("营业执照或者是章程"))
        self.assertFalse(_TAG_ONLY_RE.match("[0.00][S01][0.50]大家好"))


class TestMossServiceSide(unittest.TestCase):
    def test_strip_header_leaves_wall(self):
        # 记录缺陷现状：每行只剥一组标签，标签墙剥完仍非空（防御必须整段判定）
        self.assertNotEqual(moss_main._strip_moss_header(WALL), "")

    def test_funasr_text_wall_dropped(self):
        self.assertEqual(moss_main._segments_from_funasr({"text": WALL}, 30000.0), [])

    def test_funasr_header_only_dropped(self):
        self.assertEqual(moss_main._segments_from_funasr({"text": "[0.00][S01][0.50]"}, 30000.0), [])

    def test_funasr_real_text_kept(self):
        segs = moss_main._segments_from_funasr({"text": "[0.00][S01][0.52]大家好，开始汇报"}, 30000.0)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["text"], "大家好，开始汇报")

    def test_funasr_sentence_info_wall_skipped(self):
        payload = {"sentence_info": [{"text": WALL, "start": 0, "end": 3000, "spk": 1}]}
        self.assertEqual(moss_main._segments_from_funasr(payload, 30000.0), [])


if __name__ == "__main__":
    unittest.main()
