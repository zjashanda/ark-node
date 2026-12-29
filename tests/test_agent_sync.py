from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ark_node import agent_sync, context as context_mod  # noqa: E402
from ark_node import cli as cli_mod  # noqa: E402


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def sha(text: str) -> str:
    return agent_sync.sha256_text(text)


def make_layers(root: Path, version: str = "2.9.1", collide: bool = False) -> Path:
    l2 = "# L2\n\nrule two\n"
    l3 = "# L3\n\nrule three\n"
    write(root / "layers" / "l2.md", l2)
    write(root / "layers" / "l3.md", l3)
    exec_text = "# overlay exec\n"
    write(root / "layers" / "exec.md", exec_text)
    manifest = {
        "schema": "ark.noahsark-agent-layers.v1",
        "version": "v1.0.0",
        "layers": {
            "l2": {"uri": "l2.md", "sha256": sha(l2), "bytes": len(l2.encode())},
            "l3": {"uri": "l3.md", "sha256": sha(l3), "bytes": len(l3.encode())},
        },
        "overlays": {"exec": {"uri": "exec.md", "sha256": sha(exec_text), "bytes": len(exec_text.encode())}},
    }
    write(root / "layers" / "manifest.json", json.dumps(manifest))
    index = {
        "schema": "ark.noahsark-index.v2",
        "version": version,
        "git": {"repo": "zjashanda/ark-node", "commit": "deadbeef"},
        "agent_bootstrap": {"schema": "ark.agent-bootstrap.v1"},
        "agent_instruction_sync": {
            "schema": "ark.agent-instruction-sync.v1",
            "status": "available",
            "enforce": True,
            "manifest_uri": "layers/manifest.json",
        },
        "items": [],
    }
    write(root / "index.json", json.dumps(index))
    write(root / "index.md", "# index\n")
    return root / "index.json"


CURRENT = """<!-- TIER1:BEGIN -->
我是 pvm1005 的锦衣卫。
<!-- TIER1:END -->

<!-- ARK_RULES:BEGIN -->
<!-- ruleset 2.9.0 domains=generic l2=old l3=old -->
<!-- L2_BASE:BEGIN -->
old l2
<!-- L2_BASE:END -->
<!-- L3_SYSTEM:BEGIN -->
old l3
<!-- L3_SYSTEM:END -->
<!-- ARK_RULES:END -->
"""

LEGACY = """# Role: jinyiwei pvm1005

<!-- ARK_RULES:BEGIN -->
<!-- ruleset 2.9.0 domains=exec l2=old l3=old -->
<!-- L2_BASE:BEGIN -->
old l2
<!-- L2_BASE:END -->
<!-- L3_SYSTEM:BEGIN -->
old l3
<!-- L3_SYSTEM:END -->
<!-- ARK_RULES:END -->

<!-- ARK_LOCAL:BEGIN -->
port COM7 private note
<!-- ARK_LOCAL:END -->

<!-- ARK_ENDPOINTS:BEGIN -->
8090 endpoint note
<!-- ARK_ENDPOINTS:END -->
"""

LEGACY_TIER1 = (
    "<!-- TIER1:BEGIN -->\r\n"
    "# role\r\n"
    "\r\n"
    "## 自更新\r\n"
    "run 开头 GET noahsark/agent-rules.json，比对 ruleset 标记。\r\n"
    "\r\n"
    "## 文档读取门禁\r\n"
    "先读 longrun.md。\r\n"
    "<!-- TIER1:END -->\r\n"
)

TIER1_WITHOUT_LEGACY = (
    "<!-- TIER1:BEGIN -->\r\n"
    "# role\r\n"
    "\r\n"
    "## 角色与边界\r\n"
    "只执行本节点任务。\r\n"
    "\r\n"
    "## 文档读取门禁\r\n"
    "先读 longrun.md。\r\n"
    "<!-- TIER1:END -->\r\n"
)

TIER1_MANUAL_SELF_SYNC = (
    "<!-- TIER1:BEGIN -->\r\n"
    "# role\r\n"
    "\r\n"
    "## 自更新\r\n"
    "人工维护，不引用旧规则文件。\r\n"
    "\r\n"
    "## 文档读取门禁\r\n"
    "先读 longrun.md。\r\n"
    "<!-- TIER1:END -->\r\n"
)


