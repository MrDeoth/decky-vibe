from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
import tomllib
from typing import Any
from uuid import uuid4

import decky

NO_TOOLS_PATTERN = "re:a^"
MAX_HISTORY_MESSAGES = 100
MAX_PROMPT_LENGTH = 20000
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
JSON_DECODER = json.JSONDecoder()
DEFAULT_SETTINGS: dict[str, Any] = {
    "vibePath": "vibe",
    "workdir": "",
    "maxTurns": 6,
    "maxPrice": 0.5,
    "timeoutSeconds": 300,
    "enabledTools": "",
    "trustWorkdir": False,
}


class RequestError(Exception):
    pass


class Stopped(Exception):
    pass


def _sanitize_text(value: str, limit: int = 4000) -> str:
    text = ANSI_RE.sub("", value).replace("\x00", "")
    text = re.sub(r"(?i)([\"']?api[_-]?key[\"']?\s*[=:]\s*[\"']?)[^\s,\"']+", r"\1[redacted]", text)
    text = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)\S+", r"\1[redacted]", text)
    text = re.sub(r"\b(?:sk|pk)-[A-Za-z0-9_-]{8,}\b", "[redacted]", text)
    return text.strip()[:limit]


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _extract_assistant_response(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        return ""
    candidates = [text]
    candidates.extend(text[match.start():] for match in re.finditer(r"\[", text))
    for candidate in candidates:
        try:
            data, _ = JSON_DECODER.raw_decode(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, list):
            continue
        for message in reversed(data):
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            content = _content_to_text(message.get("content")).strip()
            if content:
                return content
        return ""
    return _sanitize_text(text)


def _parse_enabled_tools(value: str) -> list[str]:
    tools = [item.strip() for item in re.split(r"[,\n]", value) if item.strip()]
    if len(tools) > 20:
        raise RequestError("20 motifs d’outils maximum.")
    if any(len(tool) > 200 or "\x00" in tool for tool in tools):
        raise RequestError("Motif d’outil invalide.")
    return tools


def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} doit être un entier.")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} doit être un entier.") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{name} doit être un entier.")
    if not minimum <= number <= maximum:
        raise ValueError(f"{name} doit être entre {minimum} et {maximum}.")
    return number


def _bounded_float(value: Any, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} doit être un nombre.")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} doit être un nombre.") from exc
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"{name} doit être entre {minimum} et {maximum}.")
    return number


