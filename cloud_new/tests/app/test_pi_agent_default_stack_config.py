from __future__ import annotations

import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]


class PiAgentDefaultStackConfigTests(unittest.TestCase):
    def test_default_agent_config_points_to_pi_agent_gateway(self) -> None:
        config_path = ROOT / "deploy" / "local" / "config" / "agent_client.config.json"
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        provider = payload["providers"][payload["default_provider"]]

        self.assertEqual(provider["url"], "http://127.0.0.1:8787/v1/chat/completions")
        self.assertEqual(provider["model"], "pi-agent")
        self.assertEqual(provider.get("api_key_env", ""), "")
        self.assertEqual(provider["session_header"], "X-Pi-Agent-Session-Id")
        self.assertNotIn("hermes", provider)

    def test_windows_stack_starts_pi_agent_by_default_and_hermes_only_when_requested(self) -> None:
        script = (ROOT / "cloud_new" / "scripts" / "manage_cloud_stack_windows.ps1").read_text(encoding="utf-8")

        self.assertIn("[switch]$StartHermes", script)
        self.assertNotIn("[switch]$StartPiAgent", script)
        self.assertIn("if ($StartHermes -and -not $SkipHermes)", script)
        self.assertIn("if (-not $SkipPiAgent)", script)
        self.assertNotIn("$StartPiAgent -and -not $SkipPiAgent", script)
        self.assertIn('Invoke-WslServiceScript "start_qwen3_asr_api.sh"', script)
        self.assertIn('Invoke-WslServiceScript "stop_funasr_api.sh"', script)
        self.assertIn('Invoke-WslServiceScript "stop_qwen3_asr_api.sh"', script)

if __name__ == "__main__":
    unittest.main()
