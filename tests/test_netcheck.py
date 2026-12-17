from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_node import netcheck


class NetcheckUnitTests(unittest.TestCase):
    def test_match_trust_reports_cidr_and_scope(self) -> None:
        networks = [("10.11.63.0/24", "physical-lan")]
        self.assertEqual(
            netcheck._match_trust("10.11.63.4", networks),
            (True, "10.11.63.0/24", "physical-lan"),
        )
        trusted, cidr, scope = netcheck._match_trust("10.11.192.31", networks)
        self.assertFalse(trusted)
        self.assertEqual(cidr, netcheck.NA_TRUST)
        self.assertEqual(scope, "")

    def test_parse_candidates_supports_per_service_and_common(self) -> None:
        parsed, source = netcheck._parse_candidates(
            "storage=http://a:8090|http://b:8090,knowledge=http://k:8091"
        )
        self.assertEqual(source, "cli")
        self.assertEqual([item["url"] for item in parsed["storage"]], ["http://a:8090", "http://b:8090"])
        self.assertEqual(parsed["knowledge"][0]["url"], "http://k:8091")
        common, _ = netcheck._parse_candidates("http://only:8090")
        self.assertEqual(common["*"][0]["url"], "http://only:8090")

    def test_loopback_candidate_requires_service_host_match(self) -> None:
        candidate = {
            "url": "http://127.0.0.1:8090",
            "scenario": "loopback",
            "service_host_ips": ["10.11.63.24"],
        }
        self.assertFalse(netcheck._candidate_allowed(candidate, ["10.11.63.4"], False))
        self.assertTrue(netcheck._candidate_allowed(candidate, ["10.11.63.24"], False))
        self.assertTrue(netcheck._candidate_allowed(candidate, ["10.11.63.4"], True))

    def test_vm_candidate_only_allowed_on_vm_network(self) -> None:
        candidate = {"url": "http://10.210.8.205:8090", "scenario": "vm-host"}
        self.assertTrue(netcheck._candidate_allowed(candidate, ["10.210.8.20"], False))
        self.assertFalse(netcheck._candidate_allowed(candidate, ["10.11.63.4"], False))

    def _service(self, attempts, networks=None):
        return netcheck._service_status(
            "storage",
            [{"name": "c1", "url": "http://10.11.63.24:8090", "scenario": "physical-lan"}],
            "/health",
            1.0,
            "1.7.4",
            networks or [("10.11.63.0/24", "physical-lan")],
        )

    def test_service_status_ok(self) -> None:
        attempt = {
            "name": "c1", "url": "http://10.11.63.24:8090", "scenario": "physical-lan",
            "tcp_ok": True, "http_status": 200, "health_ok": True,
            "source_ip": "10.11.63.4", "elapsed_ms": 1, "error": None,
            "version": "1.7.4", "version_match": True,
        }
        with mock.patch.object(netcheck, "_probe_candidate", return_value=attempt):
            result = self._service([{"url": "http://10.11.63.24:8090"}])
        self.assertEqual(result["code"], "OK")
        self.assertTrue(result["ok"])
        self.assertEqual(result["selected_endpoint"], "http://10.11.63.24:8090")

    def test_service_status_distinguishes_untrusted_health_and_unreachable(self) -> None:
        base = {
            "name": "c1", "url": "http://10.11.63.24:8090", "scenario": "physical-lan",
            "tcp_ok": True, "http_status": 200, "health_ok": True,
            "source_ip": "10.11.192.31", "elapsed_ms": 1, "error": None,
        }
        with mock.patch.object(netcheck, "_probe_candidate", return_value=dict(base)):
            self.assertEqual(self._service([])["code"], netcheck.ERROR_NOT_TRUSTED)
        unhealthy = dict(base, source_ip="10.11.63.4", health_ok=False, http_status=503)
        with mock.patch.object(netcheck, "_probe_candidate", return_value=unhealthy):
            self.assertEqual(self._service([])["code"], netcheck.ERROR_UNHEALTHY)
        unreachable = dict(base, tcp_ok=False, health_ok=False, source_ip=None)
        with mock.patch.object(netcheck, "_probe_candidate", return_value=unreachable):
            self.assertEqual(self._service([])["code"], netcheck.ERROR_UNREACHABLE)

    def test_service_status_no_candidates(self) -> None:
        result = netcheck._service_status("storage", [], "/health", 1.0, "", [])
        self.assertEqual(result["code"], netcheck.ERROR_NO_ENDPOINT)

    def test_check_aggregates_services_and_primary_ip_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            endpoints = {
                "services": {
                    "storage": {"candidates": [{"name": "s", "url": "http://s:8090", "scenario": "physical-lan"}], "health": "/health"},
                    "knowledge": {"candidates": [{"name": "k", "url": "http://k:8091", "scenario": "physical-lan"}], "health": "/healthz"},
                }
            }
            trust = {"networks": [{"cidr": "10.11.63.0/24", "scope": "physical-lan"}]}
            (root / "endpoints.json").write_text(json.dumps(endpoints), encoding="utf-8")
            (root / "lan-trust.json").write_text(json.dumps(trust), encoding="utf-8")

            def fake_probe(candidate, health_path, timeout, expected_version):
                return {
                    "name": candidate["name"], "url": candidate["url"], "scenario": "physical-lan",
                    "tcp_ok": True, "http_status": 200, "health_ok": True,
                    "source_ip": "10.11.63.4", "elapsed_ms": 1, "error": None,
                }

            identity_result = {
                "node_id": "n1", "hostname": "h1", "primary_ip": "10.11.63.4",
                "ip_source": "udp-route", "ip_addresses": ["10.11.63.4"],
            }
            with mock.patch.object(netcheck.identity, "resolve", return_value=identity_result), \
                    mock.patch.object(netcheck, "_local_addresses", return_value=["10.11.63.4"]), \
                    mock.patch.object(netcheck, "_default_gateway", return_value="10.11.63.254"), \
                    mock.patch.object(netcheck, "_probe_candidate", side_effect=fake_probe):
                result = netcheck.check(
                    endpoints_path=str(root / "endpoints.json"),
                    lan_trust_path=str(root / "lan-trust.json"),
                    timeout=0.1,
                )
        self.assertTrue(result["ok"])
        self.assertEqual(result["blocked_reason"], "OK")
        self.assertTrue(result["primary_ip_is_reachable"])
        self.assertEqual(set(result["services"]), {"storage", "knowledge"})


if __name__ == "__main__":
    unittest.main()
