from __future__ import annotations

import asyncio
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
        self.assertNotIn("--resume", command)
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
        self.assertEqual(command[command.index("--resume") + 1], "session-123")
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
        os.environ.pop("VIBE_HOME", None)
        os.environ.pop("FAKE_VIBE_ARGS", None)
        self.temporary.cleanup()

    async def wait_for_request(self) -> None:
        task = self.plugin.current_task
        self.assertIsNotNone(task)
        await asyncio.wait_for(task, timeout=5)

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
        self.assertNotIn("--resume", args)
        self.assertNotIn("--continue", args)

        result = await self.plugin.start_prompt("Deuxième", True)
        self.assertTrue(result["ok"])
        await self.wait_for_request()
        args = self.recorded_args()
        self.assertEqual(args[args.index("--resume") + 1], first_session)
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
        self.assertNotIn("--resume", args)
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


if __name__ == "__main__":
    unittest.main()
