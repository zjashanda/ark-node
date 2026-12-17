# Network reachability and endpoint discovery for ark-node.
# primary_ip is route selection only; TCP, HTTP health and CIDR trust are
# reported separately so upload never mislabels a network failure as auth.
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Optional

from . import identity, util

SCHEMA = "ark-node-netcheck.v1"
ERROR_UNREACHABLE = "BLOCKED_SERVICE_UNREACHABLE"
ERROR_NOT_TRUSTED = "BLOCKED_NETWORK_NOT_TRUSTED"
ERROR_NO_ENDPOINT = "BLOCKED_ENDPOINT_NOT_FOUND"
ERROR_UNHEALTHY = "BLOCKED_SERVICE_UNHEALTHY"
ERROR_CONFIG = "BLOCKED_NETWORK_CONFIG"
NA_TRUST = "NA-TRUST-NOT-CONFIGURED"
DEFAULT_STORAGE = identity.DEFAULT_STORAGE_API
DEFAULT_KNOWLEDGE = "http://10.11.63.42:8091"
DEFAULT_TRUSTED = (
    ("10.11.63.0/24", "physical-lan"),
    ("10.11.198.0/23", "wlan-vpn"),
    ("10.11.193.0/24", "vpn-pool"),
    ("10.210.8.0/24", "vm-host"),
    ("127.0.0.1/32", "loopback"),
    ("::1/128", "loopback"),
)
SERVICE_DEFAULTS = {
    "storage": {"url": DEFAULT_STORAGE, "health": "/health"},
    "knowledge": {"url": DEFAULT_KNOWLEDGE, "health": "/healthz"},
}


class NetcheckError(RuntimeError):
    def __init__(self, code: str, detail: str, result: Optional[dict[str, Any]] = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.result = result or {}

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "detail": self.detail, "netcheck": self.result}


def _config_candidates(name: str, explicit: Optional[str] = None) -> list[Path]:
    values: list[Path] = []
    if explicit:
        values.append(Path(explicit).expanduser())
    env = os.environ.get("ARK_" + name.upper().replace("-", "_"))
    if env:
        values.append(Path(env).expanduser())
    repo = util.repo_root()
    for base in [Path.cwd(), *Path.cwd().parents, repo, *repo.parents]:
        values.append(base / "config" / name)
    values.append(util.home_dir() / name)
    unique: list[Path] = []
    for value in values:
        if value not in unique:
            unique.append(value)
    return unique


def _read_json_file(name: str, explicit: Optional[str] = None) -> tuple[dict[str, Any], str]:
    for candidate in _config_candidates(name, explicit):
        if candidate.is_file():
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise NetcheckError(ERROR_CONFIG, f"无法读取网络配置 {candidate}: {exc}") from exc
            if not isinstance(payload, dict):
                raise NetcheckError(ERROR_CONFIG, f"网络配置不是 JSON 对象：{candidate}")
            return payload, str(candidate)
    return {}, "NA-CONFIG-NOT-FOUND"


def _load_trust(path: Optional[str]) -> tuple[list[tuple[str, str]], dict[str, Any], str]:
    payload, source = _read_json_file("lan-trust.json", path)
    networks: list[tuple[str, str]] = []
    for item in payload.get("networks") or []:
        if isinstance(item, dict) and item.get("cidr"):
            networks.append((str(item["cidr"]), str(item.get("scope") or "trusted")))
    for item in payload.get("trusted_cidrs") or []:
        if isinstance(item, str):
            networks.append((item, "trusted"))
    if not networks:
        networks = list(DEFAULT_TRUSTED)
        source = "builtin-defaults"
    return networks, payload, source


def _parse_networks(networks: Iterable[tuple[str, str]]) -> list[tuple[Any, str, str]]:
    parsed: list[tuple[Any, str, str]] = []
    for cidr, scope in networks:
        try:
            parsed.append((ipaddress.ip_network(cidr, strict=False), cidr, scope))
        except ValueError:
            continue
    return parsed


def _match_trust(address: str, networks: list[tuple[str, str]]) -> tuple[bool, str, str]:
    try:
        ip = ipaddress.ip_address(str(address or "").strip())
    except ValueError:
        return False, NA_TRUST, ""
    for network, cidr, scope in _parse_networks(networks):
        if ip.version == network.version and ip in network:
            return True, cidr, scope
    return False, NA_TRUST, ""


