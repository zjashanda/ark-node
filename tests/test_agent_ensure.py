"""PRD-0045 `ark-node agent ensure` 的本地回归测试（纯本地，不联网）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ark_node import agent_ensure, agent_sync, cli as cli_mod  # noqa: E402

L2_TEXT = "# L2\n\nrule two\n"
L3_TEXT = "# L3\n\nrule three\n"
BASE = """<!-- TIER1:BEGIN -->
我是测试节点智能体。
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
ENSURE = {
    "schema": "ark.agent-ensure.v1",
    "receipt_schema": "ark.agent-onboarding.v1",
    "required_markers": ["TIER1", "ARK_RULES", "L2_BASE", "L3_SYSTEM"],
    "require_runtime": True,
    "role_policies": {
        "jinyiwei": {
            "repo_gate_required": True,
            "required_repos": ["ark-kb", "ark-node", "lstest", "burner"],
            "runtime_required": True,
            "service_capabilities_required": False,
        }
    },
    "service_capabilities": {"required_protocol": "2.0.0"},
}


@contextlib.contextmanager
def no_ark_env():
    saved = {key: os.environ[key] for key in list(os.environ) if key.startswith("ARK_")}
    for key in saved:
        del os.environ[key]
    try:
        yield
    finally:
        os.environ.update(saved)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def sha(text: str) -> str:
    return agent_sync.sha256_text(text)


def make_index(root: Path, version: str = "2.9.1", ensure: dict | None = ENSURE) -> Path:
    write(root / "layers" / "l2.md", L2_TEXT)
    write(root / "layers" / "l3.md", L3_TEXT)
    manifest = {
        "schema": "ark.noahsark-agent-layers.v1",
        "version": "v1.0.0",
        "layers": {
            "l2": {"uri": "l2.md", "sha256": sha(L2_TEXT), "bytes": len(L2_TEXT.encode())},
            "l3": {"uri": "l3.md", "sha256": sha(L3_TEXT), "bytes": len(L3_TEXT.encode())},
        },
        "overlays": {},
    }
    write(root / "layers" / "manifest.json", json.dumps(manifest))
    sync = {
        "schema": "ark.agent-instruction-sync.v1",
        "status": "available",
        "enforce": True,
        "manifest_uri": "layers/manifest.json",
    }
    if ensure is not None:
        sync["ensure"] = ensure
    index = {
        "schema": "ark.noahsark-index.v2",
        "version": version,
        "git": {"repo": "zjashanda/ark-node", "commit": "deadbeef"},
        "agent_instruction_sync": sync,
        "items": [],
    }
    write(root / "index.json", json.dumps(index))
    return root / "index.json"


def render_ref(text: str, version: str = "2.9.1") -> str:
    rendered, _ = agent_sync.render_instructions(
        text,
        version=version,
        l2=L2_TEXT,
        l3=L3_TEXT,
        l2_sha256=sha(L2_TEXT),
        l3_sha256=sha(L3_TEXT),
        overlays={},
    )
    return rendered


CANONICAL = render_ref(BASE)
CANONICAL_DESC = agent_sync.render_description("", "2.9.1", "test-agent")[0]


class EnsureTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.index = make_index(self.root)
        self.receipts = self.root / "receipts"
        self.backups = self.root / "backups"

    def args(
        self,
        *,
        apply: bool = False,
        create: bool = False,
        agent_id: str | None = "ag",
        agent_name: str | None = None,
        context: str | None = None,
        session_id: str | None = None,
        agent_dir: str | None = None,
        workspace_id: str | None = "ws",
    ) -> object:
        argv = [
            "agent",
            "ensure",
            "--index-uri",
            str(self.index),
            "--skip-workspace-sync",
            "--multica-bin",
            "multica",
            "--timeout",
            "2",
            "--retries",
            "1",
            "--receipt-dir",
            str(self.receipts),
            "--backup-dir",
            str(self.backups),
        ]
        if workspace_id:
            argv += ["--workspace-id", workspace_id]
        if context:
            argv += ["--context", context]
        if agent_id:
            argv += ["--agent-id", agent_id]
        if agent_name:
            argv += ["--agent-name", agent_name]
        if session_id:
            argv += ["--session-id", session_id]
        if agent_dir:
            argv += ["--agent-dir", agent_dir]
        if apply:
            argv += ["--apply"]
        if create:
            argv += ["--create"]
        return cli_mod.build_parser().parse_args(argv)

    def run_ensure(self, args: object) -> tuple[int, dict]:
        output = io.StringIO()
        gate = {"scope": "EXPLICIT", "repos": {}, "blockers": []}

        def fake_runtime_check(_args, _ctx, _policy):
            result = {
                "status": "PASS",
                "ok": True,
                "import_checks": "OK",
                "pip_check": "OK",
                "runtime_version": "test-runtime",
            }
            setattr(_args, "_runtime_check", result)
            return result

        with no_ark_env(), contextlib.redirect_stdout(output), mock.patch.object(
            agent_ensure.agent_sync, "platform_repo_gate", return_value=gate
        ), mock.patch.object(
            agent_ensure, "_record_runtime_check", side_effect=fake_runtime_check
        ):
            code = agent_ensure.run(args)
        return code, json.loads(output.getvalue())


