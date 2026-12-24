#!/usr/bin/env python3
"""离线、确定性的 NoahsArk 通用 L2/L3 智能体层包构建器与完整性校验器。

输入：``--source-dir`` 中由 ark-kb 维护的 ``l2.md`` / ``l3.md``（含层标记）。
输出：``--out-dir`` 内的自洽包 ``manifest.json`` + ``l2.md`` + ``l3.md``（层正文）。

包内 ``l2.md`` / ``l3.md`` 是源层文档**去包络后的正文**：源文件必须各含恰好一对
``L2_BASE`` / ``L3_SYSTEM`` 标记，构建时校验后抽取中间正文写入包；``ark_node.bootstrap``
会给该正文重新套上标记，从而在 ``agent.md`` 中得到恰好一个 L1/L2/L3 标记块。

manifest 契约（``ark.noahsark-agent-layers.v1``）::

    {
      "schema": "ark.noahsark-agent-layers.v1",
      "node": "generic",
      "role": "generic",
      "version": "v1.0.0",
      "layers": {
        "l2": {"uri": "l2.md", "version": "v1.0.0", "bytes": <int>, "sha256": "<64 位小写 hex>"},
        "l3": {"uri": "l3.md", "version": "v1.0.0", "bytes": <int>, "sha256": "<64 位小写 hex>"}
      }
    }

约束（任一不满足即失败，且构建阶段先校验全部内容再落盘）：

- 只用标准库、不联网、不访问 git，输出确定（无时间戳、键排序固定）。
- 包内只允许 ``l2`` / ``l3`` 两层；``uri`` 必须是相对名 ``l2.md`` / ``l3.md``。
- 源 ``l2.md`` 必须且只能含一对 ``L2_BASE`` 标记，源 ``l3.md`` 必须且只能含一对
  ``L3_SYSTEM`` 标记；开始标记必须早于结束标记；标记之间正文非空。
- 包内正文不得再含任何 L1/L2/L3 标记标签（否则 bootstrap 重新包裹会嵌套重复）。
- 任何 ``L1_ROLE`` 标记（HTML 注释形态）一律拒绝；正文里提到 ``L1`` 名称不算标记。
- 拒绝 pvm1005 专属停用说明，以及覆盖/替换 L1 的指令。
- 拒绝缺失、空、非法 UTF-8 的层文件，以及非规范字段的 manifest。

``--check`` 模式只读取已生成的包，校验引用完整性、字节数与 sha256 以及内容规则，
不发起任何网络请求。

退出码：0 成功；1 校验失败；2 用法错误；3 源文件缺失。
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

MANIFEST_SCHEMA = "ark.noahsark-agent-layers.v1"
MANIFEST_NAME = "manifest.json"
AGENT_SCOPE = "generic"
AGENT_VERSION = "v1.0.0"

# 层 -> 标记名前缀；文件 -> 相对 uri 与标记前缀同源维护。
LAYERS = ("l2", "l3")
LAYER_FILES = {"l2": "l2.md", "l3": "l3.md"}
LAYER_MARKERS = {"l2": "L2_BASE", "l3": "L3_SYSTEM"}
L1_MARKER = "L1_ROLE"

MANIFEST_KEYS = frozenset(("schema", "node", "role", "version", "layers"))
LAYER_KEYS = frozenset(("uri", "version", "bytes", "sha256"))
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
LAYER_VERSION_LITERAL_RE = re.compile(r"layer_version\s*=\s*v\d+\.\d+\.\d+")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_NO_SOURCE = 3


class LayerError(Exception):
    """带退出码的校验错误；调用方据此返回非零退出码。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- 标记与内容


def _marker_tag(name):
    """匹配 ``<!-- NAME -->`` 形态的标记（允许注释内空白），仅统计标签，不匹配正文散文。"""
    return re.compile(r"<!--\s*" + re.escape(name) + r"\s*-->")


