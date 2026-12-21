"""节点身份解析：node_id 来源判定、平台识别与本地持久化。

优先级
------
``显式参数 > 环境变量 ARK_NODE_ID > ~/.config/ark/node.json > 主机名推导``。
来源写入 ``source`` 字段（``arg|env|file|hostname|NAVS``），便于排查“为什么这台
机器叫这个名字”。

安全边界
--------
持久化文件只保存 node_id / hostname / platform / role / created_at，
**绝不**保存任何口令、token 或私钥；写入使用原子写并固定 600 权限。
"""

from __future__ import annotations

import ipaddress
import os
import platform as _platform
import re
import socket
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

from . import util

SCHEMA_IDENTITY = "ark-node-identity.v1"
DEFAULT_ROLE = "node"
NA_NODE_ID = "NA-NODE-ID-NOT-PROVIDED"
NA_HOSTNAME = "NA-HOSTNAME-NOT-PROVIDED"
NA_PRIMARY_IP = "NA-DECLARED-IP-NOT-PROVIDED"
NA_REACHABILITY = "NA-REACHABILITY-NOT-CHECKED"
DEFAULT_STORAGE_API = "http://10.11.63.24:8090"

# node_id 允许的字符集；主机名里其余字符统一折叠为 "-"。
_INVALID_ID_CHARS = re.compile(r"[^a-z0-9._-]+")


def detect_platform() -> str:
    """返回 linux / windows / macos 之一。"""
    system = (_platform.system() or "").strip().lower()
    if system == "windows":
        return "windows"
    if system == "darwin":
        return "macos"
    if system == "linux":
        return "linux"
    # 未知系统按运行环境兜底，保证 schema 里的枚举始终有效。
    return "windows" if os.name == "nt" else "linux"


def detect_arch() -> str:
    return (_platform.machine() or "unknown").strip() or "unknown"


def state_path() -> Path:
    """身份文件位置：``$ARK_NODE_HOME/node.json``（默认 ~/.config/ark/node.json）。"""
    return util.home_dir() / "node.json"


def derive_node_id(hostname: str) -> str:
    """由主机名推导 node_id：小写、去域名、非法字符替换为 ``-``。"""
    text = (hostname or "").strip().lower()
    text = text.split(".", 1)[0]
    text = _INVALID_ID_CHARS.sub("-", text)
    text = text.strip("-")
    return text or NA_NODE_ID