class EnsureFlowTest(EnsureTestBase):
    def test_workspace_sync_defaults_to_workspace_repos_root(self) -> None:
        args = self.args()
        args.skip_repos = False
        args.skip_workspace_sync = False
        args.repos_root = None
        policy = agent_ensure._role_policy(args, ENSURE)
        report = {"ok": True, "repos": {}}
        with mock.patch.object(agent_ensure.util, "workspace_root", return_value=self.root), mock.patch.object(
            agent_ensure.workspace_sync, "sync_many", return_value=report
        ) as sync:
            result = agent_ensure._sync_workspace(args, policy)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(sync.call_args.kwargs["repos_root"], (self.root / "repos").resolve())
        self.assertEqual(args.repos_root, str((self.root / "repos").resolve()))

    def test_apply_blocks_when_workspace_sync_fails(self) -> None:
        args = self.args(apply=True)
        args.skip_workspace_sync = False
        args.repos_root = str(self.root / "repos")
        report = {"ok": False, "code": "BLOCKED_WORKSPACE_SYNC", "repos": {}}
        agent = {
            "id": "ag",
            "name": "test-agent",
            "instructions": CANONICAL,
            "description": CANONICAL_DESC,
            "runtime_id": "rt-1",
        }
        with mock.patch.object(agent_ensure, "find_agent", return_value=agent), mock.patch.object(
            agent_ensure.workspace_sync, "sync_many", return_value=report
        ):
            code, payload = self.run_ensure(args)
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "BLOCKED_WORKSPACE_SYNC")

    def test_existing_unchanged_returns_complete(self) -> None:
        agent = {
            "id": "ag",
            "name": "test-agent",
            "instructions": CANONICAL,
            "description": CANONICAL_DESC,
            "runtime_id": "rt-1",
        }
        with mock.patch.object(agent_ensure, "find_agent", return_value=agent), mock.patch.object(
            agent_sync, "multica_update"
        ) as update:
            code, payload = self.run_ensure(self.args(apply=False))
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "COMPLETE")
        self.assertEqual(payload["operation"], "unchanged")
        update.assert_not_called()

    def test_missing_agent_dry_run_is_preview_only(self) -> None:
        with mock.patch.object(agent_ensure, "find_agent", return_value=None), mock.patch.object(
            agent_ensure, "create_agent"
        ) as create, mock.patch.object(agent_sync, "multica_update") as update:
            code, payload = self.run_ensure(self.args(apply=False, agent_id=None, agent_name="new-agent"))
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "PREVIEW")
        self.assertEqual(payload["operation"], "create")
        create.assert_not_called()
        update.assert_not_called()

    def test_apply_without_create_is_gated(self) -> None:
        with mock.patch.object(agent_ensure, "find_agent", return_value=None), mock.patch.object(
            agent_ensure, "create_agent"
        ) as create:
            code, payload = self.run_ensure(self.args(apply=True, create=False, agent_id=None, agent_name="new-agent"))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "FAILED")
        self.assertEqual(payload["error"]["code"], "BLOCKED_APPROVAL_REQUIRED")
        create.assert_not_called()

    def test_create_without_apply_is_preview(self) -> None:
        with mock.patch.object(agent_ensure, "find_agent", return_value=None), mock.patch.object(
            agent_ensure, "create_agent"
        ) as create:
            code, payload = self.run_ensure(self.args(apply=False, create=True, agent_id=None, agent_name="new-agent"))
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "PREVIEW")
        create.assert_not_called()

    def test_create_with_apply_creates_then_writes_full_instructions(self) -> None:
        created_placeholder = {"id": "new-id", "name": "new-agent", "runtime_id": "rt-9"}
        self.state: dict[str, object] = {}

        def fake_update(_bin, _ws, agent_id, text, _timeout=None, _retries=None, description=None):
            self.state["id"] = agent_id
            self.state["text"] = text
            self.state["desc"] = description

        def fake_get(*_args, **_kwargs):
            return {
                "id": self.state["id"],
                "name": "new-agent",
                "instructions": self.state["text"],
                "description": self.state["desc"],
                "runtime_id": "rt-9",
            }

        with mock.patch.object(agent_ensure, "find_agent", return_value=None), mock.patch.object(
            agent_ensure, "create_agent", return_value=created_placeholder
        ) as create, mock.patch.object(
            agent_sync, "multica_update", side_effect=fake_update
        ), mock.patch.object(agent_sync, "multica_get", side_effect=fake_get):
            code, payload = self.run_ensure(
                self.args(apply=True, create=True, agent_id=None, agent_name="new-agent")
            )
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "COMPLETE")
        self.assertEqual(payload["operation"], "create")
        self.assertEqual(payload["agent_id"], "new-id")
        create.assert_called_once()
        create_args = create.call_args.args
        self.assertEqual(create_args[2], "new-agent")
        self.assertNotIn("ARK_RULES", create_args[4])


