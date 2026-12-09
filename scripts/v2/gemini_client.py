"""Centralized Gemini API client and multi-key quota rotation pool."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_AI_ENV_PATH = Path("/home/tensor/ktizo/ktizo_io/config/ai.env")

REQUIRED_MODEL_ROLES = (
    "GEMINI_TEXT_MODEL",
    "GEMINI_MULTIMODAL_MODEL",
    "GEMINI_QUALITY_MODEL",
    "GEMINI_TRANSCRIPTION_MODEL",
    "GEMINI_EMBEDDING_MODEL",
)

RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
RETRYABLE_STATUS_RE = re.compile(r"(?<!\d)(408|429|500|502|503|504)(?!\d)")


@dataclass(frozen=True)
class AIConfig:
    """Validated Gemini model configuration and API keys."""

    models: dict[str, str]
    api_keys: tuple[str, ...]
    ai_env_path: Path


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse literal KEY=value entries from an env file without interpolation."""
    if not path.exists():
        raise FileNotFoundError(f"Central AI config file not found: {path}")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    return values


def load_ai_config(repo_root: Path | None = None) -> AIConfig:
    """Load API keys from .env and central model roles from ktizo_io/config/ai.env."""
    root = repo_root or REPO_ROOT
    dotenv_path = root / ".env"
    if dotenv_path.exists():
        load_dotenv(dotenv_path, override=False)

    ai_env_raw = os.getenv("KTIZO_AI_ENV") or str(DEFAULT_AI_ENV_PATH)
    ai_env_path = Path(ai_env_raw).expanduser()
    central_values = _parse_env_file(ai_env_path)

    models: dict[str, str] = {}
    missing_roles = []
    for role in REQUIRED_MODEL_ROLES:
        value = os.getenv(role) or central_values.get(role)
        if not value:
            missing_roles.append(role)
        else:
            models[role] = value
    if missing_roles:
        raise ValueError(
            "Missing required central AI model role(s): " + ", ".join(missing_roles)
        )

    keys: list[str] = []
    raw_keys = os.getenv("GEMINI_API_KEYS", "")
    for item in raw_keys.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    single_key = os.getenv("GEMINI_API_KEY", "").strip()
    if single_key and single_key not in keys:
        keys.append(single_key)
    if not keys:
        raise ValueError("No GEMINI_API_KEYS or GEMINI_API_KEY configured in environment/.env")

    return AIConfig(models=models, api_keys=tuple(keys), ai_env_path=ai_env_path)


