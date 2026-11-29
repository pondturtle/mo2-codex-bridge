"""Installer control discovery through the read-only MCP action."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import mcp_server
from mo2_codex_bridge.operations import Operations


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
            message = {"method": "tools/call", "params": {"name": "mo2_inspect", "arguments": {
                "action": "api_capabilities",
            }}}
            response = mcp_server.dispatch(message, client)
            self.assertFalse(response["isError"])
            capabilities = json.loads(response["content"][0]["text"])
            self.assertEqual(capabilities["read_actions"], schema_actions["mo2_inspect"])
            self.assertEqual(capabilities["write_actions"], schema_actions["mo2_change"])
            for action in ("installer_state", "installer_choose"):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "Unknown action"):
                    operations.dispatch(action, {})
            self.assertEqual(list(data.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