class EnsureValidationTest(EnsureTestBase):
    def test_validate_accepts_canonical(self) -> None:
        layers = {"l2": L2_TEXT, "l3": L3_TEXT}
        result = agent_ensure.validate_instructions(
            CANONICAL, version="2.9.1", layers=layers, required_markers=ENSURE["required_markers"]
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["l2_sha_match"])
        self.assertTrue(result["l3_sha_match"])

    def test_layer_mismatch_blocks(self) -> None:
        tampered = CANONICAL.replace("rule two", "tampered l2")
        validation = agent_ensure.validate_instructions(
            tampered,
            version="2.9.1",
            layers={"l2": L2_TEXT, "l3": L3_TEXT},
            required_markers=ENSURE["required_markers"],
        )
        self.assertFalse(validation["ok"])
        self.assertFalse(validation["l2_sha_match"])
        error = agent_ensure._validation_error(validation, stage="template")
        self.assertEqual(error.code, "BLOCKED_AGENT_SYNC")

    def test_missing_marker_blocks(self) -> None:
        stripped = CANONICAL.replace("<!-- TIER1:BEGIN -->", "").replace("<!-- TIER1:END -->", "")
        validation = agent_ensure.validate_instructions(
            stripped,
            version="2.9.1",
            layers={"l2": L2_TEXT, "l3": L3_TEXT},
            required_markers=ENSURE["required_markers"],
        )
        self.assertIn("TIER1", validation["missing_markers"])
        error = agent_ensure._validation_error(validation, stage="template")
        self.assertEqual(error.code, "BLOCKED_AGENT_STANDARD")

    def test_readback_drift_blocks_and_writes_failed_receipt(self) -> None:
        stale = {"id": "ag", "name": "test-agent", "instructions": BASE,
                 "description": "stale", "runtime_id": "rt-1"}

        def fake_update(_bin, _ws, _id, text, _timeout=None, _retries=None, description=None):
            stale["instructions"] = text
            stale["description"] = description or ""

        def fake_get(*_args, **_kwargs):
            return {
                "id": "ag",
                "name": "test-agent",
                "instructions": stale["instructions"].replace("rule two", "drifted"),
                "description": stale["description"],
                "runtime_id": "rt-1",
            }

        with mock.patch.object(agent_ensure, "find_agent", return_value=stale), mock.patch.object(
            agent_sync, "multica_update", side_effect=fake_update
        ), mock.patch.object(agent_sync, "multica_get", side_effect=fake_get):
            code, payload = self.run_ensure(self.args(apply=True))
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "FAILED")
        self.assertEqual(payload["error"]["code"], "BLOCKED_AGENT_READBACK")
        receipt = json.loads((self.receipts / "ws" / "ag" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "FAILED")
        self.assertEqual(receipt["error"]["code"], "BLOCKED_AGENT_READBACK")


class EnsureContractTest(EnsureTestBase):
    def test_missing_ensure_contract_blocks(self) -> None:
        self.index = make_index(self.root, ensure=None)
        with mock.patch.object(agent_ensure, "find_agent", return_value=None) as find:
            code, payload = self.run_ensure(self.args(apply=False, agent_id=None, agent_name="x"))
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "BLOCKED_ENSURE_CONTRACT_MISSING")
        find.assert_not_called()