def _local_addresses(primary_ip: str) -> list[str]:
    values = [primary_ip]
    for address in identity._collect_ipv4(socket.gethostname(), ""):
        values.append(address)
    unique: list[str] = []
    for value in values:
        if value and value != identity.NA_PRIMARY_IP and value not in unique:
            unique.append(value)
    return unique


def _default_gateway() -> str:
    if util.is_windows():
        code, out, _ = util.run_cmd(["route", "print", "-4"], timeout=5)
        if code == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[0] == "0.0.0.0" and parts[1] == "0.0.0.0":
                    return parts[2]
        return "NA-GATEWAY-NOT-FOUND"
    code, out, _ = util.run_cmd(["ip", "route", "show", "default"], timeout=5)
    if code == 0:
        parts = out.split()
        if "via" in parts:
            index = parts.index("via")
            if index + 1 < len(parts):
                return parts[index + 1]
    return "NA-GATEWAY-NOT-FOUND"


def _host_of(url: str) -> str:
    parsed = urllib.parse.urlparse(url if "://" in url else "http://" + url)
    return str(parsed.hostname or "")


def _is_loopback(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"}


def _parse_candidates(value: Optional[str]) -> tuple[dict[str, list[dict[str, Any]]], str]:
    if not value:
        return {}, "NA-CANDIDATES-NOT-PROVIDED"
    text = value.strip()
    path = Path(text).expanduser()
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise NetcheckError(ERROR_CONFIG, f"候选端点文件无法解析：{path}: {exc}") from exc
        result: dict[str, list[dict[str, Any]]] = {}
        if isinstance(payload, dict):
            for service, items in payload.items():
                if isinstance(items, list):
                    result[str(service)] = [
                        item if isinstance(item, dict) else {"url": str(item)} for item in items
                    ]
        elif isinstance(payload, list):
            result["*"] = [item if isinstance(item, dict) else {"url": str(item)} for item in payload]
        return result, str(path)
    result = {}
    for group in text.split(","):
        if "=" in group:
            service, rest = group.split("=", 1)
            urls = [part.strip() for part in rest.split("|") if part.strip()]
            result[service.strip()] = [{"url": url, "scenario": "explicit"} for url in urls]
        elif group.strip():
            result.setdefault("*", []).append({"url": group.strip(), "scenario": "explicit"})
    return result, "cli"


def _candidate_allowed(candidate: dict[str, Any], local_ips: list[str], allow_loopback: bool) -> bool:
    url = str(candidate.get("url") or "")
    host = _host_of(url)
    scenario = str(candidate.get("scenario") or "")
    if _is_loopback(host):
        if allow_loopback:
            return True
        service_hosts = [str(item) for item in candidate.get("service_host_ips") or []]
        return any(item in local_ips for item in service_hosts)
    if scenario in {"vm-host", "same-host-vm"}:
        return any(ipaddress.ip_address(ip) in ipaddress.ip_network("10.210.8.0/24") for ip in local_ips if _is_ip(ip))
    if scenario == "corp-wlan":
        return any(_ip_in_any(ip, ("10.11.192.0/24", "10.11.198.0/23", "10.11.193.0/24")) for ip in local_ips)
    return True


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _ip_in_any(value: str, networks: Iterable[str]) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    for cidr in networks:
        network = ipaddress.ip_network(cidr, strict=False)
        if ip.version == network.version and ip in network:
            return True
    return False


def _expand_service_candidates(
    name: str,
    spec: dict[str, Any],
    explicit: Optional[str],
    explicit_candidates: dict[str, list[dict[str, Any]]],
    local_ips: list[str],
    allow_loopback: bool,
) -> list[dict[str, Any]]:
    if explicit:
        raw = [{"name": "explicit", "url": explicit, "scenario": "explicit"}]
    elif explicit_candidates.get(name):
        raw = list(explicit_candidates[name])
    elif explicit_candidates.get("*"):
        raw = list(explicit_candidates["*"])
    elif isinstance(spec.get("candidates"), list):
        raw = [dict(item) for item in spec["candidates"] if isinstance(item, dict) and item.get("url")]
    else:
        raw = []
        for field, scenario in (("lan", "physical-lan"), ("vm", "vm-host"), ("local", "loopback")):
            if spec.get(field):
                raw.append({"name": field, "url": str(spec[field]), "scenario": scenario})
    result = []
    for item in raw:
        candidate = dict(item)
        candidate.setdefault("name", str(candidate.get("url") or "candidate"))
        if _candidate_allowed(candidate, local_ips, allow_loopback):
            result.append(candidate)
    return result


def _probe_candidate(candidate: dict[str, Any], health_path: str, timeout: float,
                     expected_version: str) -> dict[str, Any]:
    url = str(candidate.get("url") or "").rstrip("/")
    host = _host_of(url)
    parsed = urllib.parse.urlparse(url)
    port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
    attempt: dict[str, Any] = {
        "name": candidate.get("name") or host,
        "url": url,
        "scenario": candidate.get("scenario") or "unspecified",
        "tcp_ok": False,
        "http_status": None,
        "health_ok": False,
        "version": None,
        "version_match": None,
        "source_ip": None,
        "elapsed_ms": None,
        "error": None,
    }
    started = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            attempt["source_ip"] = sock.getsockname()[0]
        attempt["tcp_ok"] = True
    except OSError as exc:
        attempt["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        attempt["error"] = f"{type(exc).__name__}: {exc}"
        return attempt
    health_url = url + health_path
    try:
        request = urllib.request.Request(
            health_url,
            headers={"Accept": "application/json", "X-Ark-Client-Id": "ark-node-netcheck"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(65536)
            attempt["http_status"] = response.status
            attempt["health_ok"] = 200 <= response.status < 300
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = {}
    except urllib.error.HTTPError as exc:
        attempt["http_status"] = exc.code
        attempt["error"] = f"HTTP {exc.code}"
        payload = {}
    except Exception as exc:  # noqa: BLE001
        attempt["error"] = f"{type(exc).__name__}: {exc}"
        payload = {}
    if isinstance(payload, dict):
        attempt["version"] = payload.get("version") or payload.get("service_version") or payload.get("build")
        if expected_version and attempt["version"]:
            attempt["version_match"] = str(attempt["version"]) == str(expected_version)
    attempt["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return attempt


def _suggested_action(code: str) -> str:
    if code == ERROR_NOT_TRUSTED:
        return "当前源地址不在 NoahsArk 信任网段；请连接实验室 LAN 或 VPN，必要时由网络负责人开通路由。"
    if code == ERROR_UNHEALTHY:
        return "端口可达但健康检查失败；请检查 8090/8091 服务状态、健康路径和版本。"
    if code == ERROR_NO_ENDPOINT:
        return "没有可尝试的端点候选；请检查 config/endpoints.json 的 candidates 和节点场景。"
    if code == ERROR_UNREACHABLE:
        return "无法连接 8090/8091；请确认已连接实验室 LAN/VPN、服务已启动，再重试。"
    return "网络检查失败；请运行 ark-node netcheck 查看端点尝试记录。"


def _service_status(
    name: str,
    candidates: list[dict[str, Any]],
    health_path: str,
    timeout: float,
    expected_version: str,
    networks: list[tuple[str, str]],
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    selected: Optional[dict[str, Any]] = None
    for candidate in candidates:
        attempt = _probe_candidate(candidate, health_path, timeout, expected_version)
        trusted, cidr, scope = _match_trust(str(attempt.get("source_ip") or ""), networks)
        attempt["trusted"] = trusted
        attempt["trusted_cidr"] = cidr
        attempt["trust_scope"] = scope
        attempt["ok"] = bool(attempt["tcp_ok"] and attempt["health_ok"] and trusted)
        attempts.append(attempt)
        if attempt["ok"]:
            selected = attempt
            break
    if not attempts:
        code = ERROR_NO_ENDPOINT
    elif selected is None:
        if any(a["tcp_ok"] and a["health_ok"] and not a["trusted"] for a in attempts):
            code = ERROR_NOT_TRUSTED
        elif any(a["tcp_ok"] for a in attempts):
            code = ERROR_UNHEALTHY
        else:
            code = ERROR_UNREACHABLE
    else:
        code = "OK"
    return {
        "ok": code == "OK",
        "code": code,
        "selected_endpoint": (selected or {}).get("url") or "NA-ENDPOINT-NOT-SELECTED",
        "selected_source_ip": (selected or {}).get("source_ip") or "NA-SOURCE-IP-NOT-OBSERVED",
        "health_path": health_path,
        "attempts": attempts,
        "detail": _suggested_action(code) if code != "OK" else "",
    }


def check(
    storage_api: Optional[str] = None,
    knowledge_api: Optional[str] = None,
    endpoints_path: Optional[str] = None,
    lan_trust_path: Optional[str] = None,
    candidates: Optional[str] = None,
    timeout: float = 3.0,
    services: Iterable[str] = ("storage", "knowledge"),
    allow_loopback: bool = False,
) -> dict[str, Any]:
    endpoints, endpoint_source = _read_json_file("endpoints.json", endpoints_path)
    networks, trust_payload, trust_source = _load_trust(lan_trust_path)
    identity_result = identity.resolve(storage_api=storage_api or DEFAULT_STORAGE)
    primary_ip = str(identity_result.get("primary_ip") or identity.NA_PRIMARY_IP)
    local_ips = _local_addresses(primary_ip)
    explicit_map, candidate_source = _parse_candidates(candidates)
    service_specs = (endpoints.get("services") or {}) if isinstance(endpoints, dict) else {}
    wanted = [str(item) for item in services]
    result_services: dict[str, Any] = {}
    for name in wanted:
        if name not in SERVICE_DEFAULTS:
            continue
        spec = dict(SERVICE_DEFAULTS[name])
        if isinstance(service_specs.get(name), dict):
            spec.update(service_specs[name])
        explicit = storage_api if name == "storage" else knowledge_api
        expanded = _expand_service_candidates(
            name, spec, explicit, explicit_map, local_ips, allow_loopback
        )
        result_services[name] = _service_status(
            name,
            expanded,
            str(spec.get("health") or SERVICE_DEFAULTS[name]["health"]),
            max(0.2, float(timeout)),
            str(spec.get("expected_version") or ""),
            networks,
        )
    codes = [item["code"] for item in result_services.values() if item["code"] != "OK"]
    priority = [ERROR_NOT_TRUSTED, ERROR_UNHEALTHY, ERROR_UNREACHABLE, ERROR_NO_ENDPOINT]
    blocked_reason = next((code for code in priority if code in codes), "OK")
    ok = not codes
    primary_route_ok = any(
        attempt.get("tcp_ok") and attempt.get("source_ip") == primary_ip
        for service in result_services.values()
        for attempt in service["attempts"]
    )
    details = [item["detail"] for item in result_services.values() if item["detail"]]
    return {
        "schema": SCHEMA,
        "ok": ok,
        "checked_at": util.now_display(),
        "node_id": identity_result.get("node_id"),
        "hostname": identity_result.get("hostname"),
        "primary_ip": primary_ip,
        "primary_ip_source": identity_result.get("ip_source"),
        "primary_ip_is_reachable": bool(primary_route_ok),
        "local_ip_addresses": local_ips,
        "gateway": _default_gateway(),
        "trusted_cidrs": [cidr for cidr, _scope in networks],
        "trust_source": trust_source,
        "observed_unreachable": trust_payload.get("observed_unreachable") or [],
        "endpoint_source": endpoint_source,
        "candidate_source": candidate_source,
        "services": result_services,
        "blocked_reason": blocked_reason,
        "detail": " ".join(dict.fromkeys(details)),
        "suggested_action_zh": _suggested_action(blocked_reason) if not ok else "",
    }


def assert_ready(result: dict[str, Any], services: Optional[Iterable[str]] = None) -> dict[str, Any]:
    wanted = list(services or result.get("services", {}).keys())
    failures = [
        name for name in wanted
        if (result.get("services", {}).get(name) or {}).get("code") not in {None, "OK"}
    ]
    if result.get("ok") and not failures:
        return result
    code = str(result.get("blocked_reason") or ERROR_UNREACHABLE)
    for name in failures:
        service_code = str((result.get("services", {}).get(name) or {}).get("code") or "")
        if service_code and service_code != "OK":
            code = service_code
            break
    raise NetcheckError(code, str(result.get("detail") or _suggested_action(code)), result)


def check_or_raise(**kwargs: Any) -> dict[str, Any]:
    result = check(**kwargs)
    return assert_ready(result)


def run(args: argparse.Namespace) -> int:
    try:
        result = check(
            storage_api=getattr(args, "storage_api", None),
            knowledge_api=getattr(args, "knowledge_api", None),
            endpoints_path=getattr(args, "endpoints", None),
            lan_trust_path=getattr(args, "lan_trust", None),
            candidates=getattr(args, "candidates", None),
            timeout=float(getattr(args, "timeout", 3.0) or 3.0),
            services=getattr(args, "service", None) or ("storage", "knowledge"),
            allow_loopback=bool(getattr(args, "allow_loopback", False)),
        )
    except NetcheckError as exc:
        util.emit(exc.as_dict())
        return util.EXIT_FAIL
    util.emit(result)
    return util.EXIT_OK if result.get("ok") else util.EXIT_NETWORK
