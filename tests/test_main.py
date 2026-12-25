from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class FakeDecky(types.ModuleType):
    def __init__(self) -> None:
        super().__init__("decky")
        self.logger = logging.getLogger("decky-vibe-tests")
        self.events: list[tuple[str, tuple[object, ...]]] = []

    async def emit(self, event: str, *args: object) -> None:
        self.events.append((event, args))


fake_decky = FakeDecky()
sys.modules["decky"] = fake_decky
spec = importlib.util.spec_from_file_location("decky_vibe_main_under_test", ROOT / "main.py")
assert spec and spec.loader
vibe_plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = vibe_plugin
spec.loader.exec_module(vibe_plugin)


class HelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = {
            "vibePath": "vibe",
            "workdir": "/tmp",
            "maxTurns": 6,
            "maxPrice": 0.5,
            "timeoutSeconds": 300,
            "enabledTools": "",
            "trustWorkdir": False,
        }

    def test_command_disables_tools_and_preserves_prompt_argument(self) -> None:
        prompt = "--Bonjour; $(touch /tmp/not-executed)"
        command = vibe_plugin._build_command(
            "/usr/bin/vibe",
            self.settings,
            prompt,
            Path("/tmp"),
            False,
            None,
        )
        self.assertIn(f"--prompt={prompt}", command)
        self.assertIn(f"--enabled-tools={vibe_plugin.NO_TOOLS_PATTERN}", command)
        self.assertNotIn("--continue", command)
        self.assertFalse(any(value.startswith("--resume") for value in command))
        self.assertNotIn("--trust", command)

    def test_command_supports_resume_trust_and_custom_tools(self) -> None:
        settings = {
            **self.settings,
            "enabledTools": "read_file, grep\nbash*",
            "trustWorkdir": True,
        }
        command = vibe_plugin._build_command(
            "/usr/bin/vibe",
            settings,
            "Bonjour",
            Path("/tmp"),
            True,
            "session-123",
        )
        self.assertIn("--resume=session-123", command)
        self.assertIn("--trust", command)
        self.assertEqual(
            [value for value in command if value.startswith("--enabled-tools=")],
            ["--enabled-tools=read_file", "--enabled-tools=grep", "--enabled-tools=bash*"],
        )

    def test_extracts_final_assistant_message_after_warning(self) -> None:
        payload = [
            {"role": "user", "content": "Bonjour"},
            {"role": "assistant", "content": "Première réponse"},
            {"role": "assistant", "content": [{"text": "Réponse finale"}]},
        ]
        stdout = "Avertissement\n" + json.dumps(payload)
        self.assertEqual(vibe_plugin._extract_assistant_response(stdout), "Réponse finale")

    def test_sanitizes_ansi_and_secrets(self) -> None:
        value = "\x1b[31mapi_key=supersecret Authorization: Bearer tokensecret sk-abcdefghijk\x1b[0m"
        sanitized = vibe_plugin._sanitize_text(value)
        self.assertNotIn("supersecret", sanitized)
        self.assertNotIn("tokensecret", sanitized)
        self.assertNotIn("sk-abcdefghijk", sanitized)
        self.assertNotIn("\x1b", sanitized)
        self.assertIn("[redacted]", sanitized)

    def test_settings_validation_rejects_invalid_values(self) -> None:
        with self.assertRaises(ValueError):
            vibe_plugin._validate_settings({**self.settings, "maxPrice": 0}, self.settings)
        with self.assertRaises(ValueError):
            vibe_plugin._validate_settings({**self.settings, "maxTurns": True}, self.settings)
        with self.assertRaises(ValueError):
            vibe_plugin._validate_settings({**self.settings, "workdir": ""}, self.settings)

    def test_auth_urls_and_session_ids_are_validated(self) -> None:
        valid_url = "https://console.mistral.ai/api/vibe/sign-in/process/poll"
        self.assertEqual(vibe_plugin._validate_auth_url(valid_url, vibe_plugin.AUTH_API_BASE), valid_url)
        invalid_urls = [
            "http://console.mistral.ai/api/vibe/sign-in",
            "https://evil.example/api/vibe/sign-in",
            "https://console.mistral.ai.evil.example/api/vibe/sign-in",
            "https://console.mistral.ai/vibe/sign-in",
        ]
        for url in invalid_urls:
            with self.subTest(url=url), self.assertRaises(vibe_plugin.AuthError):
                vibe_plugin._validate_auth_url(url, vibe_plugin.AUTH_API_BASE)
        self.assertTrue(vibe_plugin._valid_session_id("123e4567-e89b-42d3-a456-426614174000"))
        self.assertFalse(vibe_plugin._valid_session_id("--trust"))
        self.assertFalse(vibe_plugin._valid_session_id(""))


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.workdir = self.root / "project"
        self.settings_dir = self.root / "settings"
        self.vibe_home = self.root / "vibe-home"
        self.args_path = self.root / "args.json"
        self.home.mkdir()
        self.workdir.mkdir()
        self.settings_dir.mkdir()
        self.fake_vibe = self.root / "fake-vibe"
        self.fake_vibe.write_text(textwrap.dedent("""\
            #!/usr/bin/env python3
            import json
            import os
            from pathlib import Path
            import sys
            import time
            import uuid

            args = sys.argv[1:]
            record = os.environ.get("FAKE_VIBE_ARGS")
            if record:
                Path(record).write_text(json.dumps(args), encoding="utf-8")
            if "--version" in args:
                print("vibe 2.9.4-fake")
                raise SystemExit(0)
            prompt = next(value.split("=", 1)[1] for value in args if value.startswith("--prompt="))
            workdir = args[args.index("--workdir") + 1]
            session_id = str(uuid.uuid4())
            session_dir = Path(os.environ["VIBE_HOME"]) / "logs" / "session" / f"session_20261225_000000_{session_id[:8]}"
            session_dir.mkdir(parents=True, exist_ok=True)
            metadata = {"session_id": session_id, "environment": {"working_directory": workdir}}
            (session_dir / "meta.json").write_text(json.dumps(metadata), encoding="utf-8")
            (session_dir / "messages.jsonl").write_text(json.dumps({"role": "user", "content": prompt}) + "\\n", encoding="utf-8")
            if prompt == "Attendre":
                time.sleep(30)
            if prompt == "Echo erreur":
                print("Erreur factice", file=sys.stderr)
                raise SystemExit(3)
            if prompt == "Echo JSON":
                print("Avertissement factice")
            print(json.dumps([{"role": "user", "content": prompt}, {"role": "assistant", "content": f"Réponse factice: {prompt}"}]))
        """), encoding="utf-8")
        self.fake_vibe.chmod(0o755)
        self.mistral_key_was_present = "MISTRAL_API_KEY" in os.environ
        self.previous_mistral_key = os.environ.pop("MISTRAL_API_KEY", None)
        os.environ["VIBE_HOME"] = str(self.vibe_home)
        os.environ["FAKE_VIBE_ARGS"] = str(self.args_path)
        fake_decky.DECKY_USER_HOME = str(self.home)
        fake_decky.DECKY_PLUGIN_SETTINGS_DIR = str(self.settings_dir)
        fake_decky.events = []
        self.plugin = vibe_plugin.Plugin()
        self.plugin.settings = {
            **self.plugin._default_settings(),
            "vibePath": str(self.fake_vibe),
            "workdir": str(self.workdir),
            "timeoutSeconds": 30,
        }
        self.plugin._write_json(self.plugin.settings_path, self.plugin.settings)
        await self.plugin._main()

    async def asyncTearDown(self) -> None:
        if self.plugin.running:
            await self.plugin.stop_prompt()
        task = self.plugin.current_task
        if task and not task.done():
            await asyncio.wait_for(task, timeout=5)
        if self.plugin.login_task and not self.plugin.login_task.done():
            self.plugin.login_cancelled = True
            self.plugin.login_task.cancel()
            await asyncio.gather(self.plugin.login_task, return_exceptions=True)
        os.environ.pop("VIBE_HOME", None)
        os.environ.pop("FAKE_VIBE_ARGS", None)
        os.environ.pop("MISTRAL_API_KEY", None)
        if self.mistral_key_was_present and self.previous_mistral_key is not None:
            os.environ["MISTRAL_API_KEY"] = self.previous_mistral_key
        self.temporary.cleanup()

    async def wait_for_request(self) -> None:
        task = self.plugin.current_task
        self.assertIsNotNone(task)
        await asyncio.wait_for(task, timeout=5)

    async def wait_for_login(self) -> None:
        for _ in range(100):
            task = self.plugin.login_task
            if task:
                await asyncio.wait_for(task, timeout=5)
                return
            if self.plugin.auth_status in ("configured", "error", "missing"):
                return
            await asyncio.sleep(0)
        self.fail("La connexion factice ne s’est pas terminée")

    def auth_start_payload(self) -> dict[str, str]:
        return {
            "process_id": "process-test",
            "sign_in_url": "https://console.mistral.ai/vibe/sign-in?process=test",
            "poll_url": "https://console.mistral.ai/api/vibe/sign-in/process-test/poll",
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        }

    def recorded_args(self) -> list[str]:
        return json.loads(self.args_path.read_text(encoding="utf-8"))

    async def test_prompt_tracks_session_and_resumes_exact_id(self) -> None:
        result = await self.plugin.start_prompt("Bonjour", True)
        self.assertTrue(result["ok"])
        await self.wait_for_request()
        state = await self.plugin.get_state()
        self.assertFalse(state["running"])
        self.assertEqual(state["messages"][-1]["content"], "Réponse factice: Bonjour")
        first_session = state["sessionId"]
        self.assertIsNotNone(first_session)
        args = self.recorded_args()
        self.assertIn(f"--enabled-tools={vibe_plugin.NO_TOOLS_PATTERN}", args)
        self.assertFalse(any(value.startswith("--resume") for value in args))
        self.assertNotIn("--continue", args)

        result = await self.plugin.start_prompt("Deuxième", True)
        self.assertTrue(result["ok"])
        await self.wait_for_request()
        args = self.recorded_args()
        self.assertIn(f"--resume={first_session}", args)
        state = await self.plugin.get_state()
        self.assertEqual(len(state["messages"]), 4)
        self.assertIsNotNone(state["sessionId"])
        self.assertNotEqual(state["sessionId"], first_session)

    async def test_new_session_clears_local_history(self) -> None:
        await self.plugin.start_prompt("Premier", True)
        await self.wait_for_request()
        await self.plugin.start_prompt("Second", False)
        await self.wait_for_request()
        state = await self.plugin.get_state()
        self.assertEqual(len(state["messages"]), 2)
        self.assertEqual(state["messages"][0]["content"], "Second")
        args = self.recorded_args()
        self.assertFalse(any(value.startswith("--resume") for value in args))
        self.assertNotIn("--continue", args)

    async def test_stop_terminates_request(self) -> None:
        await self.plugin.start_prompt("Attendre", True)
        task = self.plugin.current_task
        for _ in range(100):
            if self.plugin.current_process:
                break
            await asyncio.sleep(0.02)
        self.assertIsNotNone(self.plugin.current_process)
        result = await self.plugin.stop_prompt()
        self.assertTrue(result["ok"])
        await asyncio.wait_for(task, timeout=5)
        state = await self.plugin.get_state()
        self.assertFalse(state["running"])
        self.assertEqual(state["messages"][-1]["content"], "Requête arrêtée.")

    async def test_cli_error_is_displayed_and_files_are_private(self) -> None:
        await self.plugin.start_prompt("Echo erreur", True)
        await self.wait_for_request()
        state = await self.plugin.get_state()
        self.assertTrue(state["messages"][-1]["error"])
        self.assertIn("Erreur factice", state["messages"][-1]["content"])
        self.assertEqual(stat.S_IMODE(self.plugin.history_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.plugin.settings_path.stat().st_mode), 0o600)

    async def test_json_warning_does_not_break_response_parsing(self) -> None:
        await self.plugin.start_prompt("Echo JSON", True)
        await self.wait_for_request()
        state = await self.plugin.get_state()
        self.assertEqual(state["messages"][-1]["content"], "Réponse factice: Echo JSON")
        self.assertFalse(state["messages"][-1]["error"])

    async def test_clear_history_detaches_session(self) -> None:
        await self.plugin.start_prompt("Bonjour", True)
        await self.wait_for_request()
        result = await self.plugin.clear_history()
        self.assertTrue(result["ok"])
        state = await self.plugin.get_state()
        self.assertEqual(state["messages"], [])
        self.assertIsNone(state["sessionId"])

    async def test_concurrent_and_blank_prompts_are_rejected(self) -> None:
        await self.plugin.start_prompt("Attendre", True)
        task = self.plugin.current_task
        concurrent = await self.plugin.start_prompt("Autre", True)
        blank = await self.plugin.start_prompt("   ", True)
        self.assertFalse(concurrent["ok"])
        self.assertFalse(blank["ok"])
        await self.plugin.stop_prompt()
        await asyncio.wait_for(task, timeout=5)

    async def test_browser_login_persists_key_without_exposing_secrets(self) -> None:
        calls = []

        def fake_https(method, url, payload=None):
            calls.append((method, url, payload))
            if url == vibe_plugin.AUTH_START_URL:
                return self.auth_start_payload()
            if method == "GET":
                return {"status": "completed", "exchange_token": "exchange-test-secret"}
            if method == "POST" and url.endswith("/exchange"):
                return {"api_key": "test-api-key-secret"}
            raise AssertionError("Appel HTTP inattendu")

        with patch.object(vibe_plugin, "_https_json", fake_https):
            result = await self.plugin.start_login()
            self.assertTrue(result["ok"])
            self.assertEqual(result["signInUrl"], self.auth_start_payload()["sign_in_url"])
            await self.wait_for_login()

        state = await self.plugin.get_state()
        self.assertEqual(state["authStatus"], "configured")
        env_path = self.vibe_home / ".env"
        self.assertIn("test-api-key-secret", env_path.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
        exchange_payload = calls[-1][2]
        serialized_state = json.dumps(state) + json.dumps(fake_decky.events, default=str)
        self.assertNotIn("test-api-key-secret", serialized_state)
        self.assertNotIn("exchange-test-secret", serialized_state)
        self.assertNotIn(exchange_payload["code_verifier"], serialized_state)

    async def test_login_rejects_untrusted_sign_in_url(self) -> None:
        payload = self.auth_start_payload()
        payload["sign_in_url"] = "https://evil.example/phishing"

        with patch.object(vibe_plugin, "_https_json", lambda *args: payload):
            result = await self.plugin.start_login()

        self.assertFalse(result["ok"])
        state = await self.plugin.get_state()
        self.assertEqual(state["authStatus"], "error")
        self.assertIsNone(self.plugin.login_task)
        self.assertFalse((self.vibe_home / ".env").exists())

    async def test_login_can_be_cancelled(self) -> None:
        def fake_https(method, url, payload=None):
            if url == vibe_plugin.AUTH_START_URL:
                return self.auth_start_payload()
            if method == "GET":
                return {"status": "pending"}
            raise AssertionError("Appel HTTP inattendu")

        with (
            patch.object(vibe_plugin, "_https_json", fake_https),
            patch.object(vibe_plugin, "AUTH_POLL_INTERVAL", 0.01),
        ):
            result = await self.plugin.start_login()
            self.assertTrue(result["ok"])
            task = self.plugin.login_task
            self.assertIsNotNone(task)
            await asyncio.sleep(0.05)
            cancelled = await self.plugin.cancel_login()
            self.assertTrue(cancelled["ok"])
            await asyncio.wait_for(task, timeout=5)

        state = await self.plugin.get_state()
        self.assertEqual(state["authStatus"], "missing")
        self.assertFalse((self.vibe_home / ".env").exists())

    async def test_routine_runs_with_separate_session_and_preserves_chat(self) -> None:
        await self.plugin.start_prompt("Bonjour", True)
        await self.wait_for_request()
        initial_state = await self.plugin.get_state()
        main_session = initial_state["sessionId"]
        routine_data = {
            "id": "",
            "name": "Maintenance factice",
            "prompt": "Echo JSON",
            "continueSession": False,
            "sessionId": None,
            "settings": {
                "workdir": str(self.workdir),
                "maxTurns": 4,
                "maxPrice": 0.2,
                "timeoutSeconds": 30,
                "enabledTools": "read_file",
                "trustWorkdir": False,
            },
            "createdAt": "",
            "updatedAt": "",
        }
        invalid = await self.plugin.save_routine({**routine_data, "name": " "})
        self.assertFalse(invalid["ok"])
        saved = await self.plugin.save_routine(routine_data)
        self.assertTrue(saved["ok"])
        routine = saved["state"]["routines"][0]
        self.assertEqual(stat.S_IMODE(self.plugin.routines_path.stat().st_mode), 0o600)

        started = await self.plugin.start_routine(routine["id"])
        self.assertTrue(started["ok"])
        await self.wait_for_request()
        state = await self.plugin.get_state()
        self.assertEqual(len(state["messages"]), 4)
        self.assertEqual(state["sessionId"], main_session)
        self.assertEqual(state["messages"][-1]["routineName"], "Maintenance factice")
        routine_session = state["routines"][0]["sessionId"]
        self.assertIsNotNone(routine_session)
        self.assertNotEqual(routine_session, main_session)
        args = self.recorded_args()
        self.assertIn("--enabled-tools=read_file", args)
        self.assertFalse(any(value.startswith("--resume") for value in args))

        routine["continueSession"] = True
        updated = await self.plugin.save_routine(routine)
        self.assertTrue(updated["ok"])
        await self.plugin.start_routine(routine["id"])
        await self.wait_for_request()
        args = self.recorded_args()
        self.assertIn(f"--resume={routine_session}", args)
        state = await self.plugin.get_state()
        self.assertEqual(state["sessionId"], main_session)

        deleted = await self.plugin.delete_routine(routine["id"])
        self.assertTrue(deleted["ok"])
        self.assertEqual(deleted["state"]["routines"], [])


if __name__ == "__main__":
    unittest.main()