def _positive_seconds(value: Any) -> float:
    try:
        seconds = float(value)
        return seconds if seconds >= 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _server_retry_delay(exc: Exception) -> float:
    """Extract Retry-After or google.rpc.RetryInfo delay seconds if present."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    delay = _positive_seconds(retry_after)
    if retry_after and not delay:
        try:
            delay = max(0.0, parsedate_to_datetime(retry_after).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            pass

    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        err = details.get("error", details)
        details = err.get("details", []) if isinstance(err, dict) else []
    if isinstance(details, list):
        for item in details:
            if not isinstance(item, dict):
                continue
            if str(item.get("@type", "")).endswith("google.rpc.RetryInfo"):
                duration = item.get("retryDelay")
                if isinstance(duration, str) and duration.endswith("s"):
                    delay = max(delay, _positive_seconds(duration[:-1]))
    return delay


def _is_retryable_error(exc: Exception) -> bool:
    """Identify transient HTTP/Gemini errors eligible for retry or key rotation."""
    error_text = str(exc).upper()
    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    try:
        status_code = int(status_code)
    except (TypeError, ValueError):
        status_code = None
    status_name = str(getattr(exc, "status", "")).upper()

    return (
        isinstance(exc, (httpx.RequestError, TimeoutError))
        or status_code in RETRYABLE_STATUS_CODES
        or status_name in {"UNAVAILABLE", "RESOURCE_EXHAUSTED", "INTERNAL"}
        or RETRYABLE_STATUS_RE.search(error_text) is not None
        or "UNAVAILABLE" in error_text
        or "RESOURCE_EXHAUSTED" in error_text
    )


def _seconds(value: Any) -> float:
    if isinstance(value, str) and value.endswith("s"):
        value = value[:-1]
    return max(0.0, float(value))


def resolve_redirect_url(url: str, timeout: float = 5.0) -> str:
    """Resolve vertexaisearch grounding redirect URLs to their canonical target."""
    if not url or "vertexaisearch.cloud.google.com/grounding-api-redirect" not in url:
        return url
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout) as client:
            with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as resp:
                return str(resp.url)
    except Exception:
        return url


def _parse_diarized_transcription(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse speaker-diarized utterances from /v1beta/interactions response."""
    if data.get("status") != "completed":
        raise ValueError(
            f"Gemini transcription did not complete (status={data.get('status')!r}, error={data.get('error')!r})"
        )
    blocks = data.get("outputs") or [
        content
        for step in data.get("steps", [])
        if step.get("type") == "model_output"
        for content in step.get("content", [])
    ]
    segments: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") != "text":
            continue
        raw_text = block.get("text", "")
        words = [a for a in block.get("annotations", []) if a.get("type") == "word_info"]
        if not words:
            cleaned = raw_text.strip()
            if cleaned:
                segments.append({"speaker": "unknown", "text": cleaned, "start": 0.0, "end": 0.0})
            continue
        encoded = raw_text.encode("utf-8")
        for word in words:
            text = word.get("text")
            if text is None:
                text = encoded[word["start_index"] : word["end_index"]].decode("utf-8", errors="replace")
            start = _seconds(word["start_offset"])
            end = max(start, _seconds(word["end_offset"]))
            speaker = word.get("speaker") or "unknown"
            if (
                segments
                and segments[-1]["speaker"] == speaker
                and 0 <= start - segments[-1]["end"] <= 1.8
                and end - segments[-1]["start"] <= 40.0
            ):
                segments[-1]["text"] += text
                segments[-1]["end"] = end
            else:
                segments.append({"speaker": speaker, "text": text, "start": start, "end": end})
    return segments