def validate_layer_markers(layer, text):
    """校验某层标记恰好一对、顺序正确、正文非空，且不含任何 L1 标记。"""
    name = LAYER_MARKERS[layer]
    begin = name + ":BEGIN"
    end = name + ":END"
    begins = list(_marker_tag(begin).finditer(text))
    ends = list(_marker_tag(end).finditer(text))
    if len(begins) != 1:
        raise LayerError(
            EXIT_FAILED,
            "%s 层必须包含且仅包含一个 %s 开始标记（实际 %d 个）" % (layer, begin, len(begins)),
        )
    if len(ends) != 1:
        raise LayerError(
            EXIT_FAILED,
            "%s 层必须包含且仅包含一个 %s 结束标记（实际 %d 个）" % (layer, end, len(ends)),
        )
    if begins[0].start() > ends[0].start():
        raise LayerError(EXIT_FAILED, "%s 层 %s 开始标记必须早于结束标记" % (layer, name))
    body = text[begins[0].end():ends[0].start()].strip()
    if not body:
        raise LayerError(EXIT_FAILED, "%s 层标记之间正文为空" % layer)
    for which in ("BEGIN", "END"):
        l1_tag = L1_MARKER + ":" + which
        if _marker_tag(l1_tag).search(text):
            raise LayerError(
                EXIT_FAILED, "%s 层禁止包含 L1 标记（%s）" % (layer, l1_tag)
            )


_DISABLE_ZH = ("禁用", "停用", "禁止", "关闭", "停掉", "下线", "废弃", "移除", "去掉")
_DISABLE_EN = re.compile(
    r"\b(?:disabled|disable|decommission(?:ed)?|deprecated|retired|turned? off)\b",
    re.IGNORECASE,
)


def _mentions_pvm1005_disabled(text):
    """pvm1005 出现在停用/禁用语境时判定为节点专属停用说明。"""
    for match in re.finditer(r"pvm1005", text, re.IGNORECASE):
        window = text[max(0, match.start() - 80):match.end() + 80]
        if any(word in window for word in _DISABLE_ZH):
            return True
        if _DISABLE_EN.search(window):
            return True
    return False


_OVERWRITE_ZH = ("覆盖", "替换", "改写", "覆写", "冲掉")
_OVERWRITE_EN = ("overwrite", "replace", "blank out", "erase", "wipe")
_NEGATION_ZH = re.compile(r"(不|勿|禁|别|无|未|莫)")
_NEGATION_EN = re.compile(r"(not|never|don't|do not|cannot|no|without)\s*$")


def _mentions_overwrite_l1(text):
    """识别“覆盖/替换 L1”的正向指令；否定语境（不要/禁止/不得覆盖 L1）放行。"""
    for verb in _OVERWRITE_ZH:
        pattern = re.escape(verb) + r"\s*(?:L1|第一层|L1[_ ]?ROLE)"
        for match in re.finditer(pattern, text, re.IGNORECASE):
            if _NEGATION_ZH.search(text[max(0, match.start() - 6):match.start()]):
                continue
            return True
    lowered = text.lower()
    for verb in _OVERWRITE_EN:
        pattern = re.escape(verb) + r"[^.\n]{0,20}?\bl1(?:_role)?\b"
        for match in re.finditer(pattern, lowered):
            if _NEGATION_EN.search(lowered[max(0, match.start() - 12):match.start()]):
                continue
            return True
    return False


def validate_generic_content(layer, text):
    """通用层内容门禁：拒绝节点专属停用说明与覆盖 L1 的指令。"""
    if _mentions_pvm1005_disabled(text):
        raise LayerError(
            EXIT_FAILED, "%s 层含 pvm1005 专属停用说明，通用层不允许" % layer
        )
    if _mentions_overwrite_l1(text):
        raise LayerError(EXIT_FAILED, "%s 层含覆盖/替换 L1 的指令，通用层不允许" % layer)


def _extract_layer_body(layer, text):
    """取出标记之间的正文（源层文档已校验恰好一对标记、顺序正确）。"""
    name = LAYER_MARKERS[layer]
    begin = _marker_tag(name + ":BEGIN").search(text)
    end = _marker_tag(name + ":END").search(text)
    return text[begin.end():end.start()].strip("\n")


def validate_package_body(layer, text):
    """校验包内正文（已去包络）：不得再含任何标记标签，且内容门禁通过。

    ark_node.bootstrap 会给正文重新套上 L2_BASE / L3_SYSTEM 标记；正文若自带标签
    就会形成嵌套重复块，因此这里拒绝任何 L1/L2/L3 标记标签。
    """
    for which in ("BEGIN", "END"):
        for name in (L1_MARKER, LAYER_MARKERS["l2"], LAYER_MARKERS["l3"]):
            if _marker_tag(name + ":" + which).search(text):
                raise LayerError(
                    EXIT_FAILED,
                    "%s 层正文不得包含标记标签 %s:%s（会导致 bootstrap 重复包裹）"
                    % (layer, name, which),
                )
    match = LAYER_VERSION_LITERAL_RE.search(text)
    if match:
        raise LayerError(
            EXIT_FAILED,
            "%s ????????????? %r?????? manifest ? layer_version"
            % (layer, match.group(0)),
        )
    validate_generic_content(layer, text)


