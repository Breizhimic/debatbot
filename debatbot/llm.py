"""Client asynchrone minimal pour l'API HTTP d'Ollama (/api/chat)."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

TokenCallback = Callable[[str], Awaitable[None]]

_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


class LLMError(RuntimeError):
    pass


@dataclass
class ChatResult:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0
    truncated: bool = False          # génération coupée par num_predict
    raw: dict = field(default_factory=dict)

    @property
    def stats(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "seconds": round(self.seconds, 1),
            "tok_per_s": round(self.completion_tokens / self.seconds, 1) if self.seconds else 0,
            "truncated": self.truncated,
        }


class OllamaClient:
    def __init__(self, llm_cfg: dict):
        self.cfg = llm_cfg
        self.host = llm_cfg.get("host", "http://localhost:11434").rstrip("/")
        self.num_ctx = int(llm_cfg.get("num_ctx", 8192))
        self.keep_alive = llm_cfg.get("keep_alive", "30m")
        self._http = httpx.AsyncClient(base_url=self.host, timeout=httpx.Timeout(900, connect=10))
        self._capabilities: dict[str, set[str]] = {}

    async def close(self) -> None:
        await self._http.aclose()

    # ── Santé / introspection ────────────────────────────────────────────────
    async def health(self, models: list[str]) -> dict:
        try:
            r = await self._http.get("/api/tags")
            r.raise_for_status()
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Ollama injoignable sur {self.host} ({exc.__class__.__name__})"}
        installed = {m["name"] for m in r.json().get("models", [])}
        missing = [m for m in models if m not in installed and f"{m}:latest" not in installed]
        if missing:
            return {"ok": False, "error": f"Modèle(s) absent(s) : {', '.join(missing)} — lancer `ollama pull {missing[0]}`"}
        # Autres modèles chargés par d'autres applications : ils se disputent la VRAM avec le débat.
        others: list[str] = []
        try:
            ps = await self._http.get("/api/ps")
            wanted = set(models) | {f"{m}:latest" for m in models}
            others = [m["name"] for m in ps.json().get("models", []) if m["name"] not in wanted]
        except (httpx.HTTPError, ValueError):
            pass
        warning = (f"Autre(s) modèle(s) chargé(s) dans Ollama par une autre application : {', '.join(others)}. "
                   "S'ils sont sollicités pendant le débat, Ollama devra alterner les chargements en VRAM "
                   "(ralentissements importants).") if others else None
        return {"ok": True, "models": sorted(installed), "warning": warning}

    async def _supports_thinking(self, model: str) -> bool:
        if model not in self._capabilities:
            try:
                r = await self._http.post("/api/show", json={"model": model})
                r.raise_for_status()
                self._capabilities[model] = set(r.json().get("capabilities") or [])
            except httpx.HTTPError:
                self._capabilities[model] = set()
        return "thinking" in self._capabilities[model]

    # ── Appels ───────────────────────────────────────────────────────────────
    async def _payload(self, model, messages, temperature, max_tokens, think, stream, fmt=None) -> dict:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": self.num_ctx,
                "temperature": temperature,
                "num_predict": max_tokens,
                "top_p": 0.9,
                "repeat_penalty": 1.05,
            },
        }
        if await self._supports_thinking(model):
            payload["think"] = bool(think)
        if fmt is not None:
            payload["format"] = fmt
        return payload

    async def chat(
        self,
        messages: list[dict],
        *,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 700,
        think: bool = False,
        on_token: TokenCallback | None = None,
    ) -> ChatResult:
        """Génération en streaming ; `on_token` reçoit chaque fragment de texte visible."""
        payload = await self._payload(model, messages, temperature, max_tokens, think, stream=True)
        started = time.perf_counter()
        parts: list[str] = []
        final: dict = {}
        in_think_tag = False
        try:
            async with self._http.stream("POST", "/api/chat", json=payload) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    raise LLMError(f"Ollama HTTP {resp.status_code} : {body[:300]}")
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if "error" in chunk:
                        raise LLMError(chunk["error"])
                    piece = (chunk.get("message") or {}).get("content") or ""
                    if piece:
                        # Certains modèles émettent encore <think>…</think> dans le contenu.
                        if "<think>" in piece:
                            in_think_tag = True
                        if not in_think_tag:
                            parts.append(piece)
                            if on_token:
                                await on_token(piece)
                        if "</think>" in piece:
                            in_think_tag = False
                    if chunk.get("done"):
                        final = chunk
        except httpx.HTTPError as exc:
            raise LLMError(f"Erreur de communication avec Ollama : {exc}") from exc
        text = _THINK_RE.sub("", "".join(parts)).strip()
        return ChatResult(
            text=text,
            prompt_tokens=final.get("prompt_eval_count", 0),
            completion_tokens=final.get("eval_count", 0),
            seconds=time.perf_counter() - started,
            truncated=final.get("done_reason") == "length",
            raw={k: v for k, v in final.items() if k != "message"},
        )

    async def _complete(self, payload: dict) -> ChatResult:
        started = time.perf_counter()
        try:
            r = await self._http.post("/api/chat", json=payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"Erreur de communication avec Ollama : {exc}") from exc
        if r.status_code != 200:
            raise LLMError(f"Ollama HTTP {r.status_code} : {r.text[:300]}")
        data = r.json()
        return ChatResult(
            text=_THINK_RE.sub("", (data.get("message") or {}).get("content") or "").strip(),
            prompt_tokens=data.get("prompt_eval_count", 0),
            completion_tokens=data.get("eval_count", 0),
            seconds=time.perf_counter() - started,
            truncated=data.get("done_reason") == "length",
            raw={k: v for k, v in data.items() if k != "message"},
        )

    async def chat_json(
        self,
        messages: list[dict],
        schema: dict,
        *,
        model: str,
        temperature: float = 0.1,
        max_tokens: int = 400,
    ) -> tuple[dict, ChatResult]:
        """Sortie JSON structurée.

        1er essai : JSON « libre » (schéma donné dans le prompt, sortie validée ici). Nettement plus rapide que
        la génération contrainte par grammaire d'Ollama, et fiable avec Qwen3.
        Repli : si le JSON est invalide ou incomplet, 2e essai avec `format=schema` (garanti conforme).
        """
        instruction = ("\n\nRéponds UNIQUEMENT par un objet JSON valide conforme à ce schéma, sans aucun texte autour :\n"
                       + json.dumps(schema, ensure_ascii=False))
        free = [*messages[:-1], {"role": messages[-1]["role"], "content": messages[-1]["content"] + instruction}]
        result = await self._complete(await self._payload(model, free, temperature, max_tokens, False, stream=False))
        data = _parse_json_object(result.text, schema)
        if data is not None:
            return data, result
        payload = await self._payload(model, messages, temperature, max_tokens, False, stream=False, fmt=schema)
        result = await self._complete(payload)
        data = _parse_json_object(result.text, schema)
        if data is None:
            raise LLMError(f"JSON invalide renvoyé par le modèle : {result.text[:200]}")
        return data, result


def _parse_json_object(text: str, schema: dict) -> dict | None:
    """Extrait le premier objet JSON du texte et vérifie la présence des clés obligatoires du schéma."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if _conforms(data, schema) else None


def _conforms(value, schema: dict) -> bool:
    """Validation légère : types objet/tableau/texte/nombre et clés obligatoires, récursivement."""
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict) or any(k not in value for k in schema.get("required", [])):
            return False
        props = schema.get("properties", {})
        return all(_conforms(value[k], props[k]) for k in value if k in props)
    if kind == "array":
        return isinstance(value, list) and all(_conforms(v, schema.get("items", {})) for v in value)
    if kind == "string":
        return isinstance(value, str) and ("enum" not in schema or value in schema["enum"])
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    return True