class GeminiPool:
    """Thread-safe Gemini API client pool with key rotation and central model roles."""

    def __init__(self, config: AIConfig | None = None, timeout_ms: int = 300000):
        self.config = config or load_ai_config()
        self._lock = threading.Lock()
        self._index = 0
        self._timeout_ms = timeout_ms
        self._clients: dict[str, genai.Client] = {
            key: genai.Client(
                api_key=key,
                http_options=types.HttpOptions(api_version="v1beta", timeout=timeout_ms),
            )
            for key in self.config.api_keys
        }

    def model_for(self, role: str) -> str:
        """Return configured model ID for a role name without fallback."""
        env_key = role if role.startswith("GEMINI_") else f"GEMINI_{role.upper()}_MODEL"
        if env_key not in self.config.models:
            raise KeyError(f"Model role {env_key} not configured in {self.config.ai_env_path}")
        return self.config.models[env_key]

    def _next_key_pair(self) -> tuple[str, genai.Client]:
        with self._lock:
            key = self.config.api_keys[self._index % len(self.config.api_keys)]
            self._index += 1
        return key, self._clients[key]

    def _run_with_rotation(self, operation_name: str, fn, max_attempts: int = 6):
        last_exc: Exception | None = None
        num_keys = len(self.config.api_keys)
        with self._lock:
            start_idx = self._index
            self._index += 1

        for attempt in range(max_attempts):
            key = self.config.api_keys[(start_idx + attempt) % num_keys]
            client = self._clients[key]
            try:
                return fn(key, client)
            except Exception as exc:
                last_exc = exc
                if not _is_retryable_error(exc) or attempt == max_attempts - 1:
                    raise
                # Rotate immediately if multiple keys exist; apply backoff on full cycles
                server_delay = _server_retry_delay(exc)
                if num_keys > 1 and attempt < num_keys - 1 and server_delay == 0:
                    delay = 1.5
                else:
                    cycle = attempt // max(1, num_keys)
                    delay = max(server_delay, min(120.0, (4.0 * (2**cycle)) + random.uniform(0.5, 2.5)))
                logger.warning(
                    "%s failed on attempt %d/%d (%s); retrying in %.1fs",
                    operation_name,
                    attempt + 1,
                    max_attempts,
                    str(exc)[:140],
                    delay,
                )
                time.sleep(delay)
        assert last_exc is not None
        raise last_exc

    def generate_text(
        self,
        role: str,
        prompt: str | list[Any],
        system_instruction: str | None = None,
        json_schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
    ) -> str:
        """Generate text or schema-constrained JSON using the specified central model role."""
        model = self.model_for(role)
        config_kwargs: dict[str, Any] = {"temperature": temperature}
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if json_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_schema"] = json_schema
        gen_config = types.GenerateContentConfig(**config_kwargs)

        def _call(_key: str, client: genai.Client) -> str:
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=gen_config,
            )
            if not resp.candidates:
                raise RuntimeError(f"Empty candidates returned by {model}")
            text = resp.text or ""
            if not text.strip():
                raise RuntimeError(f"Empty text returned by {model}")
            return text

        return self._run_with_rotation(f"generate_text({model})", _call)

    def generate_json(
        self,
        role: str,
        prompt: str | list[Any],
        json_schema: dict[str, Any],
        system_instruction: str | None = None,
        temperature: float = 0.1,
    ) -> Any:
        """Generate and parse strict JSON using central model role."""
        raw = self.generate_text(
            role=role,
            prompt=prompt,
            system_instruction=system_instruction,
            json_schema=json_schema,
            temperature=temperature,
        )
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            match = re.search(r"(\{.*\}|\[.*\])", raw, re.DOTALL)
            if match:
                return json.loads(match.group(1))
            raise

    def grounded_search(
        self,
        query_prompt: str,
        system_instruction: str | None = None,
        resolve_urls: bool = True,
    ) -> dict[str, Any]:
        """Run Google Search grounding via GEMINI_MULTIMODAL_MODEL (never sets JSON mime type)."""
        model = self.model_for("MULTIMODAL")
        config_kwargs: dict[str, Any] = {
            "tools": [types.Tool(google_search=types.GoogleSearch())],
            "temperature": 0.2,
        }
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        gen_config = types.GenerateContentConfig(**config_kwargs)

        def _call(_key: str, client: genai.Client) -> dict[str, Any]:
            resp = client.models.generate_content(
                model=model,
                contents=query_prompt,
                config=gen_config,
            )
            if not resp.candidates:
                raise RuntimeError("Empty candidates from grounded_search")
            candidate = resp.candidates[0]
            text = (resp.text or "").strip()
            raw_sources: list[tuple[str, str]] = []
            gm = getattr(candidate, "grounding_metadata", None)
            chunks = getattr(gm, "grounding_chunks", None) or []
            for chunk in chunks:
                web = getattr(chunk, "web", None)
                if not web:
                    continue
                uri = getattr(web, "uri", None) or ""
                title = getattr(web, "title", None) or ""
                if uri:
                    raw_sources.append((title, uri))

            if resolve_urls and raw_sources:
                with ThreadPoolExecutor(max_workers=min(8, len(raw_sources))) as executor:
                    resolved_uris = list(
                        executor.map(lambda item: resolve_redirect_url(item[1]), raw_sources)
                    )
            else:
                resolved_uris = [uri for _, uri in raw_sources]

            sources: list[dict[str, str]] = []
            seen_urls: set[str] = set()
            for (title, _), resolved in zip(raw_sources, resolved_uris):
                if resolved not in seen_urls:
                    seen_urls.add(resolved)
                    sources.append({"title": title, "url": resolved})
            web_queries = list(getattr(gm, "web_search_queries", None) or [])
            return {
                "text": text,
                "sources": sources,
                "search_queries": web_queries,
            }

        return self._run_with_rotation(f"grounded_search({model})", _call)

    def transcribe_audio_chunk(
        self,
        chunk_path: Path,
        language_codes: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Transcribe an audio chunk using GEMINI_TRANSCRIPTION_MODEL via /v1beta/interactions."""
        model = self.model_for("TRANSCRIPTION")
        langs = language_codes or ["zh-CN"]
        timeout_s = max(120.0, self._timeout_ms / 1000.0)

        def _call(key: str, client: genai.Client) -> list[dict[str, Any]]:
            uploaded = client.files.upload(
                file=chunk_path, config={"mime_type": "audio/mpeg"}
            )
            try:
                deadline = time.monotonic() + 300
                while uploaded.state and uploaded.state.name == "PROCESSING":
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"File processing timed out for {chunk_path.name}")
                    time.sleep(2)
                    uploaded = client.files.get(name=uploaded.name)
                if uploaded.state and uploaded.state.name == "FAILED":
                    raise ValueError(f"Gemini could not process audio chunk {chunk_path.name}")

                resp = httpx.post(
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
                    headers={"x-goog-api-key": key},
                    json={
                        "model": model,
                        "store": False,
                        "input": [
                            {
                                "type": "audio",
                                "uri": uploaded.uri,
                                "mime_type": uploaded.mime_type,
                            }
                        ],
                        "generation_config": {
                            "transcription_config": {
                                "language_codes": langs,
                                "mode": {
                                    "type": "verbatim",
                                    "diarization_mode": "speaker",
                                    "timestamp_granularities": ["word"],
                                },
                            }
                        },
                    },
                    timeout=timeout_s,
                )
                if resp.is_error:
                    try:
                        details = resp.json()
                    except ValueError:
                        details = {"error": {"message": resp.reason_phrase}}
                    raise APIError(resp.status_code, details, response=resp)
                return _parse_diarized_transcription(resp.json())
            finally:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    logger.warning("Failed to delete uploaded Gemini file %s", uploaded.name)

        return self._run_with_rotation(f"transcribe_audio_chunk({chunk_path.name})", _call)

    def verify_speaker_gender_from_audio(
        self,
        audio_path: Path,
        speaker_name: str,
    ) -> dict[str, str]:
        """Inspect the first 25s of a host-introduced audio file to verify speaker gender/pronoun."""
        model = self.model_for("MULTIMODAL")
        with tempfile.TemporaryDirectory(prefix="cgn-voice-") as tmpdir:
            clip_path = Path(tmpdir) / "intro25s.mp3"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", "0", "-t", "25", "-i", str(audio_path),
                    "-ac", "1", "-ar", "16000", str(clip_path),
                ],
                check=True,
            )
            clip_bytes = clip_path.read_bytes()

        schema = {
            "type": "OBJECT",
            "properties": {
                "speaker_introduced": {"type": "BOOLEAN"},
                "gender": {"type": "STRING", "enum": ["male", "female", "uncertain"]},
                "pronoun": {"type": "STRING", "enum": ["他", "她", "unknown"]},
                "evidence_note": {"type": "STRING"},
            },
            "required": ["speaker_introduced", "gender", "pronoun", "evidence_note"],
        }
        prompt = (
            f"Listen to this 25-second podcast opening clip. If the speaker introducing themselves as "
            f"'{speaker_name}' (or the primary host speaking in first person) appears in this clip, "
            f"determine whether that speaker has an adult male voice ('他') or female voice ('她'). "
            f"If '{speaker_name}' does not speak in the opening 25 seconds, set speaker_introduced=false and pronoun='unknown'."
        )

        def _call(_key: str, client: genai.Client) -> dict[str, str]:
            resp = client.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=clip_bytes, mime_type="audio/mpeg"),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                    response_schema=schema,
                ),
            )
            return json.loads(resp.text or "{}")

        return self._run_with_rotation(f"verify_speaker_gender({speaker_name})", _call)
