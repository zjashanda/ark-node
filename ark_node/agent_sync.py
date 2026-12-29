"""智能体说明同步器。

平台模式：读取 Multica agent instructions，保留 TIER1，替换 ARK_RULES。
本地模式：复用 bootstrap 写 agent.md。
默认只读；--apply 才写平台或本地文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import bootstrap, context as context_mod, identity, runtime as runtime_mod, session_guard, util

SCHEMA_RECEIPT = "ark.agent-sync-receipt.v1"
DEFAULT_INDEX = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/index.json"
CORE_REPOS = ("ark-node", "lstest", "burner", "usb-tree")

TIER1_RE = re.compile(r"<!--\s*TIER1:BEGIN\s*-->.*?<!--\s*TIER1:END\s*-->", re.DOTALL)
ARK_RE = re.compile(r"<!--\s*ARK_RULES:BEGIN\s*-->.*?<!--\s*ARK_RULES:END\s*-->", re.DOTALL)
RULESET_RE = re.compile(r"<!--\s*ruleset\s+(\S+)([^>]*)-->")
ATTR_RE = re.compile(r"([A-Za-z0-9_]+)=([^\s>]+)")
LEGACY_PRESERVE_MARKERS = ("ARK_LOCAL", "ARK_ENDPOINTS")
LEGACY_SELF_SYNC_HEADING_RE = re.compile(r"(?m)^##[ \t]+自更新[ \t]*\r?$")
LEGACY_AUTHORITY_HEADING_RE = re.compile(
    r"(?m)^##[ \t]+(?:NoahsArk[ \t]+[^\n]*(?:契约|唯一有效)[^\n]*|"
    r"NoahsArk[ \t]+(?:当前|最新)?体系[^\n]*(?:index|commit|版本|template|\d+\.\d+|\d{4}[-/]\d{2}[-/]\d{2})[^\n]*|"
    r"体系(?:执行)?规则(?:更新)?[^\n]*)[ \t]*\r?$",
    re.IGNORECASE,
)
LEGACY_AUTHORITY_BRACKET_RE = re.compile(
    r"(?m)^【当前体系依据[^\n]*】[ \t]*\r?$"
)
SECTION_HEADING_RE = re.compile(r"(?m)^##[ \t]+")
TIER1_END_RE = re.compile(r"<!--\s*TIER1:END\s*-->")
AGENT_RULES_TOKEN = "agent-rules.json"
DESCRIPTION_RULESET_RE = re.compile(r"\u4f53\u7cfb\u89c4\u5219\u96c6\s+([^\s\uff0c,\u3002;\uff1b\uff08\uff09)]+)")
DESCRIPTION_INDEX_RE = re.compile(r"\bindex\s+([0-9]+(?:\.[0-9]+)*)", re.IGNORECASE)
DESCRIPTION_RULESET_TOKEN = "\u4f53\u7cfb\u89c4\u5219\u96c6"
LEGACY_SELF_SYNC_END = "<!-- TIER1:END -->"
LEGACY_VERSION_DECLARATION_PATTERNS = (
    (
        re.compile(
            r"NoahsArk\s+\d+\.\d+(?:\.\d+)?\s*/\s*Template\s+\d+\.\d+(?:\.\d+)?\s*下?"
        ),
        "noahsark_template_pair",
    ),
    (re.compile(r"NoahsArk\s+\d+\.\d+(?:\.\d+)?\s*下?"), "noahsark_version"),
    (re.compile(r"Template\s+\d+\.\d+(?:\.\d+)?\s*下?"), "template_version"),
)
ERROR_MESSAGES_ZH = {
    "BLOCKED_CONTEXT_AMBIGUOUS": "执行上下文冲突：平台智能体与本地会话信号不能同时存在。",
    "BLOCKED_CONTEXT_MISSING": "执行上下文缺少必要标识，同步已停止。",
    "BLOCKED_CONTEXT_MISMATCH": "目标智能体或工作区与当前上下文不一致，同步已停止。",
    "BLOCKED_SYNC_PROTOCOL": "索引缺少合法的同步协议，未执行任何写入。",
    "BLOCKED_SYNC_PLANNED": "同步协议尚未进入 available 状态，禁止 apply。",
    "BLOCKED_SYNC_NOT_ENFORCED": "同步协议未开启强制校验，禁止 apply。",
    "BLOCKED_STALE_AGENT_LAYERS": "L2/L3 层缺失、下载失败或 SHA/字节数不一致，保留原说明。",
    "BLOCKED_LEGACY_SELF_SYNC": "旧说明仍引用废弃的 agent-rules.json，需先完成迁移。",
    "BLOCKED_STALE_REPO": "本地仓库 HEAD 与索引 pin 不一致，已停止。",
    "BLOCKED_REPO_UNPINNED": "索引没有该仓库的 pin，无法验证同步结果。",
    "FAILED_RETRY_EXHAUSTED": "网络或远端读取重试耗尽，同步失败。",
    "FAILED_PLATFORM_GET": "读取平台智能体失败，未继续写入。",
    "FAILED_PLATFORM_UPDATE": "写入平台智能体失败，已尝试恢复原内容。",
    "BLOCKED_MULTICA_AUTH": "缺少可用的 Multica 平台凭据，未写入任何内容。",
    "FAILED_LOCAL_BOOTSTRAP": "本地 agent.md 同步失败。",
    "READBACK_MISMATCH": "写入后回读与目标不一致，已恢复原内容并二次回读确认。",
    "ROLLBACK_FAILED": "回读不一致且恢复原内容失败，无法确认平台已回到同步前状态。",
    "LOCAL_READBACK_MISMATCH": "本地 agent.md 写入后回读不一致，已回滚。",
    "UNSUPPORTED_AGENT_TEMPLATE": "旧说明格式不受支持，未执行迁移。",
    "EMPTY_AGENT_TEMPLATE": "说明为空或迁移后没有角色正文，拒绝静默创建。",
}


def error_message_zh(code: str) -> str:
    return ERROR_MESSAGES_ZH.get(
        str(code),
        "同步失败，请依据错误码、阶段和详情排查；未确认成功前不得继续主任务。",
    )


class SyncError(RuntimeError):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        stage: str = "preflight",
        target: str | None = None,
        expected: Any = None,
        actual: Any = None,
        retryable: bool = False,
        attempts: int = 1,
        rollback: Any = None,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.stage = stage
        self.target = target
        self.expected = expected
        self.actual = actual
        self.retryable = retryable
        self.attempts = max(1, int(attempts))
        self.rollback = rollback

    def as_dict(self, attempts: int | None = None) -> dict[str, Any]:
        return {
            "code": self.code,
            "message_zh": error_message_zh(self.code),
            "stage": self.stage,
            "target": self.target,
            "expected": self.expected,
            "actual": self.actual,
            "retryable": self.retryable,
            "attempts": self.attempts if attempts is None else max(1, int(attempts)),
            "rollback": self.rollback,
            "detail": self.detail,
        }


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def render_description(current: str, version: str, agent_name: str = "") -> tuple[str, dict[str, Any]]:
    """Return a canonical description and metadata without deleting identity text."""
    original = (current or "").strip()
    text = original
    has_ruleset = bool(DESCRIPTION_RULESET_RE.search(text))
    has_index = bool(DESCRIPTION_INDEX_RE.search(text))
    if not text:
        text = (
            f"{agent_name or 'NoahsArk agent'}\uff1b"
            f"{DESCRIPTION_RULESET_TOKEN} {version}\uff08index {version}\uff09\u3002"
        )
    else:
        if has_ruleset:
            text = DESCRIPTION_RULESET_RE.sub(
                f"{DESCRIPTION_RULESET_TOKEN} {version}", text, count=1
            )
        if has_index:
            text = DESCRIPTION_INDEX_RE.sub(f"index {version}", text, count=1)
        if not has_ruleset and not has_index:
            text = text.rstrip("\u3002.;\uff1b ") + (
                f"\uff1b{DESCRIPTION_RULESET_TOKEN} {version}\uff08index {version}\uff09\u3002"
            )
        elif has_ruleset and not has_index:
            text = DESCRIPTION_RULESET_RE.sub(
                f"{DESCRIPTION_RULESET_TOKEN} {version}\uff08index {version}\uff09",
                text,
                count=1,
            )
        elif not has_ruleset and has_index:
            text = text.rstrip("\u3002.;\uff1b ") + f"\uff1b{DESCRIPTION_RULESET_TOKEN} {version}\u3002"
    meta = {
        "changed": text != original,
        "has_ruleset": has_ruleset,
        "has_index": has_index,
        "original": original,
        "rendered": text,
    }
    return text, meta


def extract_block(text: str, marker: str) -> str | None:
    pattern = TIER1_RE if marker == "TIER1" else ARK_RE
    match = pattern.search(text)
    return match.group(0) if match else None


def wrap_block(marker: str, body: str) -> str:
    return f"<!-- {marker}:BEGIN -->\n{body.strip()}\n<!-- {marker}:END -->"


def replace_block(text: str, marker: str, block: str) -> str:
    pattern = TIER1_RE if marker == "TIER1" else ARK_RE
    if pattern.search(text):
        return pattern.sub(lambda _: block, text, count=1)
    return text.rstrip() + "\n\n" + block + "\n"


def parse_ruleset(block: str | None) -> tuple[str | None, dict[str, str]]:
    if not block:
        return None, {}
    match = RULESET_RE.search(block)
    if not match:
        return None, {}
    return match.group(1), dict(ATTR_RE.findall(match.group(2)))


def preserved_region(text: str) -> tuple[str | None, str | None]:
    """Return (kind, exact preserved text).

    New templates mark the per-agent area with TIER1. Existing platform agents
    predate that marker and instead carry ARK_RULES plus ARK_LOCAL /
    ARK_ENDPOINTS. In that case everything outside ARK_RULES is the preserved
    per-agent area, byte for byte.
    """
    tier1 = extract_block(text, "TIER1")
    if tier1:
        return "TIER1", tier1
    if extract_block(text, "ARK_RULES"):
        return "OUTSIDE_ARK_RULES", ARK_RE.sub("", text, count=1)
    return None, None


def _mask_block(text: str, pattern: re.Pattern[str]) -> str:
    """Hide a protected block while preserving character offsets and newlines."""
    return pattern.sub(lambda match: re.sub(r"[^\n]", " ", match.group(0)), text, count=1)


def _section_end(text: str, search_from: int, next_heading: re.Match[str] | None) -> int:
    candidates = [len(text)]
    if next_heading:
        candidates.append(next_heading.start())
    tier1_end = TIER1_END_RE.search(text, search_from)
    if tier1_end:
        candidates.append(tier1_end.start())
    for match in ARK_RE.finditer(text):
        if match.start() >= search_from:
            candidates.append(match.start())
            break
    return min(candidates)


def _bracket_section_end(text: str, search_from: int) -> int:
    """Find the end of a bracketed legacy system snapshot.

    Legacy node agents often start with a single ``【当前体系依据…】``
    paragraph rather than a Markdown heading. The snapshot ends at a blank
    line, the next bracketed section, or the next Markdown heading.
    """
    candidates = [len(text)]
    blank = re.search(r"(?m)^[ \t]*\r?$", text[search_from:])
    if blank:
        candidates.append(search_from + blank.start())
    bracket = re.search(r"(?m)^【[^】]+】[ \t]*\r?$", text[search_from:])
    if bracket:
        candidates.append(search_from + bracket.start())
    heading = SECTION_HEADING_RE.search(text, search_from)
    if heading:
        candidates.append(heading.start())
    tier1_end = TIER1_END_RE.search(text, search_from)
    if tier1_end:
        candidates.append(tier1_end.start())
    for match in ARK_RE.finditer(text):
        if match.start() >= search_from:
            candidates.append(match.start())
            break
    return min(candidates)


def legacy_self_sync_sections(text: str) -> list[dict[str, Any]]:
    """Locate deprecated ``## 自更新`` sections outside ARK_RULES.

    Older platform templates did not have TIER1 and kept the deprecated section
    in the raw instructions. Scanning a masked copy lets us support TIER1,
    ARK_RULES-only and markerless legacy documents with one implementation.
    Only sections that actually reference ``agent-rules.json`` are removed.
    """
    masked = _mask_block(text, ARK_RE)
    sections: list[dict[str, Any]] = []
    for match in LEGACY_SELF_SYNC_HEADING_RE.finditer(masked):
        line_end = masked.find("\n", match.end())
        search_from = len(masked) if line_end == -1 else line_end + 1
        next_heading = SECTION_HEADING_RE.search(masked, search_from)
        end = _section_end(text, search_from, next_heading)
        sections.append(
            {
                "heading": text[match.start():match.end()].strip(),
                "start": match.start(),
                "end": end,
                "mentions_agent_rules": AGENT_RULES_TOKEN in text[match.start():end],
            }
        )
    return sections


def apply_legacy_self_sync_migration(text: str, *, enabled: bool) -> tuple[str, dict[str, Any]]:
    """Detect and optionally remove the deprecated self-sync section.

    The old platform template carried a ``## 自更新`` block that told every
    agent to poll ``noahsark/agent-rules.json``. The unified contract now lives
    in ``index.json#agent_instruction_sync``. This works for TIER1, ARK_RULES
    and markerless legacy documents.
    """
    sections = legacy_self_sync_sections(text)
    removed_sections: list[dict[str, Any]] = []
    if enabled:
        removable = [item for item in sections if item["mentions_agent_rules"]]
        for item in sorted(removable, key=lambda value: value["start"], reverse=True):
            text = text[: item["start"]] + text[item["end"] :]
            removed_sections.append(item)
            item["removed"] = True

    for item in sections:
        item.setdefault("removed", False)

    old_ark = extract_block(text, "ARK_RULES") or ""
    ark_legacy = AGENT_RULES_TOKEN in old_ark
    pending = any(
        item["mentions_agent_rules"] and not item["removed"] for item in sections
    )
    info = {
        "legacy_self_sync_present": bool(sections) or ark_legacy,
        "legacy_self_sync_removed": bool(removed_sections) or ark_legacy,
        "legacy_self_sync_pending": pending,
        "legacy_self_sync_sections": sections,
    }
    return text, info


def legacy_authority_sections(text: str) -> list[dict[str, Any]]:
    """Locate obsolete system-level sections outside ARK_RULES.

    Old agents used ``## NoahsArk 当前唯一有效体系`` / ``## NoahsArk 体系最新契约``
    (and one ``## 体系执行规则更新`` variant) before ARK_RULES existed. Some
    node agents only carried a ``【当前体系依据…】`` snapshot paragraph. Both
    forms carry stale versions and are superseded by the new L2/L3 block.
    """
    masked = _mask_block(text, ARK_RE)
    sections: list[dict[str, Any]] = []
    for match in LEGACY_AUTHORITY_HEADING_RE.finditer(masked):
        line_end = masked.find("\n", match.end())
        search_from = len(masked) if line_end == -1 else line_end + 1
        next_heading = SECTION_HEADING_RE.search(masked, search_from)
        end = _section_end(text, search_from, next_heading)
        sections.append(
            {
                "heading": text[match.start():match.end()].strip(),
                "start": match.start(),
                "end": end,
                "kind": "heading",
                # The heading regex only matches known obsolete authority
                # contracts. Generic role headings such as
                # ``## NoahsArk 体系与职责`` are deliberately left untouched.
                "has_version_marker": True,
            }
        )
    for match in LEGACY_AUTHORITY_BRACKET_RE.finditer(masked):
        line_end = masked.find("\n", match.end())
        search_from = len(masked) if line_end == -1 else line_end + 1
        end = _bracket_section_end(text, search_from)
        sections.append(
            {
                "heading": text[match.start():match.end()].strip(),
                "start": match.start(),
                "end": end,
                "kind": "bracketed_snapshot",
                "has_version_marker": any(
                    token in text[match.start():end].lower()
                    for token in ("index", "noahsark", "agent template", "commit")
                ),
            }
        )
    return sections


def _merged_ranges(sections: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """Return union ranges so nested snapshots cannot shift each other."""
    ranges = sorted(
        (int(item["start"]), int(item["end"])) for item in sections
    )
    merged: list[list[int]] = []
    for start, end in ranges:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [(start, end) for start, end in merged]


def _clean_role_description(text: str, version: str) -> str:
    """Strip version markers from a description before using it as role text."""
    value = str(text or "").strip()
    if not value:
        return ""
    rendered, _ = render_description(value, version)
    value = re.split(r"[；;]\s*(?:体系规则集|index)\b", rendered, maxsplit=1)[0]
    value = re.sub(r"[（(]\s*(?:index|体系规则集|版本)\s+[0-9][0-9A-Za-z.\-]*\s*[）)]", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\b(?:index|commit)\s+[0-9][0-9A-Za-z.\-]*", "", value, flags=re.IGNORECASE)
    value = re.sub(r"[；;，,、\s]+$", "", value).strip()
    return value


def _visible_role_text(text: str) -> str:
    """Return non-whitespace role text outside generated ARK/TIER1 framing."""
    outside = ARK_RE.sub("", text)
    outside = re.sub(r"<!--\s*TIER1:(?:BEGIN|END)\s*-->", "", outside)
    outside = re.sub(r"<!--.*?-->", "", outside, flags=re.DOTALL)
    outside = re.sub(r"(?m)^\s{0,3}#{1,6}[ \t]+.*$", "", outside)
    outside = re.sub(r"(?m)^[ \t]*[-*_]{3,}[ \t]*$", "", outside)
    return re.sub(r"\s+", "", outside)


def apply_legacy_authority_migration(
    text: str, *, enabled: bool, role_stub: str = ""
) -> tuple[str, dict[str, Any]]:
    """Remove obsolete system-level sections without erasing the agent role.

    If the old instructions consisted only of a stale system contract, the
    migration replaces it with a deterministic role stub built from the live
    agent name/description. This is safer than keeping a stale ``2.x`` contract
    that claims to be authoritative. If no role stub is available, the section
    is kept and reported as ``kept_due_to_role`` to avoid data loss.
    """
    sections = legacy_authority_sections(text)
    removed_sections: list[dict[str, Any]] = []
    kept_due_to_role = False
    role_stub_inserted = False
    if enabled and sections:
        candidate = text
        removable = [item for item in sections if item["has_version_marker"]]
        for start, end in sorted(_merged_ranges(removable), reverse=True):
            candidate = candidate[:start] + candidate[end:]
        if not _visible_role_text(candidate):
            if role_stub.strip():
                if extract_block(candidate, "TIER1"):
                    candidate = replace_block(
                        candidate, "TIER1", wrap_block("TIER1", role_stub)
                    )
                else:
                    candidate = candidate.rstrip() + "\n\n" + role_stub.strip() + "\n"
                role_stub_inserted = True
            else:
                kept_due_to_role = True
        if not kept_due_to_role:
            text = candidate
            for item in removable:
                item["removed"] = True
                removed_sections.append(item)
    for item in sections:
        item.setdefault("removed", False)
    info = {
        "legacy_authority_present": bool(sections),
        "legacy_authority_removed": bool(removed_sections),
        "legacy_authority_kept_due_to_role": kept_due_to_role,
        "legacy_authority_role_stub_inserted": role_stub_inserted,
        "legacy_authority_sections": sections,
    }
    return text, info


def apply_legacy_version_migration(text: str, *, enabled: bool) -> tuple[str, dict[str, Any]]:
    """Replace stale visible version pins with the stable current-system wording.

    Role bodies are preserved by design, but older node agents sometimes carry
    literal claims such as ``NoahsArk 2.9.0 / Template 1.8.4 下``. Those claims
    survive TIER1 preservation and keep advertising a superseded system even
    after L2/L3 are updated. Only the version declaration is rewritten; the
    rest of the role text remains byte-for-byte unchanged.
    """
    declarations: list[dict[str, str]] = []

    def migrate(segment: str) -> str:
        if not enabled:
            return segment
        for pattern, kind in LEGACY_VERSION_DECLARATION_PATTERNS:
            def replace(match: re.Match[str]) -> str:
                declarations.append({"kind": kind, "text": match.group(0).strip()})
                return "当前 NoahsArk 体系下"

            segment = pattern.sub(replace, segment)
        return segment

    ark = ARK_RE.search(text)
    if ark:
        text = migrate(text[:ark.start()]) + ark.group(0) + migrate(text[ark.end():])
    else:
        text = migrate(text)
    return text, {
        "legacy_version_present": bool(declarations),
        "legacy_version_replaced": bool(declarations),
        "legacy_version_declarations": declarations,
    }


def render_instructions(
    current: str,
    *,
    version: str,
    l2: str,
    l3: str,
    l2_sha256: str,
    l3_sha256: str,
    overlays: dict[str, tuple[str, str]] | None = None,
    allow_repair: bool = False,
    allow_adopt: bool = False,
    agent_name: str = "",
    agent_description: str = "",
    migrate_legacy_self_sync: bool = False,
    migrate_legacy_authority: bool = False,
    legacy_compatible: bool = False,
) -> tuple[str, dict[str, Any]]:
    adopted = False
    generic = False
    preserved_kind, preserved = preserved_region(current)
    if preserved is None:
        has_legacy_body = bool(current.strip())
        can_adopt = allow_adopt or (legacy_compatible and has_legacy_body)
        if not can_adopt:
            if has_legacy_body:
                raise SyncError(
                    "UNSUPPORTED_AGENT_TEMPLATE",
                    "instructions contain neither ARK_RULES nor TIER1; "
                    "use --adopt-existing or compatibility mode to adopt",
                    stage="template",
                )
            raise SyncError(
                "EMPTY_AGENT_TEMPLATE",
                "instructions are empty; use --adopt-existing to create a generic scaffold",
                stage="template",
            )
        if current.strip():
            # Preserve the entire legacy body byte-for-byte. Do not use
            # wrap_block() here because it strips leading/trailing whitespace.
            body = current + ("" if current.endswith("\n") else "\n")
            current = "<!-- TIER1:BEGIN -->\n" + body + "<!-- TIER1:END -->\n\n"
            adopted = True
            preserved_kind = "ADOPTED_TIER1"
        else:
            name = (agent_name or "NoahsArk Agent").strip()
            current = (
                wrap_block("TIER1", f"# {name}\n\n<!-- tier1_source=generic -->")
                + "\n\n"
            )
            generic = True
            preserved_kind = "GENERIC_TIER1"

    role_parts = [f"# {agent_name.strip()}" if agent_name.strip() else ""]
    role_description = _clean_role_description(agent_description, version)
    if role_description:
        role_parts.append(role_description)
    if any(role_parts):
        role_parts.append("<!-- legacy_authority_replaced_with_role_stub -->")
    role_stub = "\n\n".join(part for part in role_parts if part)
    self_sync_enabled = migrate_legacy_self_sync or legacy_compatible
    authority_enabled = migrate_legacy_authority or legacy_compatible
    current, legacy_meta = apply_legacy_self_sync_migration(
        current, enabled=self_sync_enabled
    )
    current, authority_meta = apply_legacy_authority_migration(
        current, enabled=authority_enabled, role_stub=role_stub
    )
    current, version_meta = apply_legacy_version_migration(
        current,
        enabled=legacy_compatible or migrate_legacy_self_sync or migrate_legacy_authority,
    )
    preserved_kind, preserved = preserved_region(current)
    if preserved is None:
        raise SyncError("UNSUPPORTED_AGENT_TEMPLATE", "failed to build preserved region", stage="template")

    # Older platform instructions keep the agent-owned role, ARK_LOCAL and
    # ARK_ENDPOINTS outside ARK_RULES, without a TIER1 wrapper.  The current
    # ensure contract requires TIER1, while those bytes still belong to the
    # agent and must remain unchanged.  Move the whole outside region into a
    # TIER1 block before replacing ARK_RULES.  This is a marker migration, not
    # a rewrite of the preserved content.
    if preserved_kind == "OUTSIDE_ARK_RULES":
        ark_match = ARK_RE.search(current)
        if not ark_match:
            raise SyncError(
                "UNSUPPORTED_AGENT_TEMPLATE",
                "failed to locate ARK_RULES while migrating legacy TIER1",
                stage="template",
            )
        outside = current[: ark_match.start()] + current[ark_match.end() :]
        ark_block = ark_match.group(0)
        tier1 = "<!-- TIER1:BEGIN -->\n" + outside
        if not outside.endswith("\n"):
            tier1 += "\n"
        tier1 += "<!-- TIER1:END -->"
        current = tier1 + "\n\n" + ark_block + "\n"
        preserved_kind = "MIGRATED_TIER1"
        preserved = extract_block(current, "TIER1")
        legacy_meta["legacy_tier1_migrated"] = True

    visible_preserved = preserved
    if preserved_kind == "TIER1":
        visible_preserved = re.sub(
            r"<!--\s*TIER1:BEGIN\s*-->|<!--\s*TIER1:END\s*-->",
            "",
            preserved,
        )
    if not visible_preserved.strip():
        if role_stub.strip():
            if extract_block(current, "TIER1"):
                current = replace_block(
                    current, "TIER1", wrap_block("TIER1", role_stub)
                )
            else:
                current = role_stub.strip() + "\n\n" + current
            preserved_kind, preserved = preserved_region(current)
            legacy_meta["legacy_self_sync_role_stub_inserted"] = True
        else:
            raise SyncError(
                "EMPTY_AGENT_TEMPLATE",
                "legacy migration left no role content; "
                "provide agent name/description or an explicit role body",
                stage="template",
            )
    if adopted:
        preserved_kind = "ADOPTED_TIER1"
    elif generic:
        preserved_kind = "GENERIC_TIER1"

    overlay_parts: list[str] = []
    domains: list[str] = []
    for name, (text, _digest) in sorted((overlays or {}).items()):
        domains.append(name)
        overlay_parts.append(wrap_block(f"OVERLAY_{name.upper()}", text))

    header = (
        f"<!-- ruleset {version} domains={','.join(domains) or 'generic'} "
        f"l2={l2_sha256[:12]} l3={l3_sha256[:12]} -->"
    )
    body = "\n\n".join(
        [header, wrap_block("L2_BASE", l2), wrap_block("L3_SYSTEM", l3), *overlay_parts]
    )
    new_ark = wrap_block("ARK_RULES", body)

    old_ark = extract_block(current, "ARK_RULES")
    old_version, _ = parse_ruleset(old_ark)
    if old_ark and old_version == version and old_ark != new_ark and not allow_repair:
        raise SyncError(
            "VERSION_COLLISION",
            "same release version but different ARK_RULES",
            stage="template",
            expected=sha256_text(old_ark),
            actual=sha256_text(new_ark),
        )

    rendered = replace_block(current, "ARK_RULES", new_ark)
    after_kind, after_preserved = preserved_region(rendered)
    if after_preserved != preserved:
        raise SyncError("PRESERVED_REGION_MUTATED", "preserved region changed during render", stage="template")
    return rendered, {
        "tier1_sha256": sha256_text(preserved),
        "tier1_preserved": True,
        "preserved_kind": preserved_kind,
        "preserved_sha256": sha256_text(preserved),
        "adopted_existing": adopted,
        "generic_scaffold": generic,
        "legacy_compatible": legacy_compatible,
        "old_ruleset": old_version,
        "agent_description_supplied": bool(agent_description.strip()),
        **legacy_meta,
        **authority_meta,
        **version_meta,
    }

def load_index(index_uri: str, timeout: float) -> dict[str, Any]:
    payload, _ = bootstrap._json_uri(bootstrap._index_json_uri(index_uri), timeout)
    return payload


def load_index_with_sha(index_uri: str, timeout: float) -> tuple[dict[str, Any], str]:
    """Read the index and return ``(payload, raw_sha256)`` for provenance."""
    resolved = bootstrap._index_json_uri(index_uri)
    data = bootstrap._read_uri(resolved, timeout)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError("BLOCKED_SYNC_PROTOCOL", f"index is not valid JSON: {resolved}", stage="preflight") from exc
    if not isinstance(payload, dict):
        raise SyncError("BLOCKED_SYNC_PROTOCOL", "index must be a JSON object", stage="preflight")
    return payload, hashlib.sha256(data).hexdigest()


def load_layers(index_uri: str, sync: dict[str, Any], timeout: float, retries: int = 3) -> dict[str, Any]:
    manifest_raw = str(sync.get("manifest_uri") or "").strip()
    if not manifest_raw:
        raise SyncError("BLOCKED_STALE_AGENT_LAYERS", "manifest_uri missing", stage="layers")
    manifest_uri = bootstrap._resolve_uri(manifest_raw, index_uri)
    manifest = _fetch_json(manifest_uri, timeout, retries)
    layers = manifest.get("layers")
    if not isinstance(layers, dict) or not isinstance(layers.get("l2"), dict) or not isinstance(layers.get("l3"), dict):
        raise SyncError("BLOCKED_STALE_AGENT_LAYERS", "manifest must contain l2 and l3", stage="layers")

    blobs: dict[str, str] = {}
    digests: dict[str, str] = {}
    for name in ("l2", "l3"):
        spec = layers[name]
        raw = spec.get("url") or spec.get("uri") or spec.get("key")
        if not raw:
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", f"{name} uri missing", stage="layers")
        uri = bootstrap._resolve_uri(str(raw), manifest_uri)
        data = _fetch_bytes(uri, timeout, retries)
        try:
            bootstrap._verify_blob(data, spec, name)
        except bootstrap.BootstrapError as exc:
            raise SyncError(
                "BLOCKED_STALE_AGENT_LAYERS",
                str(exc),
                stage="layers",
                target=name,
                expected=spec.get("sha256"),
                actual=hashlib.sha256(data).hexdigest(),
            ) from exc
        blobs[name] = data.decode("utf-8")
        digests[name] = hashlib.sha256(data).hexdigest()

    overlays: dict[str, tuple[str, str]] = {}
    for name, spec in sorted((manifest.get("overlays") or {}).items()):
        if not isinstance(spec, dict):
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", f"overlay {name} invalid", stage="layers")
        raw = spec.get("url") or spec.get("uri") or spec.get("key")
        if not raw:
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", f"overlay {name} uri missing", stage="layers")
        uri = bootstrap._resolve_uri(str(raw), manifest_uri)
        data = _fetch_bytes(uri, timeout, retries)
        try:
            bootstrap._verify_blob(data, spec, name)
        except bootstrap.BootstrapError as exc:
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", str(exc), stage="layers", target=name) from exc
        overlays[name] = (data.decode("utf-8"), hashlib.sha256(data).hexdigest())

    return {
        "manifest_uri": manifest_uri,
        "manifest": manifest,
        "l2": blobs["l2"],
        "l3": blobs["l3"],
        "l2_sha256": digests["l2"],
        "l3_sha256": digests["l3"],
        "overlays": overlays,
        "version": str(manifest.get("version") or ""),
    }


def _fetch_bytes(uri: str, timeout: float, retries: int) -> bytes:
    return _retry(lambda: bootstrap._read_uri(uri, timeout), retries, f"read {uri}")


def _fetch_json(uri: str, timeout: float, retries: int) -> dict[str, Any]:
    return _retry(lambda: bootstrap._json_uri(uri, timeout)[0], retries, f"read {uri}")


def _retry(fn: Callable[[], Any], retries: int, label: str) -> Any:
    attempts = max(1, int(retries))
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except SyncError as exc:
            if not exc.retryable:
                raise
            last = exc
            if attempt == attempts:
                break
            time.sleep(min(10.0, 2.0 * attempt))
        except Exception as exc:  # noqa: BLE001 - 网络类错误统一重试
            last = exc
            if attempt == attempts:
                break
            time.sleep(min(10.0, 2.0 * attempt))
    raise SyncError(
        "FAILED_RETRY_EXHAUSTED",
        f"{label}: {type(last).__name__}: {last}",
        stage="network",
        retryable=True,
    ) from last


def collect_repo_pins(index: dict[str, Any]) -> dict[str, str]:
    pins: dict[str, str] = {}

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            ident = str(value.get("id") or "")
            if value.get("kind") == "git" or ident.startswith("git."):
                name = ident.split(".", 1)[1] if "." in ident else ident
                commit = value.get("commit") or value.get("source_commit")
                if name and commit:
                    pins[name] = str(commit)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(index.get("items") or [])
    top = index.get("git") or {}
    repo = str(top.get("repo") or "")
    if repo and top.get("commit"):
        pins.setdefault(repo.rsplit("/", 1)[-1], str(top["commit"]))
    return pins


def repo_gate(
    index: dict[str, Any],
    repos_root: Path,
    required: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    pins = collect_repo_pins(index)
    wanted = list(required or CORE_REPOS)
    result: dict[str, Any] = {}
    blockers: list[dict[str, Any]] = []
    for name in wanted:
        pin = pins.get(name)
        if not pin:
            result[name] = {"pin": None, "path": str(repos_root / name), "before": None, "status": "UNPINNED"}
            blockers.append(
                SyncError(
                    "BLOCKED_REPO_UNPINNED",
                    f"{name} has no index pin",
                    stage="repo_gate",
                    target=name,
                ).as_dict()
            )
            continue
        path = repos_root / name
        item: dict[str, Any] = {"pin": pin, "path": str(path), "before": None, "status": "missing"}
        package_stamp = ""
        try:
            package_stamp = (path / ".ark_version").read_text(encoding="utf-8-sig").strip()
        except OSError:
            package_stamp = ""
        if package_stamp:
            item["mode"] = "package"
            item["before"] = package_stamp
            if package_stamp == pin or package_stamp.startswith(pin) or pin.startswith(package_stamp):
                item["status"] = "OK"
            else:
                item["status"] = "STALE"
        elif (path / ".git").exists():
            item["mode"] = "git"
            proc = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            head = proc.stdout.strip() if proc.returncode == 0 else None
            item["before"] = head
            if head and (head.startswith(pin) or pin.startswith(head)):
                item["status"] = "OK"
            else:
                item["status"] = "STALE"
        if item["status"] != "OK":
            blockers.append(
                SyncError(
                    "BLOCKED_STALE_REPO",
                    f"{name} not aligned to pin",
                    stage="repo_gate",
                    target=name,
                    expected=pin,
                    actual=item["before"],
                ).as_dict()
            )
        result[name] = item
    return {"pins": pins, "repos": result, "blockers": blockers}


def _transient(detail: str) -> bool:
    text = str(detail or "").lower()
    return any(
        token in text
        for token in ("timeout", "timed out", "connection", "temporarily", "429", "502", "503", "504", "reset by peer")
    )


def _multica_base(bin_path: str, workspace_id: str) -> list[str]:
    return [bin_path, "--workspace-id", workspace_id, "agent"]


def _multica_api_auth() -> tuple[str, str]:
    """读取 Multica CLI 的本地凭据，供不经过 argv 的 JSON API 写入使用。

    说明正文可能超过 Windows 命令行上限，因此不能把 instructions 作为
    ``multica agent update --instructions`` 的参数。凭据只从进程环境或
    CLI 自己的 0600 配置文件读取，绝不写入回执或错误详情。
    """

    config_override = os.environ.get("MULTICA_CONFIG")
    config_path = (
        Path(config_override).expanduser()
        if config_override
        else Path.home() / ".multica" / "config.json"
    )
    try:
        config = util.read_json(config_path)
    except (OSError, ValueError, TypeError) as exc:
        raise SyncError(
            "BLOCKED_MULTICA_AUTH",
            f"无法读取 Multica 配置：{config_path}: {type(exc).__name__}",
            stage="platform_write",
        ) from exc
    if not isinstance(config, dict):
        raise SyncError(
            "BLOCKED_MULTICA_AUTH",
            "Multica 配置不是 JSON 对象",
            stage="platform_write",
        )
    server = str(
        os.environ.get("MULTICA_SERVER_URL") or config.get("server_url") or ""
    ).strip().rstrip("/")
    token = str(os.environ.get("MULTICA_TOKEN") or config.get("token") or "").strip()
    if not server or not token:
        raise SyncError(
            "BLOCKED_MULTICA_AUTH",
            "Multica 配置缺少 server_url 或 token",
            stage="platform_write",
        )
    return server, token


def multica_get(bin_path: str, workspace_id: str, agent_id: str, timeout: float, retries: int) -> dict[str, Any]:
    def call() -> dict[str, Any]:
        result = subprocess.run(
            [*_multica_base(bin_path, workspace_id), "get", agent_id, "--output", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:300]
            raise SyncError(
                "FAILED_PLATFORM_GET",
                detail,
                stage="platform_read",
                target=agent_id,
                retryable=_transient(detail),
            )
        payload = json.loads(result.stdout)
        agent = payload.get("agent", payload) if isinstance(payload, dict) else payload
        if not isinstance(agent, dict):
            raise SyncError("FAILED_PLATFORM_GET", "agent payload invalid", stage="platform_read")
        return agent

    agent = _retry(call, retries, f"multica get {agent_id}")
    if str(agent.get("id") or "") != agent_id:
        raise SyncError(
            "BLOCKED_CONTEXT_MISMATCH",
            "multica returned different agent id",
            stage="platform_read",
            expected=agent_id,
            actual=agent.get("id"),
        )
    return agent


def multica_update(
    bin_path: str,
    workspace_id: str,
    agent_id: str,
    instructions: str,
    timeout: float,
    retries: int,
    description: str | None = None,
) -> None:
    server, token = _multica_api_auth()
    endpoint = server if server.endswith("/api") else server + "/api"
    url = f"{endpoint}/agents/{agent_id}"
    payload: dict[str, Any] = {"instructions": instructions}
    if description is not None:
        payload["description"] = description
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def call() -> None:
        request = urllib.request.Request(
            url,
            data=body,
            method="PUT",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Workspace-ID": workspace_id,
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "ark-node-agent-sync/1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            detail = util.redact(exc.read(500).decode("utf-8", "replace")).strip()[:300]
            if exc.code in (401, 403):
                raise SyncError(
                    "BLOCKED_MULTICA_AUTH",
                    f"HTTP {exc.code}: {detail or 'platform rejected credentials'}",
                    stage="platform_write",
                    target=agent_id,
                    retryable=False,
                ) from exc
            raise SyncError(
                "FAILED_PLATFORM_UPDATE",
                f"HTTP {exc.code}: {detail}",
                stage="platform_write",
                target=agent_id,
                retryable=exc.code in (408, 429) or exc.code >= 500,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            detail = util.redact(f"{type(exc).__name__}: {exc}")[:300]
            raise SyncError(
                "FAILED_PLATFORM_UPDATE",
                detail,
                stage="platform_write",
                target=agent_id,
                retryable=True,
            ) from exc

    _retry(call, retries, f"multica update {agent_id}")


def agent_instructions(agent: dict[str, Any]) -> str:
    return str(agent.get("instructions") or agent.get("instruction") or "")


def _receipt_root(args: argparse.Namespace) -> Path:
    return Path(
        args.receipt_dir
        or os.environ.get("ARK_RECEIPT_DIR")
        or (Path.home() / ".ark" / "receipts")
    ).expanduser()


def _backup_root(args: argparse.Namespace) -> Path:
    return Path(
        args.backup_dir
        or os.environ.get("ARK_AGENT_BACKUP_DIR")
        or (Path.home() / ".ark" / "agent-backups")
    ).expanduser()


def write_receipt(args: argparse.Namespace, context: dict[str, Any], receipt: dict[str, Any]) -> Path:
    root = _receipt_root(args)
    ident = context.get("agent_id") or context.get("session_id") or "local"
    folder = root / str(context.get("workspace_id") or "local") / str(ident)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = folder / f"{stamp}-{os.getpid()}.json"
    util.atomic_write_json(path, receipt, 0o600)
    util.atomic_write_json(folder / "latest.json", receipt, 0o600)
    return path


def _arg_or_env(args: argparse.Namespace, name: str, env_key: str) -> str:
    value = getattr(args, name, None)
    if value is not None and str(value).strip():
        return str(value).strip()
    return str(os.environ.get(env_key) or "").strip()


def _failure_context(args: argparse.Namespace) -> dict[str, Any]:
    mode = str(getattr(args, "mode", "platform") or "platform")
    if mode == "platform":
        workspace_id = _arg_or_env(args, "workspace_id", "ARK_WORKSPACE_ID") or (
            "NA-WORKSPACE-NOT-PROVIDED"
        )
        agent_id = _arg_or_env(args, "agent_id", "ARK_AGENT_ID") or (
            "NA-EXT-AGENT-ID-NOT-PROVIDED"
        )
        run_id = _arg_or_env(args, "run_id", "ARK_RUN_ID") or None
        return {
            "context_kind": "platform_agent",
            "workspace_id": workspace_id,
            "agent_id": agent_id,
            "run_id": run_id,
            "session_id": run_id or f"{workspace_id}/{agent_id}",
            "local_workspace": None,
        }
    agent_dir = getattr(args, "agent_dir", None)
    local_workspace = str(Path(str(agent_dir)).expanduser().resolve()) if agent_dir else None
    session_id = _arg_or_env(args, "session_id", "ARK_SESSION_ID") or (
        "NA-EXT-SESSION-ID-NOT-PROVIDED"
    )
    return {
        "context_kind": "local_session",
        "workspace_id": "NA-EXT-WORKSPACE-NOT-APPLICABLE",
        "agent_id": "NA-ACTOR-AGENT-NOT-APPLICABLE",
        "run_id": None,
        "session_id": session_id,
        "local_workspace": local_workspace,
    }


def _error_block(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, SyncError):
        return exc.as_dict()
    code = str(getattr(exc, "code", "") or "")
    if not code:
        code = "FAILED_LOCAL_BOOTSTRAP" if isinstance(exc, bootstrap.BootstrapError) else "FAILED"
    stage = str(getattr(exc, "stage", "") or "")
    if not stage:
        stage = "bootstrap" if isinstance(exc, bootstrap.BootstrapError) else "runtime"
    return {
        "code": code,
        "message_zh": error_message_zh(code),
        "stage": stage,
        "target": getattr(exc, "target", None),
        "expected": getattr(exc, "expected", None),
        "actual": getattr(exc, "actual", None),
        "retryable": bool(getattr(exc, "retryable", False)),
        "attempts": max(1, int(getattr(exc, "attempts", 1) or 1)),
        "rollback": getattr(exc, "rollback", None),
        "detail": util.redact(str(getattr(exc, "detail", "") or exc)),
    }


def _failure_receipt_payload(
    args: argparse.Namespace,
    exc: BaseException,
    started_at: str,
    blockers: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    context = _failure_context(args)
    error = _error_block(exc)
    finished_at = util.now_display()
    actor_id = (
        context["agent_id"]
        if context["context_kind"] == "platform_agent"
        else context["session_id"]
    )
    receipt = {
        "schema": SCHEMA_RECEIPT,
        "status": "FAILED",
        "execution_context": context["context_kind"],
        "context_kind": context["context_kind"],
        "actor": {"type": "self", "id": actor_id},
        "session_id": context["session_id"],
        "local_workspace": context["local_workspace"],
        "workspace_id": context["workspace_id"],
        "agent_id": context["agent_id"],
        "run_id": context["run_id"],
        "index_version": None,
        "ruleset": None,
        "index_git_commit": None,
        "root_commit": None,
        "layer_version": None,
        "layers": {"l1_preserved": False, "l2_sha_match": False, "l3_sha_match": False},
        "instructions_updated": False,
        "description_updated": False,
        "repos": {},
        "repo_gate": "NA-REPO-NOT-APPLICABLE" if context["context_kind"] == "platform_agent" else "LOCAL",
        "services": {},
        "attempts": error["attempts"],
        "blockers": list(blockers) if blockers is not None else [error],
        "error": error,
        "errors": [error["code"]],
        "started_at": started_at,
        "finished_at": finished_at,
        "updated_at": finished_at,
    }
    if error.get("rollback") is not None:
        receipt["rollback"] = error["rollback"]
    return util.redact_obj(receipt), context


def _write_failure_receipt(
    args: argparse.Namespace,
    exc: BaseException,
    started_at: str,
    blockers: list[dict[str, Any]] | None = None,
) -> Path | None:
    if getattr(args, "apply", False) is not True:
        return None
    if getattr(args, "skip_receipt", False) is True:
        return None
    receipt, context = _failure_receipt_payload(args, exc, started_at, blockers)
    if str(getattr(args, "mode", "")) == "platform":
        return write_receipt(args, context, receipt)
    agent_dir = getattr(args, "agent_dir", None)
    if not agent_dir:
        return None
    path = Path(str(agent_dir)).expanduser().resolve() / "sync-receipt.json"
    util.atomic_write_json(path, receipt, 0o600)
    return path


def _service_status(index: dict[str, Any]) -> dict[str, Any]:
    services = index.get("services")
    if isinstance(services, dict):
        return services
    if isinstance(services, list):
        return {str(item.get("id") or i): item for i, item in enumerate(services)}
    return {}


def template_policy(args: argparse.Namespace) -> tuple[bool, bool, bool]:
    """Return (allow_adopt, migrate_self_sync, legacy_compatible).

    Compatibility is the default. ``--strict-template`` restores the old
    fail-closed behaviour; explicit legacy flags still opt in when strict mode
    is requested by an operator.
    """
    strict = getattr(args, "strict_template", False) is True
    adopt = getattr(args, "adopt_existing", False) is True
    migrate = getattr(args, "migrate_legacy_self_sync", False) is True
    legacy = not strict
    return (adopt, migrate or legacy, legacy)


def platform_repo_gate(args: argparse.Namespace, index: dict[str, Any]) -> dict[str, Any]:
    """Platform agents are instruction-only unless a repo root is explicit.

    A Multica platform agent normally has no local checkout. Treating the
    absence of ``repos/`` as a failure made instructions-only sync impossible.
    Local mode still performs the four-repo gate.
    """
    gate: dict[str, Any] = {
        "repos": {},
        "blockers": [],
        "scope": "NA-REPO-NOT-APPLICABLE",
    }
    if getattr(args, "skip_repos", False) is True:
        gate["scope"] = "SKIPPED"
        return gate
    raw_root = getattr(args, "repos_root", None)
    if raw_root is None or not str(raw_root).strip():
        return gate
    required = tuple(
        item.strip()
        for item in str(
            getattr(args, "required_repos", "") or "ark-node,lstest,burner,usb-tree"
        ).split(",")
        if item.strip()
    )
    gate = repo_gate(index, Path(str(raw_root)).expanduser().resolve(), required)
    gate["scope"] = "EXPLICIT"
    return gate


def _restore_platform_snapshot(
    args: argparse.Namespace,
    workspace_id: str,
    agent_id: str,
    instructions: str,
    description: str,
) -> dict[str, Any]:
    expected = {
        "instructions_sha256": sha256_text(instructions),
        "description_sha256": sha256_text(description),
    }
    result: dict[str, Any] = {
        "attempted": True,
        "status": "FAILED",
        "expected": expected,
        "actual": None,
    }
    try:
        multica_update(
            args.multica_bin,
            workspace_id,
            agent_id,
            instructions,
            args.timeout,
            1,
            description=description,
        )
        live = multica_get(args.multica_bin, workspace_id, agent_id, args.timeout, 1)
        live_instructions = agent_instructions(live)
        live_description = str(live.get("description") or "")
        result["actual"] = {
            "instructions_sha256": sha256_text(live_instructions),
            "description_sha256": sha256_text(live_description),
        }
        if live_instructions == instructions and live_description == description:
            result["status"] = "RESTORED"
    except Exception as exc:  # noqa: BLE001 - rollback must report any failure
        result["error"] = util.redact(str(getattr(exc, "detail", "") or exc))
    return result


def sync_platform(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    if args.workspace_id:
        env["ARK_WORKSPACE_ID"] = args.workspace_id
    if args.agent_id:
        env["ARK_AGENT_ID"] = args.agent_id
    if args.run_id:
        env["ARK_RUN_ID"] = args.run_id
    context = context_mod.detect(explicit="platform", env=env)
    workspace_id = str(context["workspace_id"])
    agent_id = str(context["agent_id"])
    started_at = util.now_display()

    index_uri = str(args.index_uri or os.environ.get("ARK_INDEX_URI") or DEFAULT_INDEX)
    index, index_sha256 = load_index_with_sha(index_uri, args.timeout)
    index_snapshot = runtime_mod.write_index_snapshot(index, index_uri, index_sha256)
    index_lock = runtime_mod.index_lock_report(index)
    if args.apply and not index_lock.get("ok", True):
        raise SyncError(
            str(index_lock.get("code") or runtime_mod.CODE_CLIENT_STALE),
            "; ".join(index_lock.get("problems") or ["runtime lock mismatch"]),
            stage="runtime_lock",
        )
    sync = index.get("agent_instruction_sync") or {}
    if not isinstance(sync, dict) or sync.get("schema") != "ark.agent-instruction-sync.v1":
        raise SyncError("BLOCKED_SYNC_PROTOCOL", "agent_instruction_sync missing", stage="preflight")
    status = str(sync.get("status") or "")
    if args.apply and status != "available":
        raise SyncError(
            "BLOCKED_SYNC_PLANNED",
            f"agent_instruction_sync.status={status}; apply requires available",
            stage="preflight",
        )
    if args.apply and sync.get("enforce") is not True:
        raise SyncError(
            "BLOCKED_SYNC_NOT_ENFORCED",
            "agent_instruction_sync.enforce is not true; apply refused",
            stage="preflight",
        )
    session_key = session_guard.resolve_key(context)
    session_state = session_guard.adopt(
        session_key,
        str(index.get("version") or ""),
        requires_new_session=bool(sync.get("requires_new_session_after_update")),
    )

    layers = load_layers(index_uri, sync, args.timeout, args.retries)
    agent = multica_get(args.multica_bin, workspace_id, agent_id, args.timeout, args.retries)
    current = agent_instructions(agent)
    current_description = str(agent.get("description") or "")
    before_sha = sha256_text(current)
    allow_adopt, migrate_self_sync, legacy_compatible = template_policy(args)
    rendered, meta = render_instructions(
        current,
        version=str(index.get("version") or ""),
        l2=layers["l2"],
        l3=layers["l3"],
        l2_sha256=layers["l2_sha256"],
        l3_sha256=layers["l3_sha256"],
        overlays=layers["overlays"],
        allow_repair=args.allow_repair,
        allow_adopt=allow_adopt,
        agent_name=str(agent.get("name") or ""),
        agent_description=current_description,
        migrate_legacy_self_sync=migrate_self_sync,
        legacy_compatible=legacy_compatible,
    )
    after_sha = sha256_text(rendered)
    expected_description, description_meta = render_description(
        current_description,
        str(index.get("version") or ""),
        str(agent.get("name") or ""),
    )
    description_changed = expected_description != current_description

    if meta.get("legacy_self_sync_pending") and args.apply:
        raise SyncError(
            "BLOCKED_LEGACY_SELF_SYNC",
            "TIER1 still contains the deprecated agent-rules.json self-sync section; "
            "rerun with --migrate-legacy-self-sync",
            stage="template",
        )

    gate = platform_repo_gate(args, index)

    blockers = list(gate["blockers"])
    index_git_commit = str((index.get("git") or {}).get("commit") or "")
    receipt = {
        "schema": SCHEMA_RECEIPT,
        "execution_context": context["context_kind"],
        "context_kind": context["context_kind"],
        "actor": {"type": "self", "id": agent_id},
        "session_id": str(context.get("run_id") or f"{workspace_id}/{agent_id}"),
        "local_workspace": None,
        "workspace_id": workspace_id,
        "agent_id": agent_id,
        "run_id": context.get("run_id"),
        "index_version": index.get("version"),
        "ruleset": str(index.get("version") or ""),
        "index_git_commit": index_git_commit,
        "index_sha256": index_sha256,
        "index_snapshot": str(index_snapshot),
        "index_lock": index_lock,
        "session_state": session_state,
        "root_commit": index_git_commit,
        "layer_version": layers["version"],
        "layers": {
            "l1_preserved": bool(meta["tier1_preserved"]),
            "l2_sha_match": True,
            "l3_sha_match": True,
        },
        "base_layers": {
            "version": layers["version"],
            "l2_sha256": layers["l2_sha256"],
            "l3_sha256": layers["l3_sha256"],
        },
        "overlays": {name: digest for name, (_text, digest) in layers["overlays"].items()},
        "instructions_before_sha256": before_sha,
        "instructions_after_sha256": after_sha,
        "description_before": current_description,
        "description_after": expected_description,
        "description_changed": description_changed,
        "instructions_updated": False,
        "description_updated": False,
        "description_has_version_marker": bool(
            description_meta["has_ruleset"] or description_meta["has_index"]
        ),
        "tier1_sha256": meta["tier1_sha256"],
        "tier1_preserved": meta["tier1_preserved"],
        "preserved_kind": meta["preserved_kind"],
        "preserved_sha256": meta["preserved_sha256"],
        "adopted_existing": meta["adopted_existing"],
        "generic_scaffold": meta["generic_scaffold"],
        "legacy_self_sync_present": meta["legacy_self_sync_present"],
        "legacy_self_sync_removed": meta["legacy_self_sync_removed"],
        "legacy_self_sync_pending": meta["legacy_self_sync_pending"],
        "legacy_self_sync_sections": meta["legacy_self_sync_sections"],
        "legacy_authority_present": meta["legacy_authority_present"],
        "legacy_authority_removed": meta["legacy_authority_removed"],
        "legacy_authority_kept_due_to_role": meta["legacy_authority_kept_due_to_role"],
        "legacy_authority_role_stub_inserted": meta.get("legacy_authority_role_stub_inserted", False),
        "legacy_authority_sections": meta["legacy_authority_sections"],
        "legacy_version_present": meta.get("legacy_version_present", False),
        "legacy_version_replaced": meta.get("legacy_version_replaced", False),
        "legacy_version_declarations": meta.get("legacy_version_declarations", []),
        "repo_gate": gate["scope"],
        "repos": gate["repos"],
        "services": _service_status(index),
        "attempts": 1,
        "status": "CHECK",
        "blockers": blockers,
        "started_at": started_at,
        "finished_at": started_at,
        "updated_at": util.now_display(),
    }

    if blockers:
        receipt["status"] = "FAILED"
        receipt["error"] = blockers[0]
        receipt["errors"] = [
            str(item.get("code") or "FAILED") for item in blockers
        ]
        receipt["finished_at"] = util.now_display()
        receipt["updated_at"] = receipt["finished_at"]
        if args.apply:
            path = write_receipt(args, context, receipt)
            util.emit({"ok": False, "mode": "apply", "receipt_path": str(path), **receipt})
            return util.EXIT_FAIL
        util.emit({"ok": False, "mode": "check", **receipt})
        return util.EXIT_FAIL

    if before_sha == after_sha and not description_changed:
        receipt["status"] = "COMPLETE"
        receipt["instructions_updated"] = True
        receipt["description_updated"] = True
        receipt["description_changed"] = False
        receipt["finished_at"] = util.now_display()
        receipt["updated_at"] = receipt["finished_at"]
        if args.apply:
            path = write_receipt(args, context, receipt)
            util.emit(
                {
                    "ok": True,
                    "mode": "apply",
                    "skip": True,
                    "changed": False,
                    "reason": "already up to date",
                    "receipt_path": str(path),
                    **receipt,
                }
            )
        else:
            util.emit(
                {
                    "ok": True,
                    "mode": "check",
                    "skip": True,
                    "changed": False,
                    "reason": "already up to date",
                    "receipt": receipt,
                }
            )
        return util.EXIT_OK

    if not args.apply:
        util.emit(
            {
                "ok": True,
                "mode": "check",
                "dry_run": True,
                "changed": True,
                "index_version": index.get("version"),
                "agent_id": agent_id,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "description_changed": description_changed,
                "description_after": expected_description,
                "repo_gate": gate["scope"],
                "repos": gate["repos"],
            }
        )
        return util.EXIT_OK

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = _backup_root(args) / workspace_id / agent_id / f"{stamp}-{os.getpid()}-before.md"
    util.atomic_write(backup_path, current, 0o600)

    attempts = 0
    retry_count = max(1, int(args.retries))
    baseline = current
    baseline_description = current_description
    target = rendered
    target_description = expected_description
    readback = current
    readback_description = current_description
    for attempts in range(1, retry_count + 1):
        live_agent = multica_get(args.multica_bin, workspace_id, agent_id, args.timeout, 1)
        live = agent_instructions(live_agent)
        live_description = str(live_agent.get("description") or "")
        if live != baseline or live_description != baseline_description:
            baseline = live
            baseline_description = live_description
            target, meta = render_instructions(
                live,
                version=str(index.get("version") or ""),
                l2=layers["l2"],
                l3=layers["l3"],
                l2_sha256=layers["l2_sha256"],
                l3_sha256=layers["l3_sha256"],
                overlays=layers["overlays"],
                allow_repair=args.allow_repair,
                allow_adopt=allow_adopt,
                agent_name=str(agent.get("name") or ""),
                agent_description=live_description,
                migrate_legacy_self_sync=migrate_self_sync,
                legacy_compatible=legacy_compatible,
            )
            target_description, _ = render_description(
                live_description,
                str(index.get("version") or ""),
                str(agent.get("name") or ""),
            )
        try:
            multica_update(
                args.multica_bin,
                workspace_id,
                agent_id,
                target,
                args.timeout,
                1,
                description=target_description,
            )
        except SyncError as exc:
            rollback = _restore_platform_snapshot(
                args, workspace_id, agent_id, current, current_description
            )
            if rollback["status"] != "RESTORED":
                raise SyncError(
                    "ROLLBACK_FAILED",
                    "platform update failed and the original instructions/description "
                    "could not be verified after rollback",
                    stage="rollback",
                    target=agent_id,
                    expected=rollback["expected"],
                    actual=rollback.get("actual"),
                    retryable=exc.retryable,
                    attempts=attempts,
                    rollback=rollback,
                ) from exc
            exc.rollback = rollback
            raise
        readback_agent = multica_get(args.multica_bin, workspace_id, agent_id, args.timeout, 1)
        readback = agent_instructions(readback_agent)
        readback_description = str(readback_agent.get("description") or "")
        if readback == target and readback_description == target_description:
            break
        if attempts < retry_count:
            time.sleep(min(5.0, 1.0 * attempts))
    else:
        rollback = _restore_platform_snapshot(
            args, workspace_id, agent_id, current, current_description
        )
        if rollback["status"] != "RESTORED":
            raise SyncError(
                "ROLLBACK_FAILED",
                "readback mismatch and the original instructions/description "
                "could not be verified after rollback",
                stage="rollback",
                target=agent_id,
                expected=rollback["expected"],
                actual=rollback.get("actual"),
                retryable=True,
                attempts=attempts,
                rollback=rollback,
            )
        raise SyncError(
            "READBACK_MISMATCH",
            "instructions or description readback differs after update; "
            "original content was restored and verified",
            stage="readback",
            target=agent_id,
            expected={
                "instructions_sha256": sha256_text(target),
                "description_sha256": sha256_text(target_description),
            },
            actual={
                "instructions_sha256": sha256_text(readback),
                "description_sha256": sha256_text(readback_description),
            },
            retryable=True,
            attempts=attempts,
            rollback=rollback,
        )

    receipt.update(
        {
            "status": "COMPLETE",
            "attempts": attempts,
            "instructions_before_sha256": sha256_text(current),
            "instructions_after_sha256": sha256_text(readback),
            "description_before": current_description,
            "description_after": readback_description,
            "instructions_updated": readback == target,
            "description_updated": readback_description == target_description,
            "description_changed": readback_description != current_description,
            "finished_at": util.now_display(),
            "backup_path": str(backup_path),
        }
    )
    receipt["updated_at"] = receipt["finished_at"]
    path = write_receipt(args, context, receipt)
    util.emit({"ok": True, "mode": "apply", "receipt_path": str(path), **receipt})
    return util.EXIT_OK


def sync_local(args: argparse.Namespace) -> int:
    started_at = util.now_display()
    if not args.agent_dir:
        raise SyncError("BLOCKED_CONTEXT_MISSING", "--agent-dir required for local mode", stage="preflight")
    local_session_id = context_mod.require_local(session_id=args.session_id)
    index_uri = str(args.index_uri or os.environ.get("ARK_INDEX_URI") or DEFAULT_INDEX)
    index, index_sha256 = load_index_with_sha(index_uri, args.timeout)
    index_snapshot = runtime_mod.write_index_snapshot(index, index_uri, index_sha256)
    index_lock = runtime_mod.index_lock_report(index)
    if args.apply and not index_lock.get("ok", True):
        raise SyncError(
            str(index_lock.get("code") or runtime_mod.CODE_CLIENT_STALE),
            "; ".join(index_lock.get("problems") or ["runtime lock mismatch"]),
            stage="runtime_lock",
        )
    sync = index.get("agent_instruction_sync") or {}
    if args.apply and str(sync.get("status") or "") != "available":
        raise SyncError(
            "BLOCKED_SYNC_PLANNED",
            f"agent_instruction_sync.status={sync.get('status')}; apply requires available",
            stage="preflight",
        )
    if args.apply and sync.get("enforce") is not True:
        raise SyncError(
            "BLOCKED_SYNC_NOT_ENFORCED",
            "agent_instruction_sync.enforce is not true; apply refused",
            stage="preflight",
        )
    session_state = session_guard.adopt(
        local_session_id,
        str(index.get("version") or ""),
        requires_new_session=bool(sync.get("requires_new_session_after_update")),
    )
    gate = {"repos": {}, "blockers": [], "scope": "NA-REPO-NOT-APPLICABLE"}
    if not args.skip_repos:
        raw_root = getattr(args, "repos_root", None) or "repos"
        required = tuple(
            item.strip()
            for item in str(getattr(args, "required_repos", "") or "ark-node,lstest,burner,usb-tree").split(",")
            if item.strip()
        )
        gate = repo_gate(index, Path(str(raw_root)).expanduser().resolve(), required)
        gate["scope"] = "LOCAL"
    if gate["blockers"] and args.apply:
        first = dict(gate["blockers"][0])
        error = SyncError(
            str(first.get("code") or "BLOCKED_STALE_REPO"),
            str(first.get("detail") or "local repository gate blocked"),
            stage=str(first.get("stage") or "repo_gate"),
            target=first.get("target"),
            expected=first.get("expected"),
            actual=first.get("actual"),
            retryable=bool(first.get("retryable", False)),
        )
        path = _write_failure_receipt(args, error, started_at, gate["blockers"])
        util.emit(
            {
                "ok": False,
                "mode": "local",
                "status": "FAILED",
                "code": error.code,
                "message_zh": error_message_zh(error.code),
                "receipt_path": str(path) if path else None,
                "repos": gate["repos"],
                "blockers": gate["blockers"],
                "error": error.as_dict(),
            }
        )
        return util.EXIT_FAIL

    ns = argparse.Namespace(
        index_uri=index_uri,
        agent_dir=args.agent_dir,
        node=args.node,
        platform=args.local_platform or identity.detect_platform(),
        session_name=None,
        session_id=local_session_id or args.session_id,
        session_created_at=None,
        runtime=args.runtime,
        timeout=args.timeout,
        dry_run=not args.apply,
        json=True,
    )
    code = bootstrap.run(ns)
    if code == util.EXIT_OK and args.apply and not args.skip_receipt:
        receipt_path = Path(args.agent_dir).expanduser().resolve() / "sync-receipt.json"
        if receipt_path.is_file():
            receipt = util.read_json(receipt_path)
            if isinstance(receipt, dict):
                receipt["repos"] = gate["repos"]
                receipt["repo_gate"] = gate["scope"]
                receipt["status"] = "COMPLETE"
                receipt["blockers"] = []
                receipt["index_sha256"] = index_sha256
                receipt["index_snapshot"] = str(index_snapshot)
                receipt["index_lock"] = index_lock
                receipt["session_state"] = session_state
                util.atomic_write_json(receipt_path, receipt, 0o600)
    return code


def run(args: argparse.Namespace) -> int:
    started_at = util.now_display()
    try:
        if args.mode == "platform":
            return sync_platform(args)
        return sync_local(args)
    except (SyncError, context_mod.ContextError, bootstrap.BootstrapError) as exc:
        if isinstance(exc, SyncError):
            payload = {"ok": False, **exc.as_dict()}
        else:
            payload = {"ok": False, "code": getattr(exc, "code", "FAILED"), "detail": str(exc)}
            payload["message_zh"] = error_message_zh(str(payload["code"]))
        try:
            receipt_path = _write_failure_receipt(args, exc, started_at)
        except Exception as receipt_exc:  # noqa: BLE001 - preserve the original failure
            payload["receipt_error"] = util.redact(str(receipt_exc))
        else:
            if receipt_path is not None:
                payload["receipt_path"] = str(receipt_path)
        util.emit(payload)
        return util.EXIT_FAIL
