"""Installer control discovery through the read-only MCP action."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import mcp_server
from mo2_codex_bridge.operations import Operations


def call_tool(client, name, arguments):
    response = mcp_server.dispatch({"method": "tools/call", "params": {
        "name": name, "arguments": arguments,
    }}, client)
    if response["isError"]:
        raise AssertionError(response["content"])
    return json.loads(response["content"][0]["text"])


class APICapabilitiesTests(unittest.TestCase):
    def test_advertised_installer_controls_match_mcp_and_keep_separate_dispatch(self):
        tools = mcp_server.dispatch({"method": "tools/list"}, None)["tools"]
        schema_actions = {
            tool["name"]: sorted(tool["inputSchema"]["properties"]["action"]["enum"])
            for tool in tools
            if tool["name"] in {"mo2_inspect", "mo2_change"}
        }
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            operations = Operations(None, None, data, None)
            client = Mock()
            client.call.side_effect = lambda action, params, timeout: operations.dispatch(action, params)
            capabilities = call_tool(client, "mo2_inspect", {"action": "api_capabilities"})
            client.call.assert_called_once_with("api_capabilities", {}, timeout=10)
            self.assertEqual(capabilities["read_actions"], schema_actions["mo2_inspect"])
            self.assertEqual(capabilities["write_actions"], schema_actions["mo2_change"])
            version = mcp_server.dispatch({"method": "initialize"}, None)["serverInfo"]["version"]
            health = capabilities["connector_health"]
            self.assertEqual(capabilities["bridge_version"], version)
            self.assertEqual(health["status"], "match")
            self.assertEqual((health["connector_version"], health["bridge_version"]), (version, version))
            self.assertEqual(health["connector_actions"], {"read": schema_actions["mo2_inspect"],
                                                           "write": schema_actions["mo2_change"]})
            self.assertEqual(health["action_differences"], {
                "bridge_only": {"read": [], "write": []}, "connector_only": {"read": [], "write": []},
            })
            for action in ("installer_state", "installer_choose"):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "Unknown action"):
                    operations.dispatch(action, {})
            self.assertEqual(list(data.iterdir()), [])

    def test_exact_actions_and_release_mismatch_preserve_bridge_payload(self):
        bridge = {"bridge_version": "0.2.4", "read_actions": [*mcp_server.READ[1:], "bridge_read_fixture"],
                  "write_actions": [*mcp_server.WRITE[1:], "bridge_write_fixture"],
                  "organizer_methods": ["fixtureMethod"]}
        client = Mock()
        client.call.return_value = bridge
        result = call_tool(client, "mo2_inspect", {"action": "api_capabilities"})
        client.call.assert_called_once_with("api_capabilities", {}, timeout=10)
        health = result.pop("connector_health")
        self.assertEqual(result, bridge)
        self.assertEqual(health["status"], "mismatch")
        self.assertEqual(health["bridge_version"], "0.2.4")
        self.assertEqual(health["connector_version"], mcp_server.VERSION)
        self.assertEqual(health["action_differences"], {
            "bridge_only": {"read": ["bridge_read_fixture"], "write": ["bridge_write_fixture"]},
            "connector_only": {"read": [mcp_server.READ[0]], "write": [mcp_server.WRITE[0]]},
        })
        self.assertNotIn("connector_health", bridge)
        self.assertIn("same release", health["message"])
        with self.assertRaisesRegex(mcp_server.RPCError, "Action is not permitted"):
            call_tool(client, "mo2_inspect", {"action": "bridge_read_fixture"})
        with self.assertRaisesRegex(mcp_server.RPCError, "Action is not permitted"):
            call_tool(client, "mo2_change", {"action": "bridge_write_fixture", "params": {}})
        client.call.assert_called_once()

    def test_same_actions_different_version_reports_mismatch(self):
        client = Mock()
        client.call.return_value = {"bridge_version": "0.2.6",
                                    "read_actions": mcp_server.READ[:], "write_actions": mcp_server.WRITE[:]}
        health = call_tool(client, "mo2_inspect", {"action": "api_capabilities"})["connector_health"]
        self.assertEqual(health["status"], "mismatch")
        self.assertEqual(health["action_differences"], {
            "bridge_only": {"read": [], "write": []}, "connector_only": {"read": [], "write": []},
        })

    def test_legacy_bridge_without_version_can_only_confirm_actions(self):
        client = Mock()
        client.call.return_value = {"read_actions": mcp_server.READ[:], "write_actions": mcp_server.WRITE[:]}
        result = call_tool(client, "mo2_inspect", {"action": "api_capabilities"})
        health = result["connector_health"]
        self.assertEqual(health["status"], "unknown")
        self.assertIsNone(health["bridge_version"])
        self.assertEqual(health["next_read_only_check"], {"action": "status", "params": {}})
        self.assertEqual(health["action_differences"]["connector_only"], {"read": [], "write": []})
        client.call.assert_called_once_with("api_capabilities", {}, timeout=10)

    def test_malformed_action_evidence_does_not_report_action_agreement(self):
        client = Mock()
        client.call.return_value = {"bridge_version": mcp_server.VERSION,
                                    "read_actions": [{"bad_action": True}], "write_actions": mcp_server.WRITE[:]}
        health = call_tool(client, "mo2_inspect", {"action": "api_capabilities"})["connector_health"]
        self.assertEqual(health["status"], "unknown")
        self.assertIsNone(health["action_differences"])
        client.call.assert_called_once()

    def test_same_version_different_actions_reports_mismatch(self):
        client = Mock()
        client.call.return_value = {"bridge_version": mcp_server.VERSION,
                                    "read_actions": mcp_server.READ[:-1], "write_actions": mcp_server.WRITE[:]}
        health = call_tool(client, "mo2_inspect", {"action": "api_capabilities"})["connector_health"]
        self.assertEqual(health["status"], "mismatch")
        self.assertEqual(health["action_differences"]["connector_only"]["read"], [mcp_server.READ[-1]])

    def test_pending_capability_read_gets_health_only_when_exact_job_finishes(self):
        client = Mock()
        pending = {"pending": True, "job_id": "capabilities-fixture"}
        client.call.return_value = pending
        self.assertEqual(call_tool(client, "mo2_inspect", {"action": "api_capabilities"}), pending)
        response = {"bridge_version": mcp_server.VERSION, "read_actions": mcp_server.READ[:],
                    "write_actions": mcp_server.WRITE[:]}
        job = {"status": "done", "action": "api_capabilities", "job_id": "capabilities-fixture", "result": response}
        client.job.return_value = job
        actual = call_tool(client, "mo2_job", {"job_id": "capabilities-fixture"})
        self.assertEqual(actual["result"]["connector_health"]["status"], "match")
        self.assertNotIn("connector_health", response)
        client.job.assert_called_once_with("capabilities-fixture")
        client.call.assert_called_once_with("api_capabilities", {}, timeout=10)

    def test_unrelated_unfinished_or_unmatched_job_result_stays_unchanged(self):
        client = Mock()
        for action, status, job_id in (("status", "done", "fixture"), ("api_capabilities", "failed", "fixture"),
                                       ("api_capabilities", "running", "fixture"),
                                       ("api_capabilities", "done", "other-fixture")):
            with self.subTest(action=action, status=status, job_id=job_id):
                receipt = {"job_id": job_id, "action": action, "status": status}
                if status == "failed":
                    receipt["error"] = "denied"
                elif status == "done":
                    receipt["result"] = {}
                client.job.return_value = receipt
                if job_id == "fixture":
                    self.assertEqual(call_tool(client, "mo2_job", {"job_id": "fixture"}), receipt)
                else:
                    reply = mcp_server.dispatch({"method": "tools/call", "params": {
                        "name": "mo2_job", "arguments": {"job_id": "fixture"}}}, client)
                    self.assertTrue(reply["isError"])
                    detail = json.loads(reply["content"][0]["text"])
                    self.assertEqual(detail["job_id"], "fixture")
                    self.assertTrue(detail["pending"])
                    self.assertNotIn("result", detail)
        client.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
