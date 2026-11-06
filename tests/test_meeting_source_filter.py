"""历史任务「Agent 平台」子页与按用户筛选的契约测试。

覆盖：
- GET /api/v1/meetings?source=web|agent 的来源过滤
- Agent 来源会议对所有登录用户只读共享（user_id 是 API Key 服务账号）
- admin 可按 user_id 筛选；普通用户传 user_id 被忽略，仍只看自己
- 详情读权限：agent 会议可读且 editable=false；他人 web 会议仍 404
运行：仓库根 `.venv/Scripts/python.exe -m unittest tests.test_meeting_source_filter`
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 环境变量必须在 import apps.api.main 之前设置（main.py 在 import 期建 engine/建表）
_TMP = tempfile.mkdtemp(prefix="meeting-source-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
os.environ["STORAGE_ROOT"] = str(Path(_TMP) / "storage")
os.environ.pop("AUTH_LOCAL_BYPASS", None)

from fastapi.testclient import TestClient  # noqa: E402

from apps.api import main as api_main  # noqa: E402
from apps.api.meetings import hash_api_key  # noqa: E402

KEY_ADMIN = "filter-admin-key-0001"
KEY_ALICE = "filter-alice-key-0001"
KEY_BOB = "filter-bob-key-0001"


def _seed() -> dict[str, str]:
    from apps.api.main import ApiKey, Meeting, SessionLocal, User

    with SessionLocal() as session:
        admin = User(username="admin", password_hash="x", display_name="管理员", role="admin")
        alice = User(username="alice", password_hash="x", display_name="爱丽丝", role="user")
        bob = User(username="bob", password_hash="x", display_name="鲍勃", role="user")
        session.add_all([admin, alice, bob])
        session.flush()

        admin_key = ApiKey(name="agent-key", prefix=KEY_ADMIN[:8], hashed=hash_api_key(KEY_ADMIN), revoked=False, user_id=admin.id)
        alice_key = ApiKey(name="alice-key", prefix=KEY_ALICE[:8], hashed=hash_api_key(KEY_ALICE), revoked=False, user_id=alice.id)
        bob_key = ApiKey(name="bob-key", prefix=KEY_BOB[:8], hashed=hash_api_key(KEY_BOB), revoked=False, user_id=bob.id)
        session.add_all([admin_key, alice_key, bob_key])
        session.flush()

        # Agent 来源：user_id 是 API Key 归属者 admin（真实使用者是普通用户）
        agent_meeting = Meeting(
            title="Agent 转写会议", mode="recording", language="zh", audio_source="mic",
            status="ready", live_segments_json=[], user_id=admin.id, api_key_id=admin_key.id,
        )
        alice_web = Meeting(
            title="爱丽丝的会议", mode="recording", language="zh", audio_source="mic",
            status="ready", live_segments_json=[], user_id=alice.id,
        )
        bob_web = Meeting(
            title="鲍勃的会议", mode="recording", language="zh", audio_source="mic",
            status="ready", live_segments_json=[], user_id=bob.id,
        )
        session.add_all([agent_meeting, alice_web, bob_web])
        session.commit()
        return {
            "admin_id": admin.id,
            "alice_id": alice.id,
            "bob_id": bob.id,
            "agent_meeting_id": agent_meeting.id,
            "alice_meeting_id": alice_web.id,
            "bob_meeting_id": bob_web.id,
        }


class MeetingSourceFilterTest(unittest.TestCase):
    ids: dict[str, str]
    client: TestClient

    @classmethod
    def setUpClass(cls):
        cls.ids = _seed()

    def setUp(self):
        self._ctx = TestClient(api_main.app)
        self.client = self._ctx.__enter__()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _list(self, key: str, **params) -> list[dict]:
        resp = self.client.get("/api/v1/meetings", params=params, headers={"X-API-Key": key})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_source_agent_shows_service_account_meetings_to_regular_user(self):
        # alice 不是该会议归属者，但 Agent 子页对所有登录用户只读共享
        items = self._list(KEY_ALICE, source="agent")
        titles = [item["title"] for item in items]
        self.assertIn("Agent 转写会议", titles)
        # 来源过滤必须彻底：返回项不允许混入 web 会议
        self.assertTrue(all(item["source"] == "agent" for item in items))
        mine = next(item for item in items if item["title"] == "Agent 转写会议")
        self.assertEqual(mine["user_name"], "管理员")

    def test_source_web_keeps_owner_isolation(self):
        items = self._list(KEY_ALICE, source="web")
        self.assertIn("爱丽丝的会议", [item["title"] for item in items])
        # 普通用户 web 视图只含自己的会议（其他用例种的数据属于别人/服务账号）
        self.assertTrue(all(item["user_id"] == self.ids["alice_id"] for item in items))
        self.assertTrue(all(item["source"] == "web" for item in items))
        mine = next(item for item in items if item["title"] == "爱丽丝的会议")
        self.assertEqual(mine["user_name"], "爱丽丝")

    def test_admin_sees_all_without_filter(self):
        items = self._list(KEY_ADMIN)
        titles = {item["title"] for item in items}
        self.assertTrue({"Agent 转写会议", "爱丽丝的会议", "鲍勃的会议"} <= titles)

    def test_admin_filters_by_user(self):
        items = self._list(KEY_ADMIN, user_id=self.ids["bob_id"])
        self.assertIn("鲍勃的会议", [item["title"] for item in items])
        self.assertTrue(all(item["user_id"] == self.ids["bob_id"] for item in items))

    def test_admin_filters_agent_tab_by_user(self):
        items = self._list(KEY_ADMIN, source="agent", user_id=self.ids["admin_id"])
        self.assertIn("Agent 转写会议", [item["title"] for item in items])
        self.assertTrue(all(item["user_id"] == self.ids["admin_id"] and item["source"] == "agent" for item in items))
        self.assertEqual(self._list(KEY_ADMIN, source="agent", user_id=self.ids["bob_id"]), [])

    def test_regular_user_user_filter_is_ignored(self):
        items = self._list(KEY_ALICE, user_id=self.ids["bob_id"])
        self.assertIn("爱丽丝的会议", [item["title"] for item in items])
        self.assertTrue(all(item["user_id"] == self.ids["alice_id"] for item in items))

    def test_agent_meeting_detail_readable_but_read_only(self):
        resp = self.client.get(
            f"/api/v1/meetings/{self.ids['agent_meeting_id']}", headers={"X-API-Key": KEY_ALICE}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertFalse(payload["editable"])
        self.assertEqual(payload["source"], "agent")

    def test_other_users_web_meeting_still_404(self):
        resp = self.client.get(
            f"/api/v1/meetings/{self.ids['bob_meeting_id']}", headers={"X-API-Key": KEY_ALICE}
        )
        self.assertEqual(resp.status_code, 404)

    def test_owner_sees_own_meeting_editable(self):
        resp = self.client.get(
            f"/api/v1/meetings/{self.ids['alice_meeting_id']}", headers={"X-API-Key": KEY_ALICE}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["editable"])

    def test_invalid_source_rejected(self):
        resp = self.client.get("/api/v1/meetings", params={"source": "bogus"}, headers={"X-API-Key": KEY_ADMIN})
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