def read_layer(source_dir, layer):
    """读取并校验一层源文件，返回去包络后的正文 UTF-8 字节。"""
    path = source_dir / LAYER_FILES[layer]
    if not path.is_file():
        raise LayerError(EXIT_NO_SOURCE, "缺少 %s 层源文件：%s" % (layer, path))
    data = path.read_bytes()
    if not data:
        raise LayerError(EXIT_FAILED, "%s 层源文件为空：%s" % (layer, path))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LayerError(EXIT_FAILED, "%s 层不是合法 UTF-8：%s" % (layer, exc))
    # Checkout line endings must not change published bytes: a Windows worktree
    # (CRLF) and the release git worktree (LF) have to build the same package.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    validate_layer_markers(layer, text)
    body = _extract_layer_body(layer, text)
    validate_package_body(layer, body)
    return body.encode("utf-8")


# ---------------------------------------------------------------- manifest


def build_manifest(layers_bytes):
    """由已校验的层字节构造规范 manifest（不含时间戳，保证确定）。"""
    layers = {}
    for layer in LAYERS:
        data = layers_bytes[layer]
        layers[layer] = {
            "uri": LAYER_FILES[layer],
            "version": AGENT_VERSION,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return {
        "schema": MANIFEST_SCHEMA,
        "node": AGENT_SCOPE,
        "role": AGENT_SCOPE,
        "version": AGENT_VERSION,
        "layers": layers,
    }


def canonical_manifest_text(manifest):
    """确定性的 manifest 序列化：键排序、固定缩进、以换行结尾。"""
    return json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def validate_manifest(manifest):
    """校验 manifest 为规范契约：精确字段集、generic 作用域、固定版本、仅 l2/l3。"""
    if not isinstance(manifest, dict):
        raise LayerError(EXIT_FAILED, "manifest 顶层必须是对象")
    if set(manifest.keys()) != set(MANIFEST_KEYS):
        extra = sorted(set(manifest.keys()) - set(MANIFEST_KEYS))
        missing = sorted(set(MANIFEST_KEYS) - set(manifest.keys()))
        raise LayerError(
            EXIT_FAILED,
            "manifest 字段非规范（多出 %s / 缺少 %s）" % (extra, missing),
        )
    if manifest["schema"] != MANIFEST_SCHEMA:
        raise LayerError(EXIT_FAILED, "manifest.schema 必须是 %s" % MANIFEST_SCHEMA)
    if manifest["node"] != AGENT_SCOPE:
        raise LayerError(EXIT_FAILED, "manifest.node 必须是 %s" % AGENT_SCOPE)
    if manifest["role"] != AGENT_SCOPE:
        raise LayerError(EXIT_FAILED, "manifest.role 必须是 %s" % AGENT_SCOPE)
    if manifest["version"] != AGENT_VERSION:
        raise LayerError(EXIT_FAILED, "manifest.version 必须是 %s" % AGENT_VERSION)

    layers = manifest["layers"]
    if not isinstance(layers, dict) or set(layers.keys()) != set(LAYERS):
        raise LayerError(EXIT_FAILED, "manifest.layers 必须且只能包含 l2 和 l3")
    for layer in LAYERS:
        spec = layers[layer]
        if not isinstance(spec, dict):
            raise LayerError(EXIT_FAILED, "manifest.layers.%s 必须是对象" % layer)
        if set(spec.keys()) != set(LAYER_KEYS):
            raise LayerError(
                EXIT_FAILED,
                "manifest.layers.%s 字段非规范（只允许 uri/version/bytes/sha256）：%s"
                % (layer, sorted(spec.keys())),
            )
        if spec["uri"] != LAYER_FILES[layer]:
            raise LayerError(
                EXIT_FAILED,
                "manifest.layers.%s.uri 必须是相对名 %s（实际 %r）"
                % (layer, LAYER_FILES[layer], spec["uri"]),
            )
        if spec["version"] != AGENT_VERSION:
            raise LayerError(
                EXIT_FAILED,
                "manifest.layers.%s.version 必须是 %s" % (layer, AGENT_VERSION),
            )
        if not isinstance(spec["bytes"], int) or isinstance(spec["bytes"], bool) or spec["bytes"] <= 0:
            raise LayerError(EXIT_FAILED, "manifest.layers.%s.bytes 必须是正整数" % layer)
        if not isinstance(spec["sha256"], str) or not SHA256_RE.match(spec["sha256"]):
            raise LayerError(
                EXIT_FAILED, "manifest.layers.%s.sha256 必须是 64 位小写十六进制" % layer
            )


# ---------------------------------------------------------------- 构建 / 校验


def _atomic_write(path, data):
    """同目录临时文件 + 原子替换，避免半写。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".agent-layers-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def build(source_dir, out_dir):
    """先校验全部层再落盘，生成自洽包并返回 manifest。"""
    if not source_dir.is_dir():
        raise LayerError(EXIT_NO_SOURCE, "源目录不存在：%s" % source_dir)
    layers_bytes = {layer: read_layer(source_dir, layer) for layer in LAYERS}
    manifest = build_manifest(layers_bytes)
    validate_manifest(manifest)

    out_dir.mkdir(parents=True, exist_ok=True)
    for layer in LAYERS:
        _atomic_write(out_dir / LAYER_FILES[layer], layers_bytes[layer])
    _atomic_write(out_dir / MANIFEST_NAME, canonical_manifest_text(manifest).encode("utf-8"))
    return manifest


def check_package(out_dir):
    """离线校验已生成的包：引用完整、bytes/sha256 一致、内容规则通过。"""
    manifest_path = out_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise LayerError(EXIT_NO_SOURCE, "缺少 manifest：%s" % manifest_path)
    try:
        manifest = json.loads(manifest_path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LayerError(EXIT_FAILED, "manifest 无法解析：%s" % exc)
    validate_manifest(manifest)

    for layer in LAYERS:
        spec = manifest["layers"][layer]
        path = out_dir / spec["uri"]
        if not path.is_file():
            raise LayerError(EXIT_FAILED, "manifest 引用的文件不存在：%s" % path)
        data = path.read_bytes()
        if len(data) != spec["bytes"]:
            raise LayerError(
                EXIT_FAILED,
                "%s 层字节数不符（清单 %d / 实际 %d）" % (layer, spec["bytes"], len(data)),
            )
        actual = hashlib.sha256(data).hexdigest()
        if actual != spec["sha256"]:
            raise LayerError(
                EXIT_FAILED,
                "%s 层 sha256 不符（清单 %s / 实际 %s）" % (layer, spec["sha256"], actual),
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise LayerError(EXIT_FAILED, "%s 层不是合法 UTF-8：%s" % (layer, exc))
        validate_package_body(layer, text)
    return manifest


# ---------------------------------------------------------------- CLI


def build_parser():
    parser = argparse.ArgumentParser(
        prog="build-agent-layers.py",
        description="构建或校验 NoahsArk 通用 L2/L3 智能体层包（离线、确定性、仅标准库）。",
    )
    parser.add_argument("--source-dir", help="含 l2.md / l3.md 的源目录（构建模式必填）")
    parser.add_argument("--out-dir", required=True, help="生成包所在目录（manifest 与层文件）")
    parser.add_argument("--layer-version", default=AGENT_VERSION,
                        help="不可变层版本，例如 v1.0.1")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验 --out-dir 中已生成的包，不构建、不联网",
    )
    return parser


def _emit(obj, stream):
    json.dump(obj, stream, ensure_ascii=False, indent=2, sort_keys=True)
    stream.write("\n")


def main(argv=None):
    args = build_parser().parse_args(argv)
    global AGENT_VERSION
    if not re.match(r"^v\d+\.\d+\.\d+$", str(args.layer_version)):
        _emit({"ok": False, "code": EXIT_USAGE, "error": "layer-version must look like v1.2.3"}, sys.stderr)
        return EXIT_USAGE
    AGENT_VERSION = str(args.layer_version)
    out_dir = Path(args.out_dir).expanduser().resolve()
    try:
        if args.check:
            manifest = check_package(out_dir)
            payload = {
                "ok": True,
                "mode": "check",
                "out_dir": str(out_dir),
                "version": manifest["version"],
                "layers": {layer: manifest["layers"][layer]["uri"] for layer in LAYERS},
            }
        else:
            if not args.source_dir:
                raise LayerError(EXIT_USAGE, "构建模式必须提供 --source-dir")
            source_dir = Path(args.source_dir).expanduser().resolve()
            manifest = build(source_dir, out_dir)
            payload = {"ok": True, "mode": "build", "out_dir": str(out_dir), "manifest": manifest}
    except LayerError as exc:
        _emit({"ok": False, "code": exc.code, "error": exc.message}, sys.stderr)
        return exc.code
    _emit(payload, sys.stdout)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