class EnsureContextTest(EnsureTestBase):
    def test_local_with_workspace_is_ambiguous(self) -> None:
        args = self.args(context="local", agent_id=None, session_id="s1")
        with no_ark_env(), self.assertRaises(Exception) as caught:
            agent_ensure.resolve_context(args)
        self.assertEqual(getattr(caught.exception, "code", ""), "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_platform_with_session_is_ambiguous(self) -> None:
        args = self.args(context="platform", agent_id="ag", session_id="s1")
        with no_ark_env(), self.assertRaises(Exception) as caught:
            agent_ensure.resolve_context(args)
        self.assertEqual(getattr(caught.exception, "code", ""), "BLOCKED_CONTEXT_AMBIGUOUS")

    def test_no_signals_missing_context(self) -> None:
        argv = ["agent", "ensure", "--skip-repos", "--multica-bin", "multica"]
        args = cli_mod.build_parser().parse_args(argv)
        with no_ark_env(), self.assertRaises(Exception) as caught:
            agent_ensure.resolve_context(args)
        self.assertEqual(getattr(caught.exception, "code", ""), "BLOCKED_CONTEXT_MISSING")

    def test_local_apply_never_touches_platform(self) -> None:
        agent_dir = self.root / "agent"
        args = self.args(
            context="local",
            agent_id=None,
            session_id="s1",
            apply=True,
            agent_dir=str(agent_dir),
            workspace_id=None,
        )
        with mock.patch.object(
            agent_ensure, "find_agent"
        ) as find, mock.patch.object(agent_ensure, "create_agent") as create, mock.patch.object(
            agent_sync, "multica_update"
        ) as update, mock.patch.object(agent_sync, "sync_local", return_value=0) as local:
            output = io.StringIO()
            with no_ark_env(), contextlib.redirect_stdout(output):
                code = agent_ensure.run(args)
        self.assertEqual(code, 0)
        local.assert_called_once()
        find.assert_not_called()
        create.assert_not_called()
        update.assert_not_called()
        receipt = json.loads((agent_dir / "onboarding-receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["schema"], "ark.agent-onboarding.v1")
        self.assertEqual(receipt["context_kind"], "local_session")


class EnsureGateTest(EnsureTestBase):
    def test_repo_gate_na_blocks(self) -> None:
        args = self.args(apply=True)
        policy = agent_ensure._role_policy(args, ENSURE)
        with self.assertRaises(agent_ensure.EnsureError) as caught:
            agent_ensure._assert_repo_gate(
                args, policy, {"scope": "NA-REPO-NOT-APPLICABLE", "blockers": []}
            )
        self.assertEqual(caught.exception.code, "BLOCKED_STALE_REPO")

    def test_repo_gate_blockers_block(self) -> None:
        args = self.args(apply=True)
        policy = agent_ensure._role_policy(args, ENSURE)
        gate = {
            "scope": "EXPLICIT",
            "blockers": [{"code": "BLOCKED_STALE_REPO", "detail": "lstest STALE"}],
        }
        with self.assertRaises(agent_ensure.EnsureError) as caught:
            agent_ensure._assert_repo_gate(args, policy, gate)
        self.assertEqual(caught.exception.code, "BLOCKED_STALE_REPO")
        self.assertIn("lstest STALE", str(caught.exception))

    def test_repo_gate_skip_is_not_formal(self) -> None:
        args = self.args(apply=True)
        args.skip_repos = True
        policy = agent_ensure._role_policy(args, ENSURE)
        with self.assertRaises(agent_ensure.EnsureError) as caught:
            agent_ensure._assert_repo_gate(
                args, policy, {"scope": "SKIPPED", "blockers": []}
            )
        self.assertEqual(caught.exception.code, "BLOCKED_STALE_REPO")

    def test_capabilities_na_blocks_when_required(self) -> None:
        policy = {"role": "jinyiwei", "service_capabilities_required": True}
        with self.assertRaises(agent_ensure.EnsureError) as caught:
            agent_ensure._assert_capabilities(
                policy, {"status": "NA-ENDPOINT-NOT-PROVIDED"}
            )
        self.assertEqual(caught.exception.code, "BLOCKED_CAPABILITY_UNAVAILABLE")

    def test_capabilities_pass_allows(self) -> None:
        policy = {"role": "jinyiwei", "service_capabilities_required": True}
        agent_ensure._assert_capabilities(policy, {"status": "PASS"})


class EnsureRuntimeCheckTest(EnsureTestBase):
    def test_dry_run_does_not_require_runtime(self) -> None:
        args = self.args(apply=False)
        result = agent_ensure._record_runtime_check(
            args, {}, {"runtime_required": True}
        )
        self.assertEqual(result["status"], "NA-DRY-RUN")

    def test_valid_receipt_passes(self) -> None:
        receipt = self.root / "runtime-check.json"
        write(
            receipt,
            json.dumps(
                {
                    "ok": True,
                    "import_checks": "OK",
                    "pip_check": "OK",
                    "runtime_version": "runtime-test",
                }
            ),
        )
        args = self.args(apply=True)
        args.runtime_check_receipt = str(receipt)
        result = agent_ensure._record_runtime_check(
            args, {}, {"runtime_required": True}
        )
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["runtime_version"], "runtime-test")

    def test_invalid_receipt_blocks(self) -> None:
        receipt = self.root / "runtime-check.json"
        write(receipt, json.dumps({"ok": False, "import_checks": "FAILED"}))
        args = self.args(apply=True)
        args.runtime_check_receipt = str(receipt)
        with self.assertRaises(agent_ensure.EnsureError) as caught:
            agent_ensure._record_runtime_check(
                args, {}, {"runtime_required": True}
            )
        self.assertEqual(caught.exception.code, "BLOCKED_RUNTIME_UNAVAILABLE")

    def test_missing_launcher_blocks(self) -> None:
        args = self.args(apply=True)
        args.repos_root = str(self.root / "repos")
        with self.assertRaises(agent_ensure.EnsureError) as caught:
            agent_ensure._record_runtime_check(
                args, {}, {"runtime_required": True}
            )
        self.assertEqual(caught.exception.code, "BLOCKED_RUNTIME_UNAVAILABLE")


class EnsureReceiptTest(EnsureTestBase):
    def test_receipt_has_required_fields_and_no_secrets(self) -> None:
        stale = {"id": "ag", "name": "test-agent", "instructions": BASE,
                 "description": "stale", "runtime_id": "rt-1"}

        def fake_update(_bin, _ws, _id, text, _timeout=None, _retries=None, description=None):
            stale["instructions"] = text
            stale["description"] = description or ""

        def fake_get(*_args, **_kwargs):
            return {
                "id": "ag",
                "name": "test-agent",
                "instructions": stale["instructions"],
                "description": stale["description"],
                "runtime_id": "rt-1",
            }

        with mock.patch.object(agent_ensure, "find_agent", return_value=stale), mock.patch.object(
            agent_sync, "multica_update", side_effect=fake_update
        ), mock.patch.object(agent_sync, "multica_get", side_effect=fake_get):
            code, payload = self.run_ensure(self.args(apply=True))
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "COMPLETE")
        self.assertEqual(payload["operation"], "update")

        path = self.receipts / "ws" / "ag" / "latest.json"
        raw = path.read_text(encoding="utf-8")
        receipt = json.loads(raw)
        self.assertEqual(receipt["schema"], "ark.agent-onboarding.v1")
        self.assertEqual(receipt["index_version"], "2.9.1")
        self.assertEqual(receipt["ruleset"], "2.9.1")
        self.assertEqual(receipt["layer_version"], "v1.0.0")
        self.assertEqual(receipt["l2_sha256"], sha(L2_TEXT))
        self.assertEqual(receipt["l3_sha256"], sha(L3_TEXT))
        self.assertEqual(receipt["runtime_id"], "rt-1")
        self.assertEqual(receipt["repo_gate"], "EXPLICIT")
        self.assertIn("capabilities", receipt)
        self.assertIn("runtime_check", receipt)
        self.assertTrue(receipt["readback"]["valid"])
        for marker in ("TIER1", "ARK_RULES", "L2_BASE", "L3_SYSTEM"):
            self.assertTrue(receipt["markers"][marker], marker)
        self.assertTrue(receipt["description"]["version_marker"])
        self.assertNotIn("token", raw.lower())
        self.assertNotIn("secret", raw.lower())


if __name__ == "__main__":
    unittest.main()
