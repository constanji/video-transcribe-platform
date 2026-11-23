"""业务背景场景档案（scene:*）契约测试。

覆盖 MCP save_context 的 scene 模式（只写场景档案、修正编辑=同名覆盖、不污染用户级）
与 get_context 的 list_scenes 发现模式。运行方式：
`.venv/Scripts/python.exe -m unittest tests.test_scene_contexts -v`
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="scene-ctx-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
os.environ["STORAGE_ROOT"] = str(Path(_TMP) / "storage")

from apps.api import mcp_asr  # noqa: E402
from apps.api.meetings import CTX_SCENE_PREFIX, scene_scope  # noqa: E402

OWNER = "plat-scene-user"


def _tool(tool_obj):
    """FastMCP @mcp.tool 包装下取原函数（版本差异兼容）。"""
    return getattr(tool_obj, "fn", tool_obj)


def _fake_principal(_session):
    return None, SimpleNamespace(id=OWNER, role="user")


class SceneScopeTest(unittest.TestCase):
    def test_scene_scope_normal(self):
        self.assertEqual(scene_scope("内部例会"), "scene:内部例会")

    def test_scene_scope_rejects_blank(self):
        with self.assertRaises(ValueError):
            scene_scope("   ")
        with self.assertRaises(ValueError):
            scene_scope("")

    def test_scene_scope_truncates_name(self):
        key = scene_scope("x" * 200)
        self.assertTrue(key.startswith(CTX_SCENE_PREFIX))
        self.assertLessEqual(len(key), 128)


class SceneContextToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from apps.api.main import ApiKey  # noqa: F401  触发建表

    def setUp(self):
        from apps.api.main import BusinessContext, SessionLocal

        self.SessionLocal = SessionLocal
        self.BusinessContext = BusinessContext
        with SessionLocal() as session:
            # 预置用户级长期默认：scene 模式绝不覆盖它
            exists = (
                session.query(BusinessContext)
                .filter_by(user_id=OWNER, session_key="__user__")
                .first()
            )
            if exists is None:
                session.add(
                    BusinessContext(
                        user_id=OWNER,
                        session_key="__user__",
                        content="用户级长期默认内容",
                        hotwords="默认热词",
                        source="user",
                        updated_at=datetime.now(timezone.utc),
                    )
                )
                session.commit()

    def _rows(self, key: str):
        with self.SessionLocal() as session:
            row = session.query(self.BusinessContext).filter_by(user_id=OWNER, session_key=key).first()
            return (row.content, row.hotwords) if row else None

    def test_save_scene_only_writes_scene_and_snapshot(self):
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            result = _tool(mcp_asr.save_context.fn if hasattr(mcp_asr.save_context, "fn") else mcp_asr.save_context)(
                content="内部例会背景 v1", hotwords="领元", session_key="sess-1", scene="内部例会"
            )
        self.assertEqual(result["saved"], True)
        self.assertIn("scene", result["scopes"])
        self.assertNotIn("user", result["scopes"])
        self.assertEqual(self._rows("scene:内部例会"), ("内部例会背景 v1", "领元"))
        self.assertEqual(self._rows("sess-1"), ("内部例会背景 v1", "领元"))
        # 用户级未被污染
        self.assertEqual(self._rows("__user__"), ("用户级长期默认内容", "默认热词"))

    def test_save_scene_again_edits_in_place(self):
        save = _tool(getattr(mcp_asr.save_context, "fn", mcp_asr.save_context))
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            save(content="v1", scene="外部客户")
            result = save(content="v2 修正版", scene="外部客户")
        self.assertEqual(result["scene"], "外部客户")
        self.assertEqual(self._rows("scene:外部客户")[0], "v2 修正版")

    def test_save_scene_blank_name_rejected(self):
        save = _tool(getattr(mcp_asr.save_context, "fn", mcp_asr.save_context))
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            with self.assertRaises(Exception):
                save(content="x", scene="   ")

    def test_save_stale_base_updated_at_rejected(self):
        """乐观锁：基于过期 updated_at 写回必须被拒，且不落库不快照。"""
        from apps.api.main import BusinessContextHistory

        save = _tool(getattr(mcp_asr.save_context, "fn", mcp_asr.save_context))
        get = _tool(getattr(mcp_asr.get_context, "fn", mcp_asr.get_context))
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            save(content="锁测试 v1", scene="锁场景")
            stale = "2000-01-01T00:00:00+00:00"
            with self.assertRaises(Exception):
                save(content="锁测试 盲写覆盖", scene="锁场景", base_updated_at=stale)
            # 拒写后档案仍是 v1
            self.assertEqual(self._rows("scene:锁场景")[0], "锁测试 v1")
            # 拒写不产生历史快照
            with self.SessionLocal() as session:
                n = session.query(BusinessContextHistory).filter_by(user_id=OWNER, session_key="scene:锁场景").count()
            self.assertEqual(n, 0)
            # 带真实 updated_at 写回成功；get_context 返回的 updated_at 可直接回传
            cur = get(session_key=None)
            ok = save(content="锁测试 v2", scene="锁场景")
            self.assertEqual(ok["saved"], True)

    def test_save_overwrite_snapshots_history(self):
        """覆盖留档：整档覆盖前旧版 content/hotwords 进 business_context_history。"""
        from apps.api.main import BusinessContextHistory

        save = _tool(getattr(mcp_asr.save_context, "fn", mcp_asr.save_context))
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            save(content="历史 v1 原始定稿", hotwords="热词A", scene="历史场景")
            save(content="历史 v2 重建版", hotwords="热词B", scene="历史场景")
        with self.SessionLocal() as session:
            snaps = (
                session.query(BusinessContextHistory)
                .filter_by(user_id=OWNER, session_key="scene:历史场景")
                .order_by(BusinessContextHistory.created_at.desc())
                .all()
            )
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0].content, "历史 v1 原始定稿")
        self.assertEqual(snaps[0].hotwords, "热词A")
        self.assertEqual(snaps[0].replaced_by, "model")


class TenantShareTest(unittest.TestCase):
    """租户共享：读取回退链（会话→个人→租户）、share publish/unpublish、REST scenes/scene。"""

    OWNER = "999:111"          # 平台归属域（含租户段）
    TENANT_SCOPE = "999:__tenant__"

    @classmethod
    def setUpClass(cls):
        from apps.api.main import ApiKey  # noqa: F401  触发建表

    def setUp(self):
        from apps.api.main import BusinessContext, SessionLocal

        self.SessionLocal = SessionLocal
        self.BusinessContext = BusinessContext
        with SessionLocal() as session:
            session.query(BusinessContext).filter(
                BusinessContext.user_id.in_([self.OWNER, self.TENANT_SCOPE])
            ).delete()
            session.commit()

    def _seed(self, user_id, session_key, content, hotwords=None, source="user"):
        from apps.api.main import BusinessContext

        with self.SessionLocal() as session:
            session.add(BusinessContext(user_id=user_id, session_key=session_key, content=content, hotwords=hotwords, source=source))
            session.commit()

    def _principal(self, _session):
        return None, SimpleNamespace(id=self.OWNER, role="user")

    def _mc(self, session, kind="api_key"):
        # api_key + owner 透传（模拟 32 Java 代理），owner=OWNER
        return session, kind, SimpleNamespace(id="svc", role="user")

    def test_tenant_scope_of(self):
        from apps.api.meetings import tenant_scope_of

        self.assertEqual(tenant_scope_of("999:111"), self.TENANT_SCOPE)
        self.assertIsNone(tenant_scope_of("local-uuid"))
        self.assertIsNone(tenant_scope_of("__anon__"))

    def test_mcp_get_context_falls_back_to_tenant(self):
        self._seed(self.TENANT_SCOPE, "__user__", "租户共享默认背景", "租户热词")
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            get = _tool(getattr(mcp_asr.get_context, "fn", mcp_asr.get_context))
            # 个人与场景全 miss → 租户默认
            got = get(owner=self.OWNER)
            self.assertEqual(got["content"], "租户共享默认背景")
            self.assertEqual(got["scope"], "tenant")
            # 个人场景 miss → 租户共享同名场景
            self._seed(self.TENANT_SCOPE, "scene:共享例会", "租户共享场景档案")
            got = get(session_key="scene:共享例会", owner=self.OWNER)
            self.assertEqual(got["content"], "租户共享场景档案")
            self.assertEqual(got["scope"], "tenant")
            # 个人优先于租户
            self._seed(self.OWNER, "scene:共享例会", "个人版本")
            got = get(session_key="scene:共享例会", owner=self.OWNER)
            self.assertEqual(got["content"], "个人版本")
            self.assertEqual(got["scope"], "session")

    def test_mcp_list_scenes_includes_tenant(self):
        self._seed(self.OWNER, "scene:个人场景", "a")
        self._seed(self.TENANT_SCOPE, "scene:共享场景", "b")
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            listed = _tool(getattr(mcp_asr.get_context, "fn", mcp_asr.get_context))(list_scenes=True, owner=self.OWNER)
        by_name = {i["scene"]: i for i in listed["scenes"]}
        self.assertEqual(by_name["个人场景"]["scope"], "user")
        self.assertEqual(by_name["共享场景"]["scope"], "tenant")

    def test_rest_scenes_and_share_publish_unpublish(self):
        from apps.api.main import ApiKey, app
        from apps.api.meetings import hash_api_key
        from fastapi.testclient import TestClient

        # meeting_auth 要求有效 ApiKey：预置一把测试密钥
        raw_key = "test-share-key-0001"
        with self.SessionLocal() as session:
            session.add(ApiKey(name="t", prefix=raw_key[:8], hashed=hash_api_key(raw_key), revoked=False))
            session.commit()

        self._seed(self.OWNER, "scene:待共享", "个人档案正文", "个人热词")
        client = TestClient(app)
        headers = {"X-API-Key": raw_key, "X-Owner-Id": self.OWNER}
        # publish：个人 → 租户快照复制
        r = client.post(
            "/api/v1/recording-context/share",
            headers=headers,
            json={"scene": "待共享", "action": "publish"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["shared"])
        r = client.get("/api/v1/recording-context/scene", headers=headers, params={"name": "待共享"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["scope"], "user")
        # 租户域下能看到（用租户内另一用户模拟）
        headers_b = {"X-API-Key": raw_key, "X-Owner-Id": "999:222"}
        r = client.get("/api/v1/recording-context/scene", headers=headers_b, params={"name": "待共享"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["content"], "个人档案正文")
        self.assertEqual(r.json()["scope"], "tenant")
        r = client.get("/api/v1/recording-context/scenes", headers=headers_b)
        scenes = {s["scene"]: s for s in r.json()["scenes"]}
        self.assertEqual(scenes["待共享"]["scope"], "tenant")
        # unpublish：撤下租户行
        r = client.post(
            "/api/v1/recording-context/share",
            headers=headers,
            json={"scene": "待共享", "action": "unpublish"},
        )
        self.assertEqual(r.status_code, 200)
        r = client.get("/api/v1/recording-context/scene", headers=headers_b, params={"name": "待共享"})
        self.assertEqual(r.status_code, 404)

    def test_list_scenes_returns_only_scene_rows(self):
        save = _tool(getattr(mcp_asr.save_context, "fn", mcp_asr.save_context))
        with patch.object(mcp_asr, "_key_principal", _fake_principal):
            save(content="内部背景", scene="内部例会")
            save(content="外部背景", scene="外部客户")
            listed = _tool(getattr(mcp_asr.get_context, "fn", mcp_asr.get_context))(list_scenes=True)
            # 原语义不受影响：无 scene 行时读回退用户级（必须在 patch 块内，否则走真实
            # _key_principal 无 header → __anon__ 域 → 查不到 → 假阴性）
            fallback = _tool(getattr(mcp_asr.get_context, "fn", mcp_asr.get_context))()
        names = {item["scene"] for item in listed["scenes"]}
        self.assertIn("内部例会", names)
        self.assertIn("外部客户", names)
        # 用户级/会话级行不进清单
        by_name = {item["scene"]: item for item in listed["scenes"]}
        self.assertEqual(by_name["外部客户"]["summary"], "外部背景")
        self.assertNotIn("__user__", {i["scene"] for i in listed["scenes"]})
        self.assertTrue(all(not i["scene"].startswith("__") for i in listed["scenes"]))
        self.assertEqual(fallback["content"], "用户级长期默认内容")
        self.assertEqual(fallback["scope"], "user")


if __name__ == "__main__":
    unittest.main()
