"""Serveur web local : API REST + flux d'événements SSE + interface statique."""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import ROOT, DebateSettings, load_config
from .export import render_html, render_markdown, slugify
from .orchestrator import CommandError, DebateManager

CFG = load_config(os.environ.get("DEBATBOT_CONFIG"))
manager = DebateManager(CFG)


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await manager.close()


EXPORT_DIR = Path(CFG.get("output", {}).get("export_dir", "exports"))
EXPORT_DIR = EXPORT_DIR if EXPORT_DIR.is_absolute() else ROOT / EXPORT_DIR
EXPORT_DIR.mkdir(parents=True, exist_ok=True)
EXAMPLES_DIR = ROOT / "examples"
EXAMPLES_DIR.mkdir(exist_ok=True)

app = FastAPI(title="DebatBot", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.mount("/exports", StaticFiles(directory=EXPORT_DIR), name="exports")      # archives consultables (lecture seule)
app.mount("/examples", StaticFiles(directory=EXAMPLES_DIR), name="examples")

NO_CACHE_PATHS = ("/", "/sw.js", "/manifest.webmanifest")


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    """Toujours revalider l'interface : évite un app.js périmé après une mise à jour."""
    response = await call_next(request)
    if request.url.path in NO_CACHE_PATHS or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# ── PWA : manifest et service worker servis à la racine (portée « / ») ─────────
@app.get("/manifest.webmanifest", include_in_schema=False)
async def manifest():
    return FileResponse(ROOT / "static" / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    return FileResponse(ROOT / "static" / "sw.js", media_type="application/javascript")


def _archive_entry(path: Path, base: str) -> dict:
    head = path.read_text(encoding="utf-8", errors="replace")[:4000]
    match = re.search(r"<title>(?:Débat — )?(.*?)</title>", head, flags=re.DOTALL)
    md = path.with_suffix(".md")
    return {
        "title": (match.group(1).strip() if match else path.stem),
        "html": f"/{base}/{path.name}",
        "markdown": f"/{base}/{md.name}" if md.exists() else None,
        "date": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="minutes"),
        "example": base == "examples",
    }


@app.get("/api/archives")
async def archives(limit: int = 30):
    """Débats exportés (survivent aux redémarrages du serveur), plus les exemples."""
    files = [(p, "exports") for p in EXPORT_DIR.glob("*.html")] + [(p, "examples") for p in EXAMPLES_DIR.glob("*.html")]
    files.sort(key=lambda item: item[0].stat().st_mtime, reverse=True)
    return [_archive_entry(p, base) for p, base in files[:limit]]


class CreateDebate(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    rounds: int | None = Field(default=None, ge=1, le=12)
    tone: str | None = None
    tone_a: str | None = None
    tone_b: str | None = None
    mode: Literal["auto", "step"] | None = None
    checkpoint_every: int | None = Field(default=None, ge=0, le=12)
    closing_statements: bool | None = None
    verdict: bool | None = None
    review_positions: bool | None = None


class Command(BaseModel):
    action: str
    text: str | None = None
    target: str | None = None
    mode: str | None = None
    enabled: bool | None = None


def _debate_or_404(debate_id: str):
    debate = manager.get(debate_id)
    if not debate:
        raise HTTPException(404, "Débat introuvable (le serveur a peut-être redémarré).")
    return debate


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/config")
async def get_config():
    defaults = DebateSettings.from_config(CFG, "").to_dict()
    return {
        "defaults": defaults,
        "tones": CFG.get("tones", {}),
        "model": CFG["llm"]["model"],
        "arbiter_model": CFG["llm"].get("arbiter_model") or CFG["llm"]["model"],
        "num_ctx": CFG["llm"].get("num_ctx", 8192),
    }


@app.get("/api/health")
async def health():
    models = {CFG["llm"]["model"], CFG["llm"].get("arbiter_model") or CFG["llm"]["model"]}
    return await manager.client.health(sorted(models))


@app.get("/api/debates")
async def list_debates():
    return [
        {"id": d.id, "topic": d.s.topic, "phase": d.phase, "phase_label": d.status()["phase_label"],
         "running": d.running, "round": d.round, "rounds": d.s.rounds,
         "created_at": d.created_at.isoformat(timespec="seconds")}
        for d in sorted(manager.debates.values(), key=lambda d: d.created_at, reverse=True)
    ]


@app.post("/api/debates")
async def create_debate(body: CreateDebate):
    overrides = body.model_dump(exclude={"topic"}, exclude_none=True)
    # "" venant d'un <select> = pas de surcharge de ton pour ce camp
    for key in ("tone_a", "tone_b"):
        if overrides.get(key) == "":
            overrides.pop(key)
    try:
        settings = DebateSettings.from_config(CFG, body.topic.strip(), **overrides)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    debate = manager.create(settings)
    return {"id": debate.id}


@app.get("/api/debates/{debate_id}")
async def get_debate(debate_id: str):
    return _debate_or_404(debate_id).snapshot()


@app.get("/api/debates/{debate_id}/events")
async def events(debate_id: str, request: Request):
    debate = _debate_or_404(debate_id)

    async def stream():
        queue = debate.subscribe()
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            debate.unsubscribe(queue)

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


@app.post("/api/debates/{debate_id}/command")
async def command(debate_id: str, body: Command):
    debate = _debate_or_404(debate_id)
    try:
        return debate.command(**body.model_dump(exclude_none=True))
    except CommandError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/debates/{debate_id}/export/{fmt}")
async def export(debate_id: str, fmt: Literal["markdown", "html"], download: bool = False):
    debate = _debate_or_404(debate_id)
    if not debate.positions:
        raise HTTPException(409, "Rien à exporter : les positions ne sont pas encore générées.")
    filename = f"{debate.created_at:%Y%m%d-%H%M}_{slugify(debate.s.topic)}"
    if fmt == "markdown":
        return PlainTextResponse(
            render_markdown(debate), media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}.md"'},
        )
    headers = {"Content-Disposition": f'attachment; filename="{filename}.html"'} if download else {}
    return HTMLResponse(render_html(debate), headers=headers)