def _observed_hostname(explicit: Optional[str] = None) -> tuple[str, str]:
    """返回当前主机名和来源；无法读取时使用 NAVS。"""
    if explicit and str(explicit).strip():
        return str(explicit).strip(), "arg"
    env_host = (os.environ.get("ARK_NODE_HOSTNAME") or "").strip()
    if env_host:
        return env_host, "env"
    try:
        host = (socket.gethostname() or "").strip()
    except OSError:
        host = ""
    if host:
        return host, "hostname"
    for key in ("COMPUTERNAME", "HOSTNAME"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value, "env"
    return NA_HOSTNAME, "NAVS"


def _is_ipv4(value: str, *, allow_loopback: bool = True) -> bool:
    try:
        address = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return False
    if address.version != 4 or address.is_unspecified or address.is_link_local:
        return False
    if address.is_loopback and not allow_loopback:
        return False
    return True


def _collect_ipv4(hostname: str, seed: str = "") -> list[str]:
    """收集本机可解析的 IPv4；只用于 provenance，不落盘。"""
    values: list[str] = []
    candidates = [seed, hostname, socket.getfqdn()]
    for candidate in candidates:
        candidate = str(candidate or "").strip()
        if not candidate or candidate == NA_HOSTNAME:
            continue
        try:
            addresses = socket.gethostbyname_ex(candidate)[2]
        except OSError:
            addresses = []
        for address in addresses:
            if _is_ipv4(address):
                values.append(address)
        try:
            infos = socket.getaddrinfo(candidate, None, socket.AF_INET, socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            address = info[4][0]
            if _is_ipv4(address):
                values.append(address)
    unique = list(dict.fromkeys(values))
    return sorted(unique, key=lambda item: tuple(int(part) for part in item.split(".")))


def _route_probe_ip(storage_api: str) -> str:
    """通过 UDP 路由表探测到 8090 的主 IP；不发送业务请求。"""
    endpoint = str(storage_api or DEFAULT_STORAGE_API).strip() or DEFAULT_STORAGE_API
    parsed = urllib.parse.urlparse(endpoint if "://" in endpoint else "http://" + endpoint)
    host = parsed.hostname or "10.11.63.24"
    port = parsed.port or 8090
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
        if not infos:
            return ""
        target = infos[0][4][0]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.35)
            sock.connect((target, port))
            address = sock.getsockname()[0]
        return address if _is_ipv4(address, allow_loopback=False) else ""
    except (OSError, ValueError):
        return ""


def _network_identity(hostname: str, storage_api: str) -> tuple[str, list[str], str]:
    route_ip = _route_probe_ip(storage_api)
    addresses = _collect_ipv4(hostname, route_ip)
    primary = route_ip
    source = "udp-route" if route_ip else "NAVS"
    if not primary:
        primary = next((address for address in addresses
                        if _is_ipv4(address, allow_loopback=False)), "")
        source = "hostname" if primary else "NAVS"
    if not primary:
        primary = NA_PRIMARY_IP
    return primary, addresses, source


def _read_state(path: Path) -> Dict[str, Any]:
    try:
        data = util.read_json(path)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _persist(
    path: Path,
    existing: Dict[str, Any],
    node_id: str,
    hostname: str,
    platform_name: str,
    role: str,
) -> None:
    """首次解析（source != file）时落盘；同一身份重复解析保持幂等。"""
    if (existing.get("schema") == SCHEMA_IDENTITY
            and existing.get("node_id") == node_id
            and existing.get("hostname") == hostname):
        return
    created_at = str(existing.get("created_at") or "").strip() or util.now_display()
    util.ensure_private_dir(path.parent)
    util.atomic_write_json(
        path,
        {
            "schema": SCHEMA_IDENTITY,
            "node_id": node_id,
            "hostname": hostname,
            "platform": platform_name,
            "role": role,
            "created_at": created_at,
        },
        0o600,
    )


def resolve(node_id: Optional[str] = None, root: Optional[str] = None,
            hostname: Optional[str] = None,
            storage_api: Optional[str] = None) -> Dict[str, Any]:
    """解析本机身份，返回 ``ark-node-identity.v1`` 字典。"""
    platform_name = detect_platform()
    arch = detect_arch()
    role = (os.environ.get("ARK_NODE_ROLE") or DEFAULT_ROLE).strip() or DEFAULT_ROLE

    path = state_path()
    state = _read_state(path)
    observed_hostname, hostname_source = _observed_hostname(hostname)
    if observed_hostname == NA_HOSTNAME:
        stored_hostname = str(state.get("hostname") or "").strip()
        if stored_hostname and stored_hostname != NA_HOSTNAME:
            observed_hostname, hostname_source = stored_hostname, "state"

    explicit = (node_id or "").strip()
    env_id = (os.environ.get("ARK_NODE_ID") or "").strip()
    file_id = str(state.get("node_id") or "").strip()
    if file_id == NA_NODE_ID:
        # A previous transient failure must not pin the node to the NAVS
        # placeholder forever; retry hostname derivation on the next run.
        file_id = ""

    if explicit:
        resolved_id, source = explicit, "arg"
    elif env_id:
        resolved_id, source = env_id, "env"
    elif file_id:
        resolved_id, source = file_id, "file"
    else:
        if observed_hostname == NA_HOSTNAME:
            resolved_id, source = NA_NODE_ID, "NAVS"
        else:
            resolved_id, source = derive_node_id(observed_hostname), "hostname"

    work_root = str(Path(root).expanduser()) if root else str(Path.home())
    primary_ip, ip_addresses, ip_source = _network_identity(
        observed_hostname,
        storage_api or os.environ.get("ARK_STORAGE_API") or DEFAULT_STORAGE_API,
    )

    result: Dict[str, Any] = {
        "schema": SCHEMA_IDENTITY,
        "node_id": resolved_id,
        "hostname": observed_hostname,
        "hostname_source": hostname_source,
        "primary_ip": primary_ip,
        "primary_ip_is_reachable": NA_REACHABILITY,
        "primary_ip_reachability_note": "route selection only; run ark-node netcheck for TCP/HTTP/trust facts",
        "ip_addresses": ip_addresses,
        "ip_source": ip_source,
        "platform": platform_name,
        "arch": arch,
        "role": role,
        "source": source,
        "root": work_root,
        "paths": util.path_summary(),
        "resolved_at": util.now_display(),
    }

    if source != "file" and resolved_id != NA_NODE_ID:
        _persist(path, state, resolved_id, observed_hostname, platform_name, role)

    return result


def run(args: Any) -> int:
    """``ark-node identity`` 入口。"""
    try:
        result = resolve(
            getattr(args, "node_id", None),
            getattr(args, "root", None),
            getattr(args, "hostname", None),
            getattr(args, "storage_api", None),
        )
    except Exception as exc:  # 不把 traceback 抛给调度器
        util.info("identity: " + util.redact(str(exc)))
        return util.EXIT_FAIL

    if getattr(args, "json", False):
        util.emit(result)
    else:
        print(f"node_id: {result['node_id']}")
        print(f"hostname: {result['hostname']}")
        print(f"platform: {result['platform']}")
    return util.EXIT_OK