class ContextTest(unittest.TestCase):
    def test_explicit_platform(self) -> None:
        ctx = context_mod.detect(
            explicit="platform",
            env={"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"},
        )
        self.assertEqual(ctx["context_kind"], "platform_agent")
        self.assertEqual(ctx["workspace_id"], "ws")

    def test_local(self) -> None:
        ctx = context_mod.detect(explicit="local", env={"ARK_SESSION_ID": "s1"})
        self.assertEqual(ctx["context_kind"], "local_session")

    def test_platform_missing_agent(self) -> None:
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.detect(explicit="platform", env={"ARK_WORKSPACE_ID": "ws"})
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_MISSING")

    def test_both_signals_ambiguous(self) -> None:
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.detect(
                env={"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag", "ARK_SESSION_ID": "s1"}
            )
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_explicit_platform_with_session_is_ambiguous(self) -> None:
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.detect(
                explicit="platform",
                env={
                    "ARK_WORKSPACE_ID": "ws",
                    "ARK_AGENT_ID": "ag",
                    "ARK_SESSION_ID": "s1",
                },
            )
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_platform_session_conflict_precedes_missing_ids(self) -> None:
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.detect(
                explicit="platform",
                env={"ARK_SESSION_ID": "s1"},
            )
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_explicit_and_env_context_kind_must_match(self) -> None:
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.detect(
                explicit="platform",
                env={
                    "ARK_CONTEXT_KIND": "local",
                    "ARK_WORKSPACE_ID": "ws",
                    "ARK_AGENT_ID": "ag",
                },
            )
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_require_local_rejects_platform_signals(self) -> None:
        self.assertEqual(
            context_mod.require_local(env={"ARK_SESSION_ID": "s1"}), "s1"
        )
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.require_local(env={"ARK_WORKSPACE_ID": "ws"})
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.require_local(env={"ARK_CONTEXT_KIND": "platform"})
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_local_with_workspace_ambiguous(self) -> None:
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.detect(
                explicit="local",
                env={"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag", "ARK_SESSION_ID": "s1"},
            )
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_no_signal_ambiguous(self) -> None:
        with self.assertRaises(context_mod.ContextError) as caught:
            context_mod.detect(env={})
        self.assertEqual(caught.exception.code, "BLOCKED_CONTEXT_AMBIGUOUS")