def _validate_settings(raw: Any, defaults: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Reglages invalides.")
    merged = {**defaults, **raw}
    string_fields = {}
    for key, maximum in (("vibePath", 500), ("workdir", 1000), ("enabledTools", 2000)):
        value = merged.get(key)
        if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
            raise ValueError(f"{key} est invalide.")
        string_fields[key] = value.strip() if key != "enabledTools" else value
    if not string_fields["vibePath"] or not string_fields["workdir"]:
        raise ValueError("Le chemin de Vibe et le dossier de travail sont requis.")
    trust = merged.get("trustWorkdir")
    if not isinstance(trust, bool):
        raise ValueError("trustWorkdir doit être un booléen.")
    return {
        **string_fields,
        "maxTurns": _bounded_int(merged.get("maxTurns"), "maxTurns", 1, 50),
        "maxPrice": _bounded_float(merged.get("maxPrice"), "maxPrice", 0.01, 100.0),
        "timeoutSeconds": _bounded_int(merged.get("timeoutSeconds"), "timeoutSeconds", 30, 1800),
        "trustWorkdir": trust,
    }


def _build_command(
    executable: str,
    settings: dict[str, Any],
    prompt: str,
    workdir: Path,
    resume: bool,
    session_id: str | None,
) -> list[str]:
    command = [
        executable,
        f"--prompt={prompt}",
        "--output",
        "json",
        "--workdir",
        str(workdir),
        "--max-turns",
        str(settings["maxTurns"]),
        "--max-price",
        str(settings["maxPrice"]),
    ]
    if resume:
        command.extend(["--resume", session_id] if session_id else ["--continue"])
    if settings["trustWorkdir"]:
        command.append("--trust")
    tools = _parse_enabled_tools(settings["enabledTools"])
    if tools:
        for tool in tools:
            command.append(f"--enabled-tools={tool}")
    else:
        command.append(f"--enabled-tools={NO_TOOLS_PATTERN}")
    return command


class Plugin:
    def __init__(self) -> None:
        home = Path(getattr(decky, "DECKY_USER_HOME", str(Path.home())))
        settings_dir = Path(
            getattr(decky, "DECKY_PLUGIN_SETTINGS_DIR", str(home / ".config" / "decky-vibe"))
        )
        self.settings_dir = settings_dir
        self.settings_path = settings_dir / "settings.json"
        self.history_path = settings_dir / "history.json"
        self.home = home
        self.settings = self._default_settings()
        self.messages: list[dict[str, Any]] = []
        self.session_id: str | None = None
        self.running = False
        self.stop_requested = False
        self.current_task: asyncio.Task[None] | None = None
        self.current_process: asyncio.subprocess.Process | None = None
        self.vibe_available = False
        self.vibe_version: str | None = None
        self.vibe_error: str | None = None
        self._action_lock = asyncio.Lock()

    def _default_settings(self) -> dict[str, Any]:
        return {**DEFAULT_SETTINGS, "workdir": str(self.home)}

    def _public_state(self) -> dict[str, Any]:
        return {
            "settings": dict(self.settings),
            "messages": [dict(message) for message in self.messages],
            "sessionId": self.session_id,
            "running": self.running,
            "stopping": self.stop_requested,
            "vibeAvailable": self.vibe_available,
            "vibeVersion": self.vibe_version,
            "vibeError": self.vibe_error,
        }

    def _result(self, ok: bool = True, error: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {"ok": ok, "state": self._public_state()}
        if error:
            result["error"] = error
        return result

    async def _emit_state(self) -> None:
        with suppress(Exception):
            await decky.emit("vibe_state", self._public_state())

    def _read_json(self, path: Path, maximum_bytes: int) -> Any:
        if path.stat().st_size > maximum_bytes:
            raise ValueError(f"Fichier trop volumineux: {path.name}")
        return json.loads(path.read_text(encoding="utf-8"))

    def _write_json(self, path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(temporary_path, path)
            os.chmod(path, 0o600)
        finally:
            with suppress(FileNotFoundError):
                temporary_path.unlink()

    def _load_settings(self) -> dict[str, Any]:
        defaults = self._default_settings()
        try:
            return _validate_settings(self._read_json(self.settings_path, 65536), defaults)
        except FileNotFoundError:
            return defaults
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            decky.logger.error("Invalid settings ignored: %s", type(exc).__name__)
            return defaults

    def _load_history(self) -> None:
        try:
            data = self._read_json(self.history_path, 5_000_000)
            if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
                raise ValueError("Historique invalide")
            messages = []
            for raw in data["messages"][-MAX_HISTORY_MESSAGES:]:
                if not isinstance(raw, dict) or raw.get("role") not in ("user", "assistant"):
                    continue
                content = raw.get("content")
                if not isinstance(content, str):
                    continue
                messages.append({
                    "id": str(raw.get("id") or uuid4()),
                    "role": raw["role"],
                    "content": content[:MAX_PROMPT_LENGTH * 2],
                    "error": bool(raw.get("error", False)),
                    "timestamp": str(raw.get("timestamp") or ""),
                })
            self.messages = messages
            session_id = data.get("sessionId")
            self.session_id = session_id if isinstance(session_id, str) and session_id else None
        except FileNotFoundError:
            return
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            decky.logger.error("Invalid history ignored: %s", type(exc).__name__)
            self.messages = []
            self.session_id = None

    def _save_history(self) -> None:
        self._write_json(self.history_path, {
            "version": 1,
            "sessionId": self.session_id,
            "messages": self.messages[-MAX_HISTORY_MESSAGES:],
        })

    def _append_message(self, role: str, content: str, error: bool = False) -> None:
        self.messages.append({
            "id": str(uuid4()),
            "role": role,
            "content": content,
            "error": error,
            "timestamp": datetime.now(UTC).isoformat(),
        })
        self.messages = self.messages[-MAX_HISTORY_MESSAGES:]

    def _resolve_executable(self, configured_path: str) -> str | None:
        raw = configured_path.strip() or "vibe"
        expanded = Path(raw).expanduser()
        candidates = []
        if expanded.is_absolute() or "/" in raw:
            candidates.append(expanded)
        else:
            discovered = shutil.which(raw)
            if discovered:
                candidates.append(Path(discovered))
            candidates.extend([
                self.home / ".local" / "bin" / raw,
                Path("/usr/local/bin") / raw,
                Path("/usr/bin") / raw,
            ])
        for candidate in candidates:
            try:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate.resolve())
            except OSError:
                continue
        return None

    async def _refresh_vibe(self) -> None:
        executable = self._resolve_executable(self.settings["vibePath"])
        if not executable:
            self.vibe_available = False
            self.vibe_version = None
            self.vibe_error = "Vibe CLI introuvable. Vérifiez son chemin dans les paramètres."
            return
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                executable,
                "--version",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
            output = _sanitize_text((stdout or stderr).decode("utf-8", errors="replace"), 500)
            self.vibe_available = process.returncode == 0
            self.vibe_version = output.splitlines()[0] if output and process.returncode == 0 else None
            self.vibe_error = None if process.returncode == 0 else (output or "Impossible d’exécuter Vibe CLI.")
        except asyncio.TimeoutError:
            if process:
                await self._terminate_process(process)
            self.vibe_available = False
            self.vibe_version = None
            self.vibe_error = "La vérification de Vibe CLI a expiré."
        except OSError as exc:
            self.vibe_available = False
            self.vibe_version = None
            self.vibe_error = _sanitize_text(str(exc))

    async def _main(self) -> None:
        self.settings_dir.mkdir(parents=True, exist_ok=True)
        self.settings = self._load_settings()
        self._load_history()
        for path in (self.settings_path, self.history_path):
            with suppress(OSError):
                os.chmod(path, 0o600)
        await self._refresh_vibe()
        decky.logger.info("Vibe CLI plugin loaded")

    async def get_state(self) -> dict[str, Any]:
        return self._public_state()

    async def check_vibe(self) -> dict[str, Any]:
        async with self._action_lock:
            await self._refresh_vibe()
            await self._emit_state()
            return self._result(self.vibe_available, self.vibe_error)

    async def save_settings(self, raw_settings: dict[str, Any]) -> dict[str, Any]:
        async with self._action_lock:
            if self.running:
                return self._result(False, "Arrêtez la requête avant de modifier les paramètres.")
            try:
                self.settings = _validate_settings(raw_settings, self._default_settings())
                self._write_json(self.settings_path, self.settings)
            except (OSError, ValueError) as exc:
                return self._result(False, _sanitize_text(str(exc)))
            await self._refresh_vibe()
            await self._emit_state()
            return self._result()

    async def start_prompt(self, prompt: str, continue_session: bool) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            return self._result(False, "Saisissez un message.")
        prompt = prompt.strip()
        if len(prompt) > MAX_PROMPT_LENGTH:
            return self._result(False, f"Message limité à {MAX_PROMPT_LENGTH} caractères.")
        async with self._action_lock:
            if self.running:
                return self._result(False, "Une requête Vibe est déjà en cours.")
            had_context = bool(self.session_id or self.messages)
            resume = bool(continue_session and had_context)
            if not continue_session:
                self.messages = []
                self.session_id = None
            session_id = self.session_id
            self._append_message("user", prompt)
            try:
                self._save_history()
            except OSError as exc:
                return self._result(False, _sanitize_text(str(exc)))
            self.running = True
            self.stop_requested = False
            self.current_task = asyncio.create_task(self._run_prompt(
                prompt=prompt,
                settings=dict(self.settings),
                resume=resume,
                session_id=session_id,
            ))
            await self._emit_state()
            return self._result()

    async def stop_prompt(self) -> dict[str, Any]:
        if not self.running:
            return self._result(False, "Aucune requête en cours.")
        self.stop_requested = True
        if self.current_process:
            await self._terminate_process(self.current_process)
        await self._emit_state()
        return self._result()

    async def clear_history(self) -> dict[str, Any]:
        async with self._action_lock:
            if self.running:
                return self._result(False, "Arrêtez la requête avant de commencer une nouvelle session.")
            self.messages = []
            self.session_id = None
            try:
                self._save_history()
            except OSError as exc:
                return self._result(False, _sanitize_text(str(exc)))
            await self._emit_state()
            return self._result()

    def _validated_workdir(self, configured: str) -> Path:
        workdir = Path(configured).expanduser().resolve()
        if not workdir.is_dir():
            raise RequestError(f"Dossier de travail introuvable: {workdir}")
        return workdir

    def _session_root(self, workdir: Path) -> Path | None:
        vibe_home = Path(os.environ.get("VIBE_HOME", str(self.home / ".vibe"))).expanduser()
        save_dir = vibe_home / "logs" / "session"
        for config_path in (vibe_home / "config.toml", workdir / ".vibe" / "config.toml"):
            try:
                data = tomllib.loads(config_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, tomllib.TOMLDecodeError):
                continue
            session = data.get("session_logging")
            if not isinstance(session, dict):
                continue
            if session.get("enabled") is False:
                return None
            configured_dir = session.get("save_dir")
            if isinstance(configured_dir, str) and configured_dir:
                save_dir = Path(configured_dir).expanduser()
                if not save_dir.is_absolute():
                    save_dir = workdir / save_dir
        return save_dir.resolve()

    def _session_snapshot(self, root: Path | None) -> set[Path]:
        if root is None:
            return set()
        with suppress(OSError):
            return set(root.glob("*/meta.json"))
        return set()

    def _discover_session_id(
        self,
        root: Path | None,
        before: set[Path],
        workdir: Path,
    ) -> str | None:
        if root is None:
            return None
        candidates = []
        try:
            paths = set(root.glob("*/meta.json")) - before
        except OSError:
            return None
        for path in paths:
            try:
                metadata = self._read_json(path, 65536)
                if not isinstance(metadata, dict):
                    continue
                session_id = metadata.get("session_id")
                environment = metadata.get("environment") or {}
                if not isinstance(session_id, str) or not session_id:
                    continue
                if environment.get("working_directory") != str(workdir):
                    continue
                candidates.append((path.stat().st_mtime, session_id))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        return max(candidates)[1] if candidates else None

    async def _terminate_process(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError:
            with suppress(ProcessLookupError):
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()

    async def _run_prompt(
        self,
        prompt: str,
        settings: dict[str, Any],
        resume: bool,
        session_id: str | None,
    ) -> None:
        process: asyncio.subprocess.Process | None = None
        session_root: Path | None = None
        session_before: set[Path] = set()
        workdir: Path | None = None
        try:
            workdir = self._validated_workdir(settings["workdir"])
            executable = self._resolve_executable(settings["vibePath"])
            if not executable:
                raise RequestError(
                    "Vibe CLI introuvable. Installez-le, lancez `vibe --setup` en mode Bureau, "
                    "puis vérifiez son chemin dans les paramètres."
                )
            session_root = self._session_root(workdir)
            session_before = self._session_snapshot(session_root)
            command = _build_command(executable, settings, prompt, workdir, resume, session_id)
            if self.stop_requested:
                raise Stopped()
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(workdir),
                env={**os.environ, "NO_COLOR": "1", "TERM": "dumb"},
                start_new_session=True,
            )
            self.current_process = process
            if self.stop_requested:
                await self._terminate_process(process)
                raise Stopped()
            communication = asyncio.create_task(process.communicate())
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    asyncio.shield(communication),
                    timeout=settings["timeoutSeconds"],
                )
            except asyncio.TimeoutError as exc:
                await self._terminate_process(process)
                await communication
                raise RequestError(f"Délai de {settings['timeoutSeconds']} s dépassé.") from exc
            if self.stop_requested:
                raise Stopped()
            if process.returncode != 0:
                stderr = _sanitize_text(stderr_bytes.decode("utf-8", errors="replace"))
                raise RequestError(stderr or f"Vibe a échoué avec le code {process.returncode}.")
            response = _extract_assistant_response(stdout_bytes.decode("utf-8", errors="replace"))
            self._append_message("assistant", response or "Vibe n’a renvoyé aucun texte.")
        except Stopped:
            self._append_message("assistant", "Requête arrêtée.")
        except asyncio.CancelledError:
            raise
        except RequestError as exc:
            self._append_message("assistant", _sanitize_text(str(exc)), error=True)
        except OSError as exc:
            self._append_message("assistant", _sanitize_text(f"Impossible d’exécuter Vibe: {exc}"), error=True)
        except Exception as exc:
            decky.logger.error("Unexpected Vibe request error: %s", type(exc).__name__)
            self._append_message(
                "assistant",
                f"Erreur Vibe inattendue ({type(exc).__name__}).",
                error=True,
            )
        finally:
            if process and process.returncode is None:
                await self._terminate_process(process)
            if workdir is not None:
                discovered = self._discover_session_id(session_root, session_before, workdir)
                if discovered:
                    self.session_id = discovered
            self.current_process = None
            self.running = False
            self.stop_requested = False
            if self.current_task is asyncio.current_task():
                self.current_task = None
            try:
                self._save_history()
            except OSError as exc:
                decky.logger.error("Could not save history: %s", type(exc).__name__)
            await self._emit_state()

    async def _unload(self) -> None:
        if self.running:
            await self.stop_prompt()
        task = self.current_task
        if task and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            except asyncio.TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        decky.logger.info("Vibe CLI plugin unloaded")
