from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import copy
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import tempfile
import tomllib
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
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
MAX_ROUTINES = 50
AUTH_BROWSER_BASE = "https://console.mistral.ai"
AUTH_API_BASE = "https://console.mistral.ai/api"
AUTH_START_URL = f"{AUTH_API_BASE}/vibe/sign-in"
AUTH_POLL_INTERVAL = 3.0


class RequestError(Exception):
    pass


class Stopped(Exception):
    pass


class AuthError(Exception):
    pass


class AuthCancelled(Exception):
    pass


@dataclass(frozen=True)
class AuthProcess:
    process_id: str
    sign_in_url: str
    poll_url: str
    expires_at: datetime


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_AUTH_OPENER = build_opener(_NoRedirect)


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


def _valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,199}", value) is not None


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
        command.append(f"--resume={session_id}" if session_id else "--continue")
    if settings["trustWorkdir"]:
        command.append("--trust")
    tools = _parse_enabled_tools(settings["enabledTools"])
    if tools:
        for tool in tools:
            command.append(f"--enabled-tools={tool}")
    else:
        command.append(f"--enabled-tools={NO_TOOLS_PATTERN}")
    return command


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _validate_auth_url(value: Any, base_url: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise AuthError("URL de connexion Mistral invalide.")
    try:
        current = urlsplit(value)
        expected = urlsplit(base_url)
        if (
            current.scheme != "https"
            or current.hostname != "console.mistral.ai"
            or current.port not in (None, 443)
            or current.username is not None
            or current.password is not None
        ):
            raise AuthError("URL de connexion Mistral invalide.")
        base_path = expected.path.rstrip("/")
        if base_path and not (
            current.path == base_path or current.path.startswith(f"{base_path}/")
        ):
            raise AuthError("URL de connexion Mistral invalide.")
    except ValueError as exc:
        raise AuthError("URL de connexion Mistral invalide.") from exc
    return value


def _https_json(method: str, url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    _validate_auth_url(url, AUTH_API_BASE)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "User-Agent": "decky-vibe/0.2"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with _AUTH_OPENER.open(request, timeout=15) as response:
            if not 200 <= response.status < 300:
                raise AuthError(f"Le service de connexion Mistral a répondu {response.status}.")
            _validate_auth_url(response.geturl(), AUTH_API_BASE)
            body = response.read(65537)
            if len(body) > 65536:
                raise AuthError("Réponse de connexion Mistral trop volumineuse.")
            result = json.loads(body)
            if not isinstance(result, dict):
                raise AuthError("Réponse de connexion Mistral invalide.")
            return result
    except AuthError:
        raise
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        raise AuthError("Le service de connexion Mistral est inaccessible.") from exc


def _parse_auth_process(payload: dict[str, Any]) -> AuthProcess:
    try:
        process_id = payload["process_id"]
        if not isinstance(process_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", process_id):
            raise AuthError("Réponse de connexion Mistral invalide.")
        expires_value = payload["expires_at"]
        if not isinstance(expires_value, str):
            raise AuthError("Réponse de connexion Mistral invalide.")
        expires_at = datetime.fromisoformat(expires_value.replace("Z", "+00:00"))
        if expires_at.tzinfo is None:
            raise AuthError("Réponse de connexion Mistral invalide.")
        return AuthProcess(
            process_id=process_id,
            sign_in_url=_validate_auth_url(payload["sign_in_url"], AUTH_BROWSER_BASE),
            poll_url=_validate_auth_url(payload["poll_url"], AUTH_API_BASE),
            expires_at=expires_at.astimezone(UTC),
        )
    except AuthError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthError("Réponse de connexion Mistral invalide.") from exc


def _parse_env_line(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[7:].lstrip()
    key, separator, value = stripped.partition("=")
    key = key.strip()
    if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return None
    return key, value.strip()


def _env_has_key(path: Path, expected_key: str) -> bool:
    try:
        if path.stat().st_size > 1_000_000:
            return False
        for line in path.read_text(encoding="utf-8").splitlines():
            parsed = _parse_env_line(line)
            if not parsed or parsed[0] != expected_key:
                continue
            if parsed[1].strip().strip("\"'").strip():
                return True
    except (OSError, UnicodeError):
        return False
    return False


def _validate_routine_data(
    raw: Any,
    defaults: dict[str, Any],
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Routine invalide.")
    name = raw.get("name")
    prompt = raw.get("prompt")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ValueError("Le nom de la routine doit contenir entre 1 et 80 caractères.")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.strip()) > MAX_PROMPT_LENGTH:
        raise ValueError(f"Le prompt doit contenir entre 1 et {MAX_PROMPT_LENGTH} caractères.")
    continue_session = raw.get("continueSession", False)
    if not isinstance(continue_session, bool):
        raise ValueError("continueSession doit être un booléen.")
    raw_settings = raw.get("settings")
    if not isinstance(raw_settings, dict):
        raise ValueError("Reglages de routine invalides.")
    settings = _validate_settings(
        {**defaults, **raw_settings, "vibePath": defaults["vibePath"]},
        defaults,
    )
    settings.pop("vibePath", None)
    previous = existing or {}
    routine_id = previous.get("id")
    if not isinstance(routine_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", routine_id):
        routine_id = str(uuid4())
    session_id = previous.get("sessionId")
    if not _valid_session_id(session_id):
        session_id = None
    now = datetime.now(UTC).isoformat()
    created_at = previous.get("createdAt")
    updated_at = previous.get("updatedAt")
    return {
        "id": routine_id,
        "name": name.strip(),
        "prompt": prompt.strip(),
        "continueSession": continue_session,
        "sessionId": session_id,
        "settings": settings,
        "createdAt": created_at if isinstance(created_at, str) else now,
        "updatedAt": updated_at if isinstance(updated_at, str) else now,
    }


class Plugin:
    def __init__(self) -> None:
        home = Path(getattr(decky, "DECKY_USER_HOME", str(Path.home())))
        settings_dir = Path(
            getattr(decky, "DECKY_PLUGIN_SETTINGS_DIR", str(home / ".config" / "decky-vibe"))
        )
        self.settings_dir = settings_dir
        self.settings_path = settings_dir / "settings.json"
        self.history_path = settings_dir / "history.json"
        self.routines_path = settings_dir / "routines.json"
        self.home = home
        self.vibe_home = Path(os.environ.get("VIBE_HOME", str(home / ".vibe"))).expanduser()
        self.settings = self._default_settings()
        self.messages: list[dict[str, Any]] = []
        self.routines: list[dict[str, Any]] = []
        self.session_id: str | None = None
        self.running = False
        self.stop_requested = False
        self.current_task: asyncio.Task[None] | None = None
        self.current_process: asyncio.subprocess.Process | None = None
        self.vibe_available = False
        self.vibe_version: str | None = None
        self.vibe_error: str | None = None
        self.auth_status = "unknown"
        self.auth_error: str | None = None
        self.login_task: asyncio.Task[None] | None = None
        self.login_cancelled = False
        self._action_lock = asyncio.Lock()

    def _default_settings(self) -> dict[str, Any]:
        return {**DEFAULT_SETTINGS, "workdir": str(self.home)}

    def _public_state(self) -> dict[str, Any]:
        return {
            "settings": dict(self.settings),
            "messages": [dict(message) for message in self.messages],
            "routines": copy.deepcopy(self.routines),
            "sessionId": self.session_id,
            "running": self.running,
            "stopping": self.stop_requested,
            "vibeAvailable": self.vibe_available,
            "vibeVersion": self.vibe_version,
            "vibeError": self.vibe_error,
            "authStatus": self.auth_status,
            "authError": self.auth_error,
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

    def _write_private(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(temporary_path, path)
            os.chmod(path, 0o600)
        finally:
            with suppress(FileNotFoundError):
                temporary_path.unlink()

    def _write_json(self, path: Path, value: Any) -> None:
        content = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        self._write_private(path, content)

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
                message = {
                    "id": str(raw.get("id") or uuid4()),
                    "role": raw["role"],
                    "content": content[:MAX_PROMPT_LENGTH * 2],
                    "error": bool(raw.get("error", False)),
                    "timestamp": str(raw.get("timestamp") or ""),
                }
                if isinstance(raw.get("routineName"), str):
                    message["routineName"] = raw["routineName"][:80]
                messages.append(message)
            self.messages = messages
            session_id = data.get("sessionId")
            self.session_id = session_id if _valid_session_id(session_id) else None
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

    def _append_message(
        self,
        role: str,
        content: str,
        error: bool = False,
        routine_name: str | None = None,
    ) -> None:
        message: dict[str, Any] = {
            "id": str(uuid4()),
            "role": role,
            "content": content,
            "error": error,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if routine_name:
            message["routineName"] = routine_name
        self.messages.append(message)
        self.messages = self.messages[-MAX_HISTORY_MESSAGES:]

    def _load_routines(self) -> None:
        try:
            data = self._read_json(self.routines_path, 2_000_000)
            if not isinstance(data, dict) or not isinstance(data.get("routines"), list):
                raise ValueError("Routines invalides")
            routines = []
            for raw in data["routines"][:MAX_ROUTINES]:
                if not isinstance(raw, dict):
                    continue
                try:
                    routines.append(self._validate_routine(raw, existing=raw))
                except ValueError:
                    continue
            self.routines = routines
        except FileNotFoundError:
            return
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            decky.logger.error("Invalid routines ignored: %s", type(exc).__name__)
            self.routines = []

    def _save_routines(self) -> None:
        self._write_json(self.routines_path, {
            "version": 1,
            "routines": self.routines,
        })

    def _validate_routine(
        self,
        raw: Any,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _validate_routine_data(raw, self._default_settings(), existing)

    def _find_routine(self, routine_id: str) -> dict[str, Any] | None:
        return next((routine for routine in self.routines if routine["id"] == routine_id), None)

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

    def _refresh_auth_status(self) -> None:
        if self.login_task and not self.login_task.done():
            return
        configured = bool(os.environ.get("MISTRAL_API_KEY")) or _env_has_key(
            self.vibe_home / ".env",
            "MISTRAL_API_KEY",
        )
        self.auth_status = "configured" if configured else "missing"
        self.auth_error = None

    def _save_api_key(self, api_key: Any) -> None:
        if not isinstance(api_key, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,512}", api_key):
            raise AuthError("Réponse de connexion Mistral invalide.")
        env_path = self.vibe_home / ".env"
        try:
            if env_path.exists():
                if env_path.stat().st_size > 1_000_000:
                    raise AuthError("Le fichier ~/.vibe/.env est trop volumineux.")
                lines = env_path.read_text(encoding="utf-8").splitlines()
            else:
                lines = []
            updated = []
            replaced = False
            for line in lines:
                parsed = _parse_env_line(line)
                if parsed and parsed[0] == "MISTRAL_API_KEY":
                    if not replaced:
                        updated.append(f"MISTRAL_API_KEY={api_key}")
                        replaced = True
                    continue
                updated.append(line)
            if not replaced:
                updated.append(f"MISTRAL_API_KEY={api_key}")
            self._write_private(env_path, "\n".join(updated).rstrip() + "\n")
            os.environ["MISTRAL_API_KEY"] = api_key
        except AuthError:
            raise
        except (OSError, UnicodeError) as exc:
            raise AuthError("Impossible d’enregistrer la clé dans ~/.vibe/.env.") from exc

    async def start_login(self) -> dict[str, Any]:
        async with self._action_lock:
            if self.running:
                return self._result(False, "Arrêtez la requête avant de vous connecter.")
            if self.login_task and not self.login_task.done():
                return self._result(False, "Une connexion est déjà en cours.")
            self.auth_status = "starting"
            self.auth_error = None
            self.login_cancelled = False
            await self._emit_state()
            try:
                verifier, challenge = _generate_pkce_pair()
                payload = await asyncio.to_thread(_https_json, "POST", AUTH_START_URL, {
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                })
                process = _parse_auth_process(payload)
            except AuthError as exc:
                self.auth_status = "error"
                self.auth_error = str(exc)
                await self._emit_state()
                return self._result(False, str(exc))
            except Exception as exc:
                decky.logger.error("Unexpected login start error: %s", type(exc).__name__)
                self.auth_status = "error"
                self.auth_error = "Impossible de démarrer la connexion Mistral."
                await self._emit_state()
                return self._result(False, self.auth_error)
            self.auth_status = "waiting"
            self.login_task = asyncio.create_task(self._complete_login(process, verifier))
            await self._emit_state()
            result = self._result()
            result["signInUrl"] = process.sign_in_url
            return result

    async def cancel_login(self) -> dict[str, Any]:
        async with self._action_lock:
            if not self.login_task or self.login_task.done():
                return self._result(False, "Aucune connexion en cours.")
            self.login_cancelled = True
            self.auth_status = "cancelling"
            await self._emit_state()
            return self._result()

    async def _complete_login(self, process: AuthProcess, verifier: str) -> None:
        try:
            while True:
                if self.login_cancelled:
                    raise AuthCancelled()
                if datetime.now(UTC) >= process.expires_at:
                    raise AuthError("La connexion Mistral a expiré. Réessayez.")
                payload = await asyncio.to_thread(_https_json, "GET", process.poll_url)
                if self.login_cancelled:
                    raise AuthCancelled()
                status = payload.get("status")
                if status == "pending":
                    await asyncio.sleep(AUTH_POLL_INTERVAL)
                    continue
                if status == "completed":
                    exchange_token = payload.get("exchange_token")
                    if not isinstance(exchange_token, str) or not exchange_token or len(exchange_token) > 4096:
                        raise AuthError("Réponse de connexion Mistral invalide.")
                    exchange_url = (
                        f"{AUTH_API_BASE}/vibe/sign-in/"
                        f"{quote(process.process_id, safe='')}/exchange"
                    )
                    exchange = await asyncio.to_thread(_https_json, "POST", exchange_url, {
                        "exchange_token": exchange_token,
                        "code_verifier": verifier,
                    })
                    if self.login_cancelled:
                        raise AuthCancelled()
                    self._save_api_key(exchange.get("api_key"))
                    self.auth_status = "configured"
                    self.auth_error = None
                    return
                if status == "denied":
                    raise AuthError("Connexion Mistral refusée.")
                if status == "expired":
                    raise AuthError("La connexion Mistral a expiré. Réessayez.")
                if status == "error":
                    raise AuthError("La connexion Mistral a échoué.")
                raise AuthError("Réponse de connexion Mistral invalide.")
        except AuthCancelled:
            self.auth_status = "missing"
            self.auth_error = None
        except AuthError as exc:
            self.auth_status = "error"
            self.auth_error = str(exc)
        except asyncio.CancelledError:
            self.auth_status = "missing"
            self.auth_error = None
            raise
        except Exception as exc:
            decky.logger.error("Unexpected login completion error: %s", type(exc).__name__)
            self.auth_status = "error"
            self.auth_error = "La connexion Mistral a échoué."
        finally:
            if self.login_task is asyncio.current_task():
                self.login_task = None
            await self._emit_state()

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
        self._load_routines()
        for path in (self.settings_path, self.history_path, self.routines_path):
            with suppress(OSError):
                os.chmod(path, 0o600)
        self._refresh_auth_status()
        await self._refresh_vibe()
        decky.logger.info("Vibe CLI plugin loaded")

    async def get_state(self) -> dict[str, Any]:
        return self._public_state()

    async def check_vibe(self) -> dict[str, Any]:
        async with self._action_lock:
            self._refresh_auth_status()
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

    async def save_routine(self, raw_routine: dict[str, Any]) -> dict[str, Any]:
        async with self._action_lock:
            if self.running:
                return self._result(False, "Arrêtez la requête avant de modifier les routines.")
            existing = None
            if isinstance(raw_routine, dict) and isinstance(raw_routine.get("id"), str) and raw_routine["id"]:
                existing = self._find_routine(raw_routine["id"])
                if not existing:
                    return self._result(False, "Routine introuvable.")
            if not existing and len(self.routines) >= MAX_ROUTINES:
                return self._result(False, f"{MAX_ROUTINES} routines maximum.")
            try:
                routine = self._validate_routine(raw_routine, existing)
                routine["updatedAt"] = datetime.now(UTC).isoformat()
                updated = list(self.routines)
                if existing:
                    index = next(index for index, item in enumerate(updated) if item["id"] == existing["id"])
                    updated[index] = routine
                else:
                    updated.append(routine)
                self._write_json(self.routines_path, {"version": 1, "routines": updated})
                self.routines = updated
            except (OSError, ValueError) as exc:
                return self._result(False, _sanitize_text(str(exc)))
            await self._emit_state()
            return self._result()

    async def delete_routine(self, routine_id: str) -> dict[str, Any]:
        async with self._action_lock:
            if self.running:
                return self._result(False, "Arrêtez la requête avant de modifier les routines.")
            routine = self._find_routine(routine_id) if isinstance(routine_id, str) else None
            if not routine:
                return self._result(False, "Routine introuvable.")
            updated = [item for item in self.routines if item["id"] != routine_id]
            try:
                self._write_json(self.routines_path, {"version": 1, "routines": updated})
            except OSError as exc:
                return self._result(False, _sanitize_text(str(exc)))
            self.routines = updated
            await self._emit_state()
            return self._result()

    async def start_prompt(self, prompt: str, continue_session: bool) -> dict[str, Any]:
        return await self._start_request(prompt, continue_session, None)

    async def start_routine(self, routine_id: str) -> dict[str, Any]:
        return await self._start_request(None, False, routine_id)

    async def _start_request(
        self,
        prompt: str | None,
        continue_session: bool,
        routine_id: str | None,
    ) -> dict[str, Any]:
        async with self._action_lock:
            if self.running:
                return self._result(False, "Une requête Vibe est déjà en cours.")
            routine = self._find_routine(routine_id) if routine_id else None
            if routine_id and not routine:
                return self._result(False, "Routine introuvable.")
            routine_name = routine["name"] if routine else None
            if routine:
                prompt = routine["prompt"]
                continue_session = routine["continueSession"]
            if not isinstance(prompt, str) or not prompt.strip():
                return self._result(False, "Saisissez un message.")
            prompt = prompt.strip()
            if len(prompt) > MAX_PROMPT_LENGTH:
                return self._result(False, f"Message limité à {MAX_PROMPT_LENGTH} caractères.")
            if routine:
                settings = {**self.settings, **routine["settings"]}
                session_id = routine.get("sessionId")
                resume = bool(continue_session and session_id)
            else:
                settings = dict(self.settings)
                had_context = bool(self.session_id or self.messages)
                resume = bool(continue_session and had_context)
                if not continue_session:
                    self.messages = []
                    self.session_id = None
                session_id = self.session_id
            self._append_message("user", prompt, routine_name=routine_name)
            try:
                self._save_history()
            except OSError as exc:
                return self._result(False, _sanitize_text(str(exc)))
            self.running = True
            self.stop_requested = False
            self.current_task = asyncio.create_task(self._run_prompt(
                prompt=prompt,
                settings=settings,
                resume=resume,
                session_id=session_id,
                routine_id=routine_id,
                routine_name=routine_name,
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
        save_dir = self.vibe_home / "logs" / "session"
        for config_path in (self.vibe_home / "config.toml", workdir / ".vibe" / "config.toml"):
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
                if not _valid_session_id(session_id):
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
        routine_id: str | None,
        routine_name: str | None,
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
            self._append_message(
                "assistant",
                response or "Vibe n’a renvoyé aucun texte.",
                routine_name=routine_name,
            )
        except Stopped:
            self._append_message("assistant", "Requête arrêtée.", routine_name=routine_name)
        except asyncio.CancelledError:
            raise
        except RequestError as exc:
            self._append_message(
                "assistant",
                _sanitize_text(str(exc)),
                error=True,
                routine_name=routine_name,
            )
        except OSError as exc:
            self._append_message(
                "assistant",
                _sanitize_text(f"Impossible d’exécuter Vibe: {exc}"),
                error=True,
                routine_name=routine_name,
            )
        except Exception as exc:
            decky.logger.error("Unexpected Vibe request error: %s", type(exc).__name__)
            self._append_message(
                "assistant",
                f"Erreur Vibe inattendue ({type(exc).__name__}).",
                error=True,
                routine_name=routine_name,
            )
        finally:
            if process and process.returncode is None:
                await self._terminate_process(process)
            if workdir is not None:
                discovered = self._discover_session_id(session_root, session_before, workdir)
                if discovered and routine_id:
                    routine = self._find_routine(routine_id)
                    if routine:
                        routine["sessionId"] = discovered
                        try:
                            self._save_routines()
                        except OSError as exc:
                            decky.logger.error("Could not save routine session: %s", type(exc).__name__)
                elif discovered:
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
        if self.login_task and not self.login_task.done():
            self.login_cancelled = True
            self.login_task.cancel()
            await asyncio.gather(self.login_task, return_exceptions=True)
        decky.logger.info("Vibe CLI plugin unloaded")