class RenderTest(unittest.TestCase):
    def render(self, version: str = "2.9.1", allow_repair: bool = False) -> tuple[str, dict]:
        return agent_sync.render_instructions(
            CURRENT,
            version=version,
            l2="# L2 new\n",
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            overlays={"exec": ("# overlay exec\n", "c" * 64)},
            allow_repair=allow_repair,
        )

    def test_tier1_preserved_and_rules_replaced(self) -> None:
        rendered, meta = self.render()
        self.assertIn("我是 pvm1005 的锦衣卫。", rendered)
        self.assertIn("ruleset 2.9.1", rendered)
        self.assertIn("L2 new", rendered)
        self.assertIn("OVERLAY_EXEC", rendered)
        self.assertNotIn("old l2", rendered)
        self.assertTrue(meta["tier1_preserved"])

    def test_legacy_visible_version_declaration_is_replaced(self) -> None:
        current = CURRENT.replace(
            "我是 pvm1005 的锦衣卫。",
            "我是 pvm1005 的锦衣卫。" + chr(10) + "按 NoahsArk 2.9.0 / Template 1.8.4 下执行。",
        )
        rendered, meta = agent_sync.render_instructions(
            current,
            version="2.9.1",
            l2="# L2 new\n",
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            legacy_compatible=True,
        )
        self.assertIn("当前 NoahsArk 体系下执行", rendered)
        self.assertNotIn("NoahsArk 2.9.0", rendered)
        self.assertNotIn("Template 1.8.4", rendered)
        self.assertTrue(meta["legacy_version_replaced"])
        self.assertEqual(meta["legacy_version_declarations"][0]["kind"], "noahsark_template_pair")

    def test_ark_rules_example_is_not_rewritten_and_render_is_idempotent(self) -> None:
        current = CURRENT.replace(
            "我是 pvm1005 的锦衣卫。",
            "我是 pvm1005 的锦衣卫。" + chr(10) + "按 NoahsArk 2.9.0 / Template 1.8.4 下执行。",
        )
        l2 = "# L2 new\n\n示例：NoahsArk 2.9.0 / Template 1.8.4\n"
        kwargs = dict(
            version="2.9.1",
            l2=l2,
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            legacy_compatible=True,
        )
        first, meta = agent_sync.render_instructions(current, **kwargs)
        second, second_meta = agent_sync.render_instructions(first, **kwargs)
        self.assertEqual(first, second)
        self.assertIn("当前 NoahsArk 体系下执行", first)
        self.assertIn("示例：NoahsArk 2.9.0 / Template 1.8.4", first)
        self.assertTrue(meta["legacy_version_replaced"])
        self.assertFalse(second_meta["legacy_version_replaced"])

    def test_render_description_rewrites_ruleset_and_index(self) -> None:
        current = (
            "\u7ed1\u5b9a pvm1005 \u7684\u9526\u8863\u536b\uff1b"
            "\u4f53\u7cfb\u89c4\u5219\u96c6 2026-12-04.7\uff08index 2.9.0\uff09\u3002"
        )
        rendered, meta = agent_sync.render_description(current, "2.9.1", "\u9526\u8863\u536b\u00b7pvm1005")
        self.assertIn("\u4f53\u7cfb\u89c4\u5219\u96c6 2.9.1", rendered)
        self.assertIn("index 2.9.1", rendered)
        self.assertNotIn("2026-12-04.7", rendered)
        self.assertTrue(meta["changed"])

    def test_render_description_appends_versions_when_missing(self) -> None:
        rendered, meta = agent_sync.render_description("\u53ea\u6267\u884c\u672c\u8282\u70b9\u4efb\u52a1\u3002", "2.9.1")
        self.assertIn("\u4f53\u7cfb\u89c4\u5219\u96c6 2.9.1", rendered)
        self.assertIn("index 2.9.1", rendered)
        self.assertTrue(meta["changed"])

    def test_missing_tier1_rejected(self) -> None:
        with self.assertRaises(agent_sync.SyncError) as caught:
            agent_sync.render_instructions(
                "no markers",
                version="2.9.1",
                l2="l2",
                l3="l3",
                l2_sha256="a" * 64,
                l3_sha256="b" * 64,
            )
        self.assertEqual(caught.exception.code, "UNSUPPORTED_AGENT_TEMPLATE")

    def test_legacy_platform_preserves_outside_ark_rules(self) -> None:
        rendered, meta = agent_sync.render_instructions(
            LEGACY,
            version="2.9.1",
            l2="# L2 new\n",
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
        )
        self.assertIn("# Role: jinyiwei pvm1005", rendered)
        self.assertIn("port COM7 private note", rendered)
        self.assertIn("8090 endpoint note", rendered)
        self.assertIn("<!-- ARK_LOCAL:BEGIN -->", rendered)
        self.assertIn("<!-- ARK_ENDPOINTS:BEGIN -->", rendered)
        self.assertIn("ruleset 2.9.1", rendered)
        self.assertNotIn("old l2", rendered)
        self.assertEqual(meta["preserved_kind"], "MIGRATED_TIER1")
        self.assertIn("<!-- TIER1:BEGIN -->", rendered)
        self.assertIn("<!-- TIER1:END -->", rendered)
        tier1 = agent_sync.extract_block(rendered, "TIER1") or ""
        tier1_body = tier1[
            len("<!-- TIER1:BEGIN -->\n") : -len("<!-- TIER1:END -->")
        ]
        self.assertEqual(
            tier1_body,
            agent_sync.preserved_region(LEGACY)[1],
        )

    def test_legacy_platform_tier1_migration_is_idempotent(self) -> None:
        kwargs = dict(
            version="2.9.1",
            l2="# L2 new\n",
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
        )
        first, first_meta = agent_sync.render_instructions(LEGACY, **kwargs)
        second, second_meta = agent_sync.render_instructions(first, **kwargs)
        self.assertEqual(first, second)
        self.assertTrue(first_meta["legacy_tier1_migrated"])
        self.assertNotIn("legacy_tier1_migrated", second_meta)

    def test_adopt_existing_wraps_whole_text(self) -> None:
        rendered, meta = agent_sync.render_instructions(
            "custom agent instructions",
            version="2.9.1",
            l2="l2",
            l3="l3",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            allow_adopt=True,
        )
        self.assertIn("<!-- TIER1:BEGIN -->", rendered)
        self.assertIn("custom agent instructions", rendered)
        self.assertTrue(meta["adopted_existing"])
        self.assertEqual(meta["preserved_kind"], "ADOPTED_TIER1")

    def test_empty_requires_adopt(self) -> None:
        with self.assertRaises(agent_sync.SyncError) as caught:
            agent_sync.render_instructions(
                "",
                version="2.9.1",
                l2="l2",
                l3="l3",
                l2_sha256="a" * 64,
                l3_sha256="b" * 64,
            )
        self.assertEqual(caught.exception.code, "EMPTY_AGENT_TEMPLATE")

    def test_empty_adopt_creates_generic_scaffold(self) -> None:
        rendered, meta = agent_sync.render_instructions(
            "",
            version="2.9.1",
            l2="l2",
            l3="l3",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            allow_adopt=True,
            agent_name="New Agent",
        )
        self.assertIn("New Agent", rendered)
        self.assertIn("tier1_source=generic", rendered)
        self.assertTrue(meta["generic_scaffold"])
        self.assertEqual(meta["preserved_kind"], "GENERIC_TIER1")

    def test_same_version_collision(self) -> None:
        with self.assertRaises(agent_sync.SyncError) as caught:
            self.render(version="2.9.0")
        self.assertEqual(caught.exception.code, "VERSION_COLLISION")

    def test_allow_repair(self) -> None:
        rendered, _ = self.render(version="2.9.0", allow_repair=True)
        self.assertIn("ruleset 2.9.0", rendered)

    def test_legacy_self_sync_removed_and_rest_preserved(self) -> None:
        rendered, meta = agent_sync.render_instructions(
            LEGACY_TIER1,
            version="2.9.2",
            l2="# L2 new\n",
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            migrate_legacy_self_sync=True,
        )
        tier1 = agent_sync.extract_block(rendered, "TIER1")
        self.assertIsNotNone(tier1)
        assert tier1 is not None
        self.assertNotIn("自更新", tier1)
        self.assertNotIn("agent-rules.json", tier1)
        self.assertIn("## 文档读取门禁\r\n先读 longrun.md。\r\n", tier1)
        self.assertTrue(meta["legacy_self_sync_present"])
        self.assertTrue(meta["legacy_self_sync_removed"])
        self.assertFalse(meta["legacy_self_sync_pending"])

    def test_no_legacy_section_keeps_other_headings(self) -> None:
        rendered, meta = agent_sync.render_instructions(
            TIER1_WITHOUT_LEGACY,
            version="2.9.2",
            l2="# L2 new\n",
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            migrate_legacy_self_sync=True,
        )
        self.assertIn("## 角色与边界", rendered)
        self.assertIn("## 文档读取门禁", rendered)
        self.assertFalse(meta["legacy_self_sync_present"])
        self.assertFalse(meta["legacy_self_sync_removed"])

    def test_self_sync_without_agent_rules_is_not_removed(self) -> None:
        rendered, meta = agent_sync.render_instructions(
            TIER1_MANUAL_SELF_SYNC,
            version="2.9.2",
            l2="# L2 new\n",
            l3="# L3 new\n",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            migrate_legacy_self_sync=True,
        )
        self.assertIn("人工维护，不引用旧规则文件。", rendered)
        self.assertTrue(meta["legacy_self_sync_present"])
        self.assertFalse(meta["legacy_self_sync_removed"])
        self.assertFalse(meta["legacy_self_sync_pending"])

class RepoGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repos = self.root / "repos"
        self.repos.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_repo(self, name: str) -> str:
        path = self.repos / name
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(
            ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "init", "-q"],
            check=True,
        )
        return subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_repo_ok_and_stale(self) -> None:
        head = self.make_repo("ark-kb")
        index = {"items": [{"id": "git.ark-kb", "kind": "git", "source_commit": head}]}
        gate = agent_sync.repo_gate(index, self.repos, required=["ark-kb"])
        self.assertEqual(gate["repos"]["ark-kb"]["status"], "OK")
        self.assertEqual(gate["blockers"], [])

        index["items"][0]["commit"] = "0" * 40
        gate = agent_sync.repo_gate(index, self.repos, required=["ark-kb"])
        self.assertEqual(gate["repos"]["ark-kb"]["status"], "STALE")
        self.assertEqual(gate["blockers"][0]["code"], "BLOCKED_STALE_REPO")

    def test_repo_missing(self) -> None:
        index = {"items": [{"id": "git.ark-kb", "kind": "git", "commit": "a" * 40}]}
        gate = agent_sync.repo_gate(index, self.repos, required=["ark-kb"])
        self.assertEqual(gate["repos"]["ark-kb"]["status"], "missing")

    def test_repo_package_stamp_with_utf8_bom_is_aligned(self) -> None:
        head = self.make_repo("ark-kb")
        (self.repos / "ark-kb" / ".ark_version").write_text(
            f"{head} 2.9.43\n", encoding="utf-8-sig"
        )
        index = {"items": [{"id": "git.ark-kb", "kind": "git", "source_commit": head}]}
        gate = agent_sync.repo_gate(index, self.repos, required=["ark-kb"])
        self.assertEqual(gate["repos"]["ark-kb"]["status"], "OK")
        self.assertEqual(gate["blockers"], [])


class PlatformSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.index = make_layers(self.root)
        self.receipts = self.root / "receipts"
        self.backups = self.root / "backups"
        self.state = {
            "instructions": CURRENT,
            "description": "\u7ed1\u5b9a pvm1005\uff1b\u4f53\u7cfb\u89c4\u5219\u96c6 2026-12-04.7\uff08index 2.9.0\uff09\u3002",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def args(self, apply: bool = True) -> object:
        return mock.Mock(
            mode="platform",
            apply=apply,
            workspace_id="ws",
            agent_id="ag",
            run_id=None,
            index_uri=str(self.index),
            agent_dir=None,
            repos_root=str(self.root / "repos"),
            skip_repos=True,
            receipt_dir=str(self.receipts),
            backup_dir=str(self.backups),
            multica_bin="multica",
            timeout=5.0,
            retries=2,
            allow_repair=False,
            strict_template=False,
            adopt_existing=False,
            migrate_legacy_self_sync=False,
        )

    def fake_get(self, *_args, **_kwargs) -> dict:
        return {
            "id": "ag",
            "name": "test",
            "instructions": self.state["instructions"],
            "description": self.state["description"],
        }

    def fake_update(self, _bin, _ws, _agent, text, _timeout=None, _retries=None,
                    description=None, **_kwargs) -> None:
        self.state["instructions"] = text
        if description is not None:
            self.state["description"] = description

    def test_check_does_not_write(self) -> None:
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            update = mock.Mock(side_effect=self.fake_update)
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", update):
                    code = agent_sync.sync_platform(self.args(apply=False))
        self.assertEqual(code, 0)
        self.assertFalse(update.called)
        self.assertIn("2.9.0", self.state["instructions"])

    def test_check_already_current_reports_changed_false(self) -> None:
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    self.assertEqual(agent_sync.sync_platform(self.args(apply=True)), 0)

            output = io.StringIO()
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    with contextlib.redirect_stdout(output):
                        code = agent_sync.sync_platform(self.args(apply=False))

        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(payload["skip"])
        self.assertEqual(payload["mode"], "check")
        self.assertIs(payload["changed"], False)

    def test_apply_preserves_tier1(self) -> None:
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    code = agent_sync.sync_platform(self.args(apply=True))
        self.assertEqual(code, 0)
        self.assertIn("我是 pvm1005 的锦衣卫。", self.state["instructions"])
        self.assertIn("ruleset 2.9.1", self.state["instructions"])
        self.assertTrue(any(self.receipts.rglob("*.json")))

    def test_apply_updates_stale_description_ruleset(self) -> None:
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    code = agent_sync.sync_platform(self.args(apply=True))
        self.assertEqual(code, 0)
        self.assertIn("\u4f53\u7cfb\u89c4\u5219\u96c6 2.9.1", self.state["description"])
        self.assertIn("index 2.9.1", self.state["description"])
        self.assertNotIn("2026-12-04.7", self.state["description"])

    def test_description_only_change_is_not_skipped(self) -> None:
        # First apply makes instructions current; then make only description stale.
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    code = agent_sync.sync_platform(self.args(apply=True))
        self.assertEqual(code, 0)
        self.state["description"] = (
            "\u7ed1\u5b9a pvm1005\uff1b\u4f53\u7cfb\u89c4\u5219\u96c6 2026-12-04.7"
            "\uff08index 2.9.1\uff09\u3002"
        )
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    code = agent_sync.sync_platform(self.args(apply=True))
        self.assertEqual(code, 0)
        self.assertIn("\u4f53\u7cfb\u89c4\u5219\u96c6 2.9.1", self.state["description"])
        self.assertNotIn("2026-12-04.7", self.state["description"])

    def test_planned_status_blocks_apply(self) -> None:
        index = json.loads(self.index.read_text(encoding="utf-8"))
        index["agent_instruction_sync"]["status"] = "planned"
        self.index.write_text(json.dumps(index), encoding="utf-8")
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with self.assertRaises(agent_sync.SyncError) as caught:
                agent_sync.sync_platform(self.args(apply=True))
        self.assertEqual(caught.exception.code, "BLOCKED_SYNC_PLANNED")

    def test_apply_blocks_unmigrated_legacy_tier1_in_strict_mode(self) -> None:
        self.state["instructions"] = LEGACY_TIER1
        args = self.args(apply=True)
        args.strict_template = True
        args.migrate_legacy_self_sync = False
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with self.assertRaises(agent_sync.SyncError) as caught:
                    agent_sync.sync_platform(args)
        self.assertEqual(caught.exception.code, "BLOCKED_LEGACY_SELF_SYNC")

    def test_apply_migrates_legacy_tier1(self) -> None:
        self.state["instructions"] = LEGACY_TIER1
        args = self.args(apply=True)
        args.migrate_legacy_self_sync = True
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    code = agent_sync.sync_platform(args)
        self.assertEqual(code, 0)
        self.assertNotIn("agent-rules.json", self.state["instructions"])
        self.assertIn("## 文档读取门禁", self.state["instructions"])
        self.assertIn("ruleset 2.9.1", self.state["instructions"])

    def test_default_compatibility_adopts_markerless_and_skips_repo_gate(self) -> None:
        self.state["instructions"] = (
            "# Legacy Mika\n\n"
            "Keep this role text.\n\n"
            "## 自更新\n"
            "GET noahsark/agent-rules.json every run.\n"
        )
        args = self.args(apply=True)
        args.skip_repos = False
        args.repos_root = None
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"}, clear=False):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(agent_sync, "multica_update", self.fake_update):
                    code = agent_sync.sync_platform(args)
        self.assertEqual(code, 0)
        self.assertIn("<!-- TIER1:BEGIN -->", self.state["instructions"])
        self.assertIn("Legacy Mika", self.state["instructions"])
        self.assertIn("<!-- ARK_RULES:BEGIN -->", self.state["instructions"])
        self.assertNotIn("agent-rules.json", self.state["instructions"])
        receipts = list(self.receipts.rglob("*.json"))
        self.assertTrue(receipts)
        receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
        self.assertEqual(receipt["repo_gate"], "NA-REPO-NOT-APPLICABLE")
        self.assertTrue(receipt["adopted_existing"])
        self.assertTrue(receipt["legacy_self_sync_removed"])

    def test_readback_mismatch_rolls_back_and_writes_failed_receipt(self) -> None:
        original_description = self.state["description"]

        def update_with_drift(_bin, _ws, _agent, text, _timeout=None, _retries=None,
                              description=None, **_kwargs) -> None:
            self.state["instructions"] = text
            if description is not None:
                self.state["description"] = (
                    description if text == CURRENT else description + " drift"
                )

        args = self.args(apply=True)
        args.retries = 1
        output = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"},
            clear=False,
        ):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(
                    agent_sync, "multica_update", update_with_drift
                ):
                    with contextlib.redirect_stdout(output):
                        code = agent_sync.run(args)
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(payload["code"], "READBACK_MISMATCH")
        self.assertEqual(self.state["instructions"], CURRENT)
        self.assertEqual(self.state["description"], original_description)
        self.assertEqual(payload["rollback"]["status"], "RESTORED")
        receipt = json.loads(
            (self.receipts / "ws" / "ag" / "latest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(receipt["status"], "FAILED")
        self.assertEqual(receipt["error"]["code"], "READBACK_MISMATCH")
        self.assertEqual(receipt["blockers"][0]["stage"], "readback")
        self.assertEqual(receipt["rollback"]["status"], "RESTORED")
        self.assertFalse(receipt["instructions_updated"])
        self.assertFalse(receipt["description_updated"])

    def test_rollback_failure_is_not_reported_as_success(self) -> None:
        def update_always_drifts(_bin, _ws, _agent, text, _timeout=None,
                                 _retries=None, description=None, **_kwargs) -> None:
            self.state["instructions"] = text
            if description is not None:
                self.state["description"] = description + " drift"

        args = self.args(apply=True)
        args.retries = 1
        output = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {"ARK_WORKSPACE_ID": "ws", "ARK_AGENT_ID": "ag"},
            clear=False,
        ):
            with mock.patch.object(agent_sync, "multica_get", self.fake_get):
                with mock.patch.object(
                    agent_sync, "multica_update", update_always_drifts
                ):
                    with contextlib.redirect_stdout(output):
                        code = agent_sync.run(args)
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(payload["code"], "ROLLBACK_FAILED")
        receipt = json.loads(
            (self.receipts / "ws" / "ag" / "latest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(receipt["status"], "FAILED")
        self.assertEqual(receipt["error"]["code"], "ROLLBACK_FAILED")
        self.assertEqual(receipt["rollback"]["status"], "FAILED")
        self.assertIn("message_zh", receipt["error"])


class MulticaUpdateHttpTest(unittest.TestCase):
    def test_long_instructions_use_json_put_without_argv(self) -> None:
        seen: dict[str, object] = {}
        instructions = "角色正文和 lstest 门禁。\n" * 4000

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, *_args):
                return b"{}"

        def fake_urlopen(request, timeout):
            seen["request"] = request
            seen["timeout"] = timeout
            return Response()

        with mock.patch.object(
            agent_sync,
            "_multica_api_auth",
            return_value=("https://platform.example", "secret-token"),
        ):
            with mock.patch.object(
                agent_sync.urllib.request, "urlopen", side_effect=fake_urlopen
            ):
                agent_sync.multica_update(
                    "multica",
                    "workspace-1",
                    "agent-1",
                    instructions,
                    timeout=30,
                    retries=1,
                    description="agent description",
                )

        request = seen["request"]
        self.assertEqual(request.get_method(), "PUT")
        self.assertEqual(request.full_url, "https://platform.example/api/agents/agent-1")
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(headers["x-workspace-id"], "workspace-1")
        self.assertEqual(headers["authorization"], "Bearer secret-token")
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["instructions"], instructions)
        self.assertEqual(payload["description"], "agent description")
        self.assertNotIn(b"secret-token", request.data)

    def test_missing_multica_config_blocks_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            missing = Path(raw) / "missing.json"
            with mock.patch.dict(os.environ, {"MULTICA_CONFIG": str(missing)}, clear=False):
                with mock.patch.object(agent_sync.urllib.request, "urlopen") as urlopen:
                    with self.assertRaises(agent_sync.SyncError) as caught:
                        agent_sync.multica_update(
                            "multica", "workspace-1", "agent-1", "text", 30, 1
                        )
        self.assertEqual(caught.exception.code, "BLOCKED_MULTICA_AUTH")
        urlopen.assert_not_called()


class LegacyCompatibilityRenderTest(unittest.TestCase):
    def render(self, text: str, **kwargs):
        return agent_sync.render_instructions(
            text,
            version="2.9.1",
            l2="l2",
            l3="l3",
            l2_sha256="a" * 64,
            l3_sha256="b" * 64,
            **kwargs,
        )

    def test_legacy_authority_removed_when_role_remains(self) -> None:
        role = "Role paragraph that is deliberately long enough to survive migration. " * 3
        source = (
            "# Role\n\n"
            + role
            + "\n\n## NoahsArk 当前唯一有效体系（index 2.5.6）\n"
            "old contract\n"
        )
        rendered, meta = self.render(
            source, allow_adopt=True, legacy_compatible=True
        )
        self.assertIn(role.strip(), rendered)
        self.assertNotIn("当前唯一有效体系", rendered)
        self.assertTrue(meta["legacy_authority_removed"])

    def test_old_mika_keeps_short_role_and_removes_legacy_sections(self) -> None:
        source = (
            "# Mika\n\n"
            "负责工作区协调。\n\n"
            "## 自更新\n"
            "GET noahsark/agent-rules.json every run.\n\n"
            "## NoahsArk 体系最新契约（2026-11-20 · index 2.5.7）\n"
            "stale contract\n\n"
            "## 角色与边界\n"
            "- 不跨工作区执行。\n"
        )
        rendered, meta = self.render(
            source,
            allow_adopt=True,
            legacy_compatible=True,
            agent_name="Mika",
            agent_description="工作区 Chief of Staff",
        )
        self.assertIn("负责工作区协调。", rendered)
        self.assertIn("## 角色与边界", rendered)
        self.assertIn("不跨工作区执行。", rendered)
        self.assertNotIn("agent-rules.json", rendered)
        self.assertNotIn("NoahsArk 体系最新契约", rendered)
        self.assertTrue(meta["legacy_self_sync_removed"])
        self.assertTrue(meta["legacy_authority_removed"])
        self.assertFalse(meta["legacy_authority_role_stub_inserted"])

    def test_legacy_authority_kept_when_it_is_the_only_role(self) -> None:
        source = "## NoahsArk 体系最新契约（2026-11-20 · index 2.5.7）\nold contract\n"
        rendered, meta = self.render(
            source, allow_adopt=True, legacy_compatible=True
        )
        self.assertIn("NoahsArk 体系最新契约", rendered)
        self.assertTrue(meta["legacy_authority_present"])
        self.assertTrue(meta["legacy_authority_kept_due_to_role"])
        self.assertFalse(meta["legacy_authority_removed"])

    def test_legacy_authority_replaced_with_role_stub(self) -> None:
        source = (
            "## NoahsArk \u4f53\u7cfb\u6700\u65b0\u5951\u7ea6"
            "\uff082026-11-20 \u00b7 index 2.5.7\uff09\n"
            "old contract\n"
        )
        rendered, meta = self.render(
            source,
            allow_adopt=True,
            legacy_compatible=True,
            agent_name="Mika",
            agent_description="Chief of Staff",
        )
        self.assertNotIn("NoahsArk", rendered)
        self.assertIn("# Mika", rendered)
        self.assertIn("Chief of Staff", rendered)
        self.assertTrue(meta["legacy_authority_removed"])
        self.assertTrue(meta["legacy_authority_role_stub_inserted"])
        self.assertFalse(meta["legacy_authority_kept_due_to_role"])

    def test_bracketed_snapshot_removed_when_role_remains(self) -> None:
        role = "Role paragraph that is deliberately long enough to survive migration. " * 3
        source = (
            role
            + "\n\n\u3010\u5f53\u524d\u4f53\u7cfb\u4f9d\u636e"
            "\uff082026-12-08 \u66f4\u65b0\uff09\u3011\n"
            "\u552f\u4e00\u5165\u53e3 index 2.9.0\n\n"
            "\u3010\u89d2\u8272\u4e0e\u8fb9\u754c\u3011\nkeep this rule\n"
        )
        rendered, meta = self.render(
            source, allow_adopt=True, legacy_compatible=True
        )
        self.assertIn(role.strip(), rendered)
        self.assertNotIn("2.9.0", rendered)
        self.assertIn("keep this rule", rendered)
        self.assertTrue(meta["legacy_authority_removed"])

    def test_generic_role_heading_is_not_mistaken_for_old_contract(self) -> None:
        source = (
            "# Role\n\n"
            "## NoahsArk 体系与职责\n"
            "This role paragraph must survive migration and remains owned by the agent.\n"
        )
        rendered, meta = self.render(
            source, allow_adopt=True, legacy_compatible=True
        )
        self.assertIn("## NoahsArk 体系与职责", rendered)
        self.assertIn("must survive migration", rendered)
        self.assertFalse(meta["legacy_authority_removed"])

    def test_overlapping_authority_sections_do_not_eat_trailing_role(self) -> None:
        source = (
            "# Role\n\n"
            "## NoahsArk 体系最新契约（index 2.5.7）\n"
            "old contract\n\n"
            "【当前体系依据（index 2.5.7）】\n"
            "old snapshot\n\n"
            "## Role tail\n\n"
            "tail content must survive\n"
        )
        rendered, meta = self.render(
            source, allow_adopt=True, legacy_compatible=True
        )
        self.assertNotIn("2.5.7", rendered)
        self.assertIn("## Role tail", rendered)
        self.assertIn("tail content must survive", rendered)
        self.assertTrue(meta["legacy_authority_removed"])

    def test_self_sync_only_legacy_gets_role_stub(self) -> None:
        source = (
            "## 自更新\n"
            "run GET noahsark/agent-rules.json and compare ruleset\n"
        )
        rendered, meta = self.render(
            source,
            allow_adopt=True,
            legacy_compatible=True,
            agent_name="Mika",
            agent_description="Chief of Staff",
        )
        self.assertIn("# Mika", rendered)
        self.assertIn("Chief of Staff", rendered)
        self.assertNotIn("agent-rules.json", rendered)
        self.assertTrue(meta["legacy_self_sync_role_stub_inserted"])

    def test_role_stub_drops_stale_version_from_description(self) -> None:
        source = "## NoahsArk 体系最新契约（index 2.5.7）\nold contract\n"
        rendered, _ = self.render(
            source,
            allow_adopt=True,
            legacy_compatible=True,
            agent_name="Mika",
            agent_description="绑定 pvm1003；体系规则集 2.5.7（index 2.5.7）。",
        )
        self.assertIn("# Mika", rendered)
        self.assertIn("绑定 pvm1003", rendered)
        self.assertNotIn("2.5.7", rendered)

    def test_empty_not_created_by_compatibility(self) -> None:
        with self.assertRaises(agent_sync.SyncError) as caught:
            self.render("", allow_adopt=False, legacy_compatible=True)
        self.assertEqual(caught.exception.code, "EMPTY_AGENT_TEMPLATE")

    def test_adoption_preserves_legacy_whitespace(self) -> None:
        source = "  leading\n\nrole body\n\n"
        rendered, _ = self.render(source, allow_adopt=True)
        self.assertIn(source[:-1], rendered)

    def test_strict_template_keeps_markerless_rejection(self) -> None:
        with self.assertRaises(agent_sync.SyncError) as caught:
            self.render("markerless role", allow_adopt=False, legacy_compatible=False)
        self.assertEqual(caught.exception.code, "UNSUPPORTED_AGENT_TEMPLATE")


class TemplatePolicyTest(unittest.TestCase):
    def test_default_is_legacy_compatible(self) -> None:
        args = mock.Mock(strict_template=False)
        self.assertEqual(agent_sync.template_policy(args), (False, True, True))

    def test_strict_requires_explicit_flags(self) -> None:
        args = mock.Mock(
            strict_template=True,
            adopt_existing=False,
            migrate_legacy_self_sync=False,
        )
        self.assertEqual(agent_sync.template_policy(args), (False, False, False))


class LocalFailureReceiptTest(unittest.TestCase):
    def test_repo_gate_failure_writes_failed_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            index = make_layers(root)
            agent_dir = root / "agent"
            args = mock.Mock(
                mode="local",
                apply=True,
                agent_dir=str(agent_dir),
                index_uri=str(index),
                repos_root=str(root / "missing-repos"),
                skip_repos=False,
                required_repos="ark-kb",
                receipt_dir=str(root / "receipts"),
                backup_dir=str(root / "backups"),
                session_id="s1",
                skip_receipt=False,
                timeout=5.0,
                retries=1,
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = agent_sync.run(args)
            payload = json.loads(output.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(payload["status"], "FAILED")
            receipt = json.loads(
                (agent_dir / "sync-receipt.json").read_text(encoding="utf-8")
            )
            self.assertEqual(receipt["status"], "FAILED")
            self.assertEqual(receipt["execution_context"], "local_session")
            self.assertEqual(receipt["error"]["code"], "BLOCKED_REPO_UNPINNED")
            self.assertTrue(receipt["blockers"])
            self.assertEqual(receipt["blockers"][0]["stage"], "repo_gate")

    def test_local_write_failure_rolls_back_and_reports_it(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            index = make_layers(root)
            agent_dir = root / "agent"
            agent_dir.mkdir()
            agent_path = agent_dir / "agent.md"
            agent_path.write_text("ORIGINAL LOCAL ROLE\n", encoding="utf-8")
            args = mock.Mock(
                mode="local",
                apply=True,
                agent_dir=str(agent_dir),
                index_uri=str(index),
                skip_repos=True,
                receipt_dir=str(root / "receipts"),
                backup_dir=str(root / "backups"),
                session_id="session-test",
                skip_receipt=False,
                timeout=5.0,
                retries=1,
                node="test-node",
                runtime="test-runtime",
                local_platform="codex",
            )
            real_write_json = agent_sync.bootstrap.util.atomic_write_json
            failed_once = {"value": False}

            def fail_first_receipt_write(path, payload, mode=0o600):
                if Path(path).name == "sync-receipt.json" and not failed_once["value"]:
                    failed_once["value"] = True
                    raise OSError("simulated receipt write failure")
                return real_write_json(path, payload, mode)

            output = io.StringIO()
            with mock.patch.object(
                agent_sync.bootstrap.util,
                "atomic_write_json",
                side_effect=fail_first_receipt_write,
            ):
                with contextlib.redirect_stdout(output):
                    code = agent_sync.run(args)
            payload = json.loads(output.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(payload["code"], "FAILED_LOCAL_BOOTSTRAP")
            self.assertEqual(
                agent_path.read_text(encoding="utf-8"), "ORIGINAL LOCAL ROLE\n"
            )
            self.assertFalse((agent_dir / "session.json").exists())
            receipt = json.loads(
                (agent_dir / "sync-receipt.json").read_text(encoding="utf-8")
            )
            self.assertEqual(receipt["status"], "FAILED")
            self.assertEqual(receipt["error"]["code"], "FAILED_LOCAL_BOOTSTRAP")
            self.assertEqual(receipt["rollback"]["status"], "RESTORED")

    def test_local_mode_rejects_platform_environment(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / "agent"
            args = mock.Mock(
                mode="local",
                apply=True,
                agent_dir=str(agent_dir),
                index_uri=str(root / "index.json"),
                skip_repos=True,
                receipt_dir=str(root / "receipts"),
                backup_dir=str(root / "backups"),
                session_id="session-test",
                skip_receipt=False,
                timeout=5.0,
                retries=1,
            )
            output = io.StringIO()
            with mock.patch.dict(
                os.environ, {"ARK_WORKSPACE_ID": "ws"}, clear=False
            ):
                with contextlib.redirect_stdout(output):
                    code = agent_sync.run(args)
            payload = json.loads(output.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(payload["code"], "BLOCKED_CONTEXT_AMBIGUOUS")
            receipt = json.loads(
                (agent_dir / "sync-receipt.json").read_text(encoding="utf-8")
            )
            self.assertEqual(receipt["status"], "FAILED")
            self.assertEqual(receipt["execution_context"], "local_session")
            self.assertEqual(receipt["error"]["code"], "BLOCKED_CONTEXT_AMBIGUOUS")


class CliCheckAliasTest(unittest.TestCase):
    def test_check_is_read_only_alias(self) -> None:
        with mock.patch("ark_node.agent_sync.run", return_value=0) as run:
            code = cli_mod.main(
                [
                    "agent-sync",
                    "--mode",
                    "platform",
                    "--check",
                    "--workspace-id",
                    "ws",
                    "--agent-id",
                    "ag",
                ]
            )
        self.assertEqual(code, 0)
        parsed = run.call_args.args[0]
        self.assertTrue(parsed.check)
        self.assertFalse(parsed.apply)

    def test_check_and_apply_are_rejected_together(self) -> None:
        with mock.patch("ark_node.agent_sync.run") as run:
            code = cli_mod.main(
                [
                    "agent-sync",
                    "--mode",
                    "platform",
                    "--check",
                    "--apply",
                    "--workspace-id",
                    "ws",
                    "--agent-id",
                    "ag",
                ]
            )
        self.assertEqual(code, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
