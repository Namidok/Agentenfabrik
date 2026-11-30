"""Local web server: lists agents from specs/ and chats with them over a websocket.

It only listens on 127.0.0.1. Agents can read and write files, visit allowed websites and
run code, so the server also refuses any request whose Host or Origin is not this very page.
That blocks other websites you have open from talking to your agents."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
import yaml
from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from factory import attachments
from factory.interviewer import SpecBuildError, build_spec, capability_notes, draft_to_spec, permission_warnings, save_spec
from factory.llm import ProviderError, is_loaded, loaded_models, make_provider, prefill, warm
from factory.runtime import AgentSession
from factory.schema import MAX_TOOLS, TOOL_REQUIRES, AgentSpec, ModelConfig, load_spec
from factory.scheduler import Cancelled, ModelScheduler
from factory.settings import apply_options, load_settings, memory_warnings, model_for
from factory.tools import IMPLEMENTED, ToolContext

ROOT = Path(__file__).resolve().parent.parent
SPECS_DIR = ROOT / "specs"
STATIC_DIR = ROOT / "static"
OLLAMA_HOST = "http://localhost:11434"
MAX_MESSAGE_CHARS = 8000
SLUG = re.compile(r"[a-z][a-z0-9-]{2,40}")

# settings.yaml: the default model and how many agents may think at once (see factory/settings.py)
SETTINGS, SETTINGS_ERROR = load_settings(ROOT / "settings.yaml")

# A small computer runs few model calls at a time (max_parallel), all on one model; other agents wait in line.
SCHEDULER = ModelScheduler(SETTINGS.max_parallel)


def warm_up(configs: list[ModelConfig]) -> None:
    """Load models in the background so the first message is not a cold start (one model on 16 GB)."""
    def run() -> None:
        for cfg in configs:
            warm(cfg, SETTINGS.keep_alive, OLLAMA_HOST)
    threading.Thread(target=run, daemon=True).start()


def _startup_warm() -> None:
    """At server start: the default model, with the context size most agents on it use."""
    sizes = [model_for(s.model, SETTINGS)[0].num_ctx for s in load_all()[0] if model_for(s.model, SETTINGS)[0].name == SETTINGS.default_model]
    warm_up([ModelConfig(name=SETTINGS.default_model, num_ctx=max(set(sizes), key=sizes.count) if sizes else 8192)])



def model_key(cfg: ModelConfig) -> str:
    """What Ollama must have loaded: another name or context size means unloading and reloading."""
    return f"{cfg.name}@{cfg.num_ctx}"

app = FastAPI(title="AgentFactory", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")
app.router.on_startup.append(_startup_warm)  # load the model while the page opens


@app.middleware("http")
async def no_cache(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# ---------- reading specs ----------


def _short_error(e: ValidationError) -> str:
    parts = []
    for err in e.errors()[:3]:
        where = ".".join(str(x) for x in err["loc"]) or "spec"
        parts.append(f"{where}: {err['msg']}")
    return "; ".join(parts)


def load_all() -> tuple[list[AgentSpec], list[dict[str, str]]]:
    """Every valid spec in specs/, plus a list of files that could not be loaded."""
    specs: list[AgentSpec] = []
    problems: list[dict[str, str]] = []
    seen: set[str] = set()
    if not SPECS_DIR.is_dir():
        return specs, problems
    for path in sorted(SPECS_DIR.glob("*.yaml")):
        try:
            spec = load_spec(path)
        except ValidationError as e:
            problems.append({"file": path.name, "error": _short_error(e)})
            continue
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
            problems.append({"file": path.name, "error": f"Could not read the file ({type(e).__name__})."})
            continue
        if spec.name in seen:
            problems.append({"file": path.name, "error": f"Another file already defines an agent called '{spec.name}'."})
            continue
        seen.add(spec.name)
        specs.append(spec)
    return specs, problems


def find_spec(name: str) -> AgentSpec:
    if SLUG.fullmatch(name):
        for spec in load_all()[0]:
            if spec.name == name:
                return spec
    raise HTTPException(status_code=404, detail=f"No agent called '{name}'.")


def ollama_models() -> list[str] | None:
    """Names of the installed models, or None when Ollama is not reachable."""
    try:
        r = httpx.get(f"{OLLAMA_HOST}/api/tags", timeout=1.5)
        r.raise_for_status()
        return [str(m.get("name", "")) for m in r.json().get("models", [])]
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


def _has_model(models: list[str] | None, wanted: str) -> bool | None:
    if models is None:
        return None
    if ":" not in wanted:
        wanted += ":latest"
    return wanted in models


def spec_files() -> dict[str, Path]:
    """Which file defines each agent (the first valid file wins, as in load_all)."""
    found: dict[str, Path] = {}
    if SPECS_DIR.is_dir():
        for path in sorted(SPECS_DIR.glob("*.yaml")):
            try:
                spec = load_spec(path)
            except (ValidationError, OSError, UnicodeDecodeError, yaml.YAMLError):
                continue
            found.setdefault(spec.name, path)
    return found


def _cards_file(spec: AgentSpec) -> Path:
    return ROOT / "data" / spec.name / "cards.db"  # where factory/srs.py keeps an agent's flashcards


def summarize(spec: AgentSpec, models: list[str] | None, file: Path | None = None) -> dict[str, Any]:
    missing = [t for t in spec.tools if t not in IMPLEMENTED]
    model, source = model_for(spec.model, SETTINGS)
    return {
        "name": spec.name,
        "goal": spec.goal,
        "mode": spec.mode,
        "model": model.name,
        "model_source": source,  # "spec": named in the agent's file, "default": from settings.yaml
        "model_installed": _has_model(models, model.name),
        "tools": spec.tools,
        "missing_tools": missing,
        "runnable": not missing,
        "permissions": spec.permissions.model_dump(),
        "limits": spec.limits.model_dump(),
        "memory": spec.memory.model_dump(),
        "warnings": permission_warnings(spec, ROOT),
        "has_notes": ToolContext(spec, ROOT).notes_file.is_file(),
        "has_cards": _cards_file(spec).is_file(),
        "file": file.name if file else "",
        "display_name": spec.appearance.display_name or "",
        "color": spec.appearance.color or "",
        "hair": spec.appearance.hair or "",
    }


# ---------- http routes ----------


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/config")
def api_config() -> dict[str, Any]:
    models = ollama_models()
    contexts: dict[str, int] = {}
    for spec in load_all()[0]:
        cfg = model_for(spec.model, SETTINGS)[0]
        contexts[cfg.name] = max(contexts.get(cfg.name, 0), cfg.num_ctx)
    return {"ollama_host": OLLAMA_HOST, "ollama_up": models is not None, "models": models or [],
            "max_parallel": SETTINGS.max_parallel, "default_model": SETTINGS.default_model, "settings_error": SETTINGS_ERROR,
            "warnings": memory_warnings(SETTINGS, contexts)}


@app.get("/api/agents")
def api_agents() -> dict[str, Any]:
    specs, problems = load_all()
    models = ollama_models()
    files = spec_files()
    return {"agents": [summarize(s, models, files.get(s.name)) for s in specs], "problems": problems}


@app.get("/api/agents/{name}/notes")
def api_notes(name: str) -> dict[str, str]:
    spec = find_spec(name)
    f = ToolContext(spec, ROOT).notes_file
    text = f.read_text(encoding="utf-8", errors="replace") if f.is_file() else ""
    return {"name": spec.name, "notes": text}


@app.get("/api/agents/{name}/cards")
def api_cards(name: str) -> dict[str, Any]:
    """The agent's flashcards, read-only."""
    spec = find_spec(name)
    if not spec.memory.srs:
        raise HTTPException(status_code=404, detail=f"{spec.name} does not keep flashcards.")
    from factory import srs
    try:
        return {"name": spec.name, **srs.list_cards(ToolContext(spec, ROOT))}
    except sqlite3.Error as e:
        raise HTTPException(status_code=500, detail=f"Could not read the card box ({type(e).__name__}).") from e


@app.get("/api/agents/{name}/file")
def api_agent_file(name: str) -> dict[str, str]:
    """The agent's own spec file, for the read-only staff file page."""
    spec = find_spec(name)
    path = spec_files().get(spec.name)
    if path is None:
        raise HTTPException(status_code=404, detail=f"No agent called '{name}'.")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=500, detail=f"Could not read the file ({type(e).__name__}).") from e
    return {"name": spec.name, "file": path.name, "path": f"specs/{path.name}", "yaml": text[:20000],
            "system_prompt": spec.system_prompt}


# ---------- removing an agent ----------
#
# The spec file is moved to the Trash (recycle bin), never deleted, so it can be put back.


def move_to_trash(path: Path) -> None:
    """Moves a file to the Trash so it can be restored from there."""
    try:
        from send2trash import send2trash
    except ImportError as e:
        raise HTTPException(status_code=501, detail="Trash support is not installed. Run: pip install send2trash") from e
    send2trash(str(path))


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True  # not a browser page
    return urlparse(origin).netloc.lower() == (request.headers.get("host") or "").lower()


@app.delete("/api/agents/{name}")
def api_remove_agent(name: str, request: Request, notes: bool = False) -> dict[str, Any]:
    if request.headers.get("x-agentfactory") != "1" or not _same_origin(request):
        raise HTTPException(status_code=403, detail="This request did not come from the AgentFactory page.")
    spec = find_spec(name)
    path = spec_files().get(spec.name)
    if path is None:
        raise HTTPException(status_code=404, detail=f"No agent called '{name}'.")
    try:
        move_to_trash(path)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not move the file to the Trash ({type(e).__name__}).") from e
    result: dict[str, Any] = {"removed": spec.name, "file": path.name, "notes_moved": False}
    notes_file = ToolContext(spec, ROOT).notes_file
    if notes and notes_file.is_file():
        try:
            move_to_trash(notes_file)
            result["notes_moved"] = True
        except Exception as e:  # the agent is already gone; say that the notes stayed
            result["notes_error"] = f"The notes could not be moved ({type(e).__name__})."
    # "notes" asks for the agent's whole memory: its flashcards go with its notes.
    cards_file = _cards_file(spec)
    result["cards_moved"] = False
    if notes and cards_file.is_file():
        try:
            move_to_trash(cards_file)
            result["cards_moved"] = True
        except Exception as e:
            result["cards_error"] = f"The flashcards could not be moved ({type(e).__name__})."
    try:
        notes_file.parent.rmdir()  # only when nothing is left in it; kept notes or cards keep the folder
    except OSError:
        pass
    return result


# ---------- hiring a new agent ----------
#
# The page sends a plain form. The server turns it into an AgentSpec with the same validation the
# terminal interviewer uses, shows a preview, and only writes the file when the user approves.
# "Draft" asks the local model to fill the form in from a free-text description.

HEX_COLOUR = re.compile(r"#[0-9a-fA-F]{6}")
DEFAULT_PROMPT = (
    "You are a helpful assistant. Your job: {goal} "
    "Use only the tools you have been given. If you are not sure about something, say so instead of guessing."
)
HIRE_LOCK = threading.Lock()  # two hires with the same name must not both succeed


class HireForm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field("", max_length=60)
    display_name: str = Field("", max_length=30)
    goal: str = Field("", max_length=600)
    system_prompt: str = Field("", max_length=4000)
    mode: Literal["task", "conversational"] = "conversational"
    tools: list[str] = Field(default_factory=list, max_length=20)
    fs_read: list[str] = Field(default_factory=list)
    fs_write: list[str] = Field(default_factory=list)
    network: list[str] = Field(default_factory=list)
    allow_overwrite: bool = False
    color: str | None = None
    hair: str | None = None

    @field_validator("fs_read", "fs_write", "network")
    @classmethod
    def _tidy(cls, v: list[str]) -> list[str]:
        out = [item.strip() for item in v if item.strip()]
        if len(out) > 10:
            raise ValueError("at most 10 entries")
        if any(len(item) > 200 for item in out):
            raise ValueError("entries must be shorter than 200 characters")
        return out

    @field_validator("color", "hair")
    @classmethod
    def _hex(cls, v: str | None) -> str | None:
        if v in (None, ""):
            return None
        if not HEX_COLOUR.fullmatch(v):
            raise ValueError("colours must look like #8c7cf6")
        return v


def _form_errors(err: ValidationError) -> JSONResponse:
    errors = []
    for e in err.errors():
        loc = [str(x) for x in e["loc"]]
        if loc and loc[0] == "permissions" and len(loc) > 1:
            loc = loc[1:]
        if loc and loc[0] == "appearance" and len(loc) > 1:
            loc = loc[1:]
        errors.append({"field": loc[0] if loc else "", "message": e["msg"].removeprefix("Value error, ")})
    message = errors[0]["message"] if errors else "The form is not valid."
    return JSONResponse(status_code=422, content={"detail": message, "errors": errors})


class FormInvalid(Exception):
    def __init__(self, response: JSONResponse) -> None:
        self.response = response


@app.exception_handler(FormInvalid)
async def _form_invalid(request: Request, exc: FormInvalid) -> JSONResponse:
    return exc.response


def _require_page(request: Request) -> None:
    if request.headers.get("x-agentfactory") != "1" or not _same_origin(request):
        raise HTTPException(status_code=403, detail="This request did not come from the AgentFactory page.")


def _parse_form(body: dict[str, Any]) -> HireForm:
    try:
        return HireForm.model_validate(body)
    except ValidationError as e:
        raise FormInvalid(_form_errors(e)) from e


def _spec_from_form(form: HireForm) -> AgentSpec:
    unavailable = [t for t in form.tools if t not in IMPLEMENTED]
    if unavailable:
        raise FormInvalid(JSONResponse(status_code=422, content={
            "detail": f"The tool {unavailable[0]} does not exist yet.",
            "errors": [{"field": "tools", "message": f"The tool {unavailable[0]} does not exist yet."}]}))
    # Least privilege: a folder or website only counts when a tool that needs it is switched on.
    needs = {TOOL_REQUIRES.get(t) for t in form.tools}
    goal = form.goal.strip()
    draft = {
        "name": form.name.strip(),
        "goal": goal,
        "system_prompt": form.system_prompt.strip() or DEFAULT_PROMPT.format(goal=goal),
        "mode": form.mode,
        "tools": form.tools,
        "fs_read": form.fs_read if "fs_read" in needs else [],
        "fs_write": form.fs_write if "fs_write" in needs else [],
        "network": form.network if "network" in needs else [],
        "trigger_type": "manual",
    }
    try:
        data = draft_to_spec(draft).model_dump(mode="json")
        data["permissions"]["allow_overwrite"] = bool(form.allow_overwrite and draft["fs_write"])
        data["appearance"] = {"display_name": form.display_name.strip() or None, "color": form.color, "hair": form.hair}
        return AgentSpec.model_validate(data)
    except ValidationError as e:
        raise FormInvalid(_form_errors(e)) from e


def _form_notes(form: HireForm, spec: AgentSpec) -> list[str]:
    notes = capability_notes([{"role": "user", "content": f"{form.goal} {form.system_prompt}"}], spec)
    for raw in spec.permissions.fs_read + spec.permissions.fs_write:
        path = Path(raw).expanduser()
        if not (path if path.is_absolute() else ROOT / path).exists():
            notes.append(f"The folder '{raw}' does not exist yet. The agent will find nothing there until you create it.")
    # Removing an agent keeps its memory unless asked, so a new agent with an old name would inherit it.
    memory = [("notes.md", "saved notes", spec.memory.notes), ("cards.db", "flashcards", spec.memory.srs)]
    for file, what, used in memory:
        if used and (ROOT / "data" / spec.name / file).is_file():
            notes.append(f"An earlier agent called '{spec.name}' left {what} in data/{spec.name}/{file}. "
                         f"This agent will use them as its own. Move that file to the Trash first if it should start fresh.")
    return notes


def _agent_exists(name: str) -> bool:
    return (SPECS_DIR / f"{name}.yaml").exists() or name in spec_files() or any(s.name == name for s in load_all()[0])


@app.get("/api/hire/options")
def api_hire_options() -> dict[str, Any]:
    tools = [{"id": t.id, "description": t.description, "needs": TOOL_REQUIRES.get(t.id, "")} for t in IMPLEMENTED.values()]
    return {"tools": sorted(tools, key=lambda t: t["id"]), "max_tools": MAX_TOOLS}


@app.post("/api/hire/preview")
def api_hire_preview(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_page(request)
    form = _parse_form(body)
    spec = _spec_from_form(form)
    return {
        "name": spec.name,
        "file": f"{spec.name}.yaml",
        "yaml": yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False, allow_unicode=True),
        "warnings": permission_warnings(spec, ROOT),
        "notes": _form_notes(form, spec),
        "exists": _agent_exists(spec.name),
    }


@app.post("/api/hire")
def api_hire(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_page(request)
    spec = _spec_from_form(_parse_form(body))
    with HIRE_LOCK:
        if _agent_exists(spec.name):
            raise HTTPException(status_code=409, detail=f"An agent called '{spec.name}' already exists. Choose another name.")
        try:
            path = save_spec(spec, SPECS_DIR)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"Could not save the agent file ({type(e).__name__}).") from e
    warm_up([model_for(spec.model, SETTINGS)[0]])  # its first message should not wait for a model load
    return summarize(spec, ollama_models(), path)


def _form_from_spec(spec: AgentSpec) -> dict[str, Any]:
    return {
        "name": spec.name, "display_name": "", "goal": spec.goal, "system_prompt": spec.system_prompt,
        "mode": spec.mode, "tools": [t for t in spec.tools if t in IMPLEMENTED],
        "fs_read": spec.permissions.fs_read, "fs_write": spec.permissions.fs_write,
        "network": spec.permissions.network, "allow_overwrite": spec.permissions.allow_overwrite,
    }


@app.post("/api/hire/draft")
async def api_hire_draft(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _require_page(request)
    description = str(body.get("description", "")).strip()
    if len(description) < 10:
        raise HTTPException(status_code=422, detail="Describe in a sentence or two what the agent should do.")
    if len(description) > 2000:
        raise HTTPException(status_code=422, detail="That description is too long (limit 2000 characters).")
    transcript = [{"role": "user", "content": description}]
    draft_model = ModelConfig(name=SETTINGS.default_model)
    async with SCHEDULER.slot(model_key(draft_model)):
        try:
            provider = make_provider(draft_model)
            spec = await asyncio.to_thread(build_spec, provider, transcript)
        except ProviderError as e:
            raise HTTPException(status_code=503, detail=f"The model is not available: {e}") from e
        except SpecBuildError as e:
            raise HTTPException(status_code=422, detail=f"Nova could not turn that into a valid agent. {e}") from e
        except Exception as e:  # keep the server alive whatever the model does
            raise HTTPException(status_code=500, detail=f"Something went wrong while drafting ({type(e).__name__}).") from e
    return {"fields": _form_from_spec(spec), "notes": capability_notes(transcript, spec)}


# ---------- the job search run (scripts/jobs/pipeline.py) ----------
#
# The Job Desk panel starts a run, follows it through data/jobs/run_status.json, sends the user's OK for the
# documents, and opens the finished PDFs. The run itself is a separate process, so it survives a closed page.

JOBS_DIR = ROOT / "scripts" / "jobs"
JOB_STATUS = ROOT / "data" / "jobs" / "run_status.json"
JOB_LOCK = ROOT / "data" / "jobs" / "pipeline.lock"
JOB_OUTPUT = ROOT / "output"
JOB_ID = re.compile(r"^[a-z]{2,4}-[A-Za-z0-9_-]{1,40}$")
JOB_FILE_TYPES = {".pdf": "application/pdf", ".md": "text/plain; charset=utf-8"}


def _job_run_alive() -> bool:
    try:
        pid = int(JOB_LOCK.read_text().strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _start_job_run(arguments: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run([sys.executable, "-E", "-s", str(JOBS_DIR / "run_now.py")], input=json.dumps(arguments),
                          capture_output=True, text=True, timeout=30, cwd=JOBS_DIR)
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        out = {"ok": False, "error": (proc.stderr.strip().splitlines() or ["no output"])[-1][:300]}
    if not out.get("ok"):
        raise HTTPException(status_code=409, detail=out.get("error") or "The run did not start.")
    return out


@app.get("/api/jobs/run")
def api_job_run() -> dict[str, Any]:
    try:
        status = json.loads(JOB_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        status = {"state": "idle"}
    if status.get("state") == "running" and not _job_run_alive():
        status.update(state="failed", detail="The run stopped without finishing. The log is data/jobs/pipeline.log.")
    return status


@app.post("/api/jobs/run")
def api_job_start(request: Request) -> dict[str, Any]:
    _require_page(request)
    return _start_job_run({})


@app.post("/api/jobs/choose")
def api_job_choose(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """The user's answer to "make CVs?": approve gets documents, decline is never offered again."""
    _require_page(request)
    picked = {key: body.get(key) or [] for key in ("approve", "decline")}
    for ids in picked.values():
        if not isinstance(ids, list) or len(ids) > 100 or not all(isinstance(i, str) and JOB_ID.match(i) for i in ids):
            raise HTTPException(status_code=422, detail="approve and decline must be lists of job IDs like li-123.")
    if not picked["approve"] and not picked["decline"]:
        raise HTTPException(status_code=422, detail="Pick at least one job.")
    return _start_job_run(picked)


# Every few hours while the app is open (data/jobs/schedule.json, set by Job Desk through scripts/jobs/schedule.py).
# Not a macOS LaunchAgent: background jobs started by macOS may not read ~/Downloads, where the project lives.
JOB_SCHEDULE = ROOT / "data" / "jobs" / "schedule.json"


def _schedule_every() -> int | None:
    try:
        every = int(json.loads(JOB_SCHEDULE.read_text(encoding="utf-8"))["every_hours"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return every if every in (1, 2, 3, 4, 6, 8, 12, 24) else None


def next_slot(now: datetime, every: int) -> datetime:
    """The next of the fixed times 00:00, every:00, ... after now."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(hours=(now.hour // every + 1) * every)


def schedule_tick(now: datetime, every: int | None, due: datetime | None) -> tuple[bool, datetime | None]:
    """(start a run now?, the next time). A time missed while the Mac slept starts once on waking."""
    if every is None:
        return False, None
    if due is None:
        return False, next_slot(now, every)
    if now >= due:
        return True, next_slot(now, every)
    return False, min(due, next_slot(now, every))  # a shorter interval set meanwhile


def _schedule_loop() -> None:
    due = None
    while True:
        time.sleep(30)
        fire, due = schedule_tick(datetime.now(), _schedule_every(), due)
        if fire:
            try:
                _start_job_run({})
            except (HTTPException, subprocess.SubprocessError, OSError):
                pass  # a run is going already, or it will be tried at the next time


def _startup_schedule() -> None:
    threading.Thread(target=_schedule_loop, daemon=True, name="job-schedule").start()


app.router.on_startup.append(_startup_schedule)


@app.get("/api/jobs/file")
def api_job_file(path: str) -> FileResponse:
    """A finished CV, cover letter or report from output/, to open in the browser."""
    target = (ROOT / path).resolve()
    kind = JOB_FILE_TYPES.get(target.suffix.lower())
    if not kind or not target.is_relative_to(JOB_OUTPUT.resolve()) or not target.is_file():
        raise HTTPException(status_code=404, detail="No such document in output/.")
    return FileResponse(target, media_type=kind)


# ---------- chat websocket ----------
#
# client -> server: {"type": "message", "text": "..."} or {"type": "stop"} (ends the running turn
#                   before its next model call; the call already in progress still finishes)
# server -> client: {"event": "ready" | "queued" | "started" | "trace" | "reply" | "error", "payload": {...}}


def _origin_ok(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin")
    if origin is None:
        return True  # not a browser page
    return urlparse(origin).netloc.lower() == (ws.headers.get("host") or "").lower()


def _clean(entry: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(entry, default=str))


async def _prefill_when_free(session: AgentSession, key: str) -> None:
    """While the user reads the welcome and types, let Ollama read this agent's system prompt and tools.
    Only when a slot is free right now: it must never make a real request wait."""
    if SCHEDULER.busy():
        return
    ticket = await SCHEDULER.acquire(key)
    try:
        await asyncio.to_thread(prefill, session.provider, session.messages[:1], session.schemas)
    finally:
        SCHEDULER.release(ticket)


async def _run_turn(ws: WebSocket, session: AgentSession, text: str, events: asyncio.Queue, key: str) -> None:
    async def wait_in_line(position: int, reason: str) -> None:
        await ws.send_json({"event": "queued", "payload": {"position": position, "reason": reason}})

    try:
        ticket = await SCHEDULER.acquire(key, on_wait=wait_in_line, should_stop=session.cancel.is_set)
    except Cancelled:  # stopped while waiting: nothing ran, nothing is kept
        await ws.send_json({"event": "reply", "payload": {"text": "(Stopped before it started.)", "ok": False,
                                                          "stop_reason": "stopped", "steps": 0, "tokens": 0, "seconds": 0}})
        return
    try:
        await _run_started_turn(ws, session, text, events)
    finally:
        SCHEDULER.release(ticket)


async def _run_started_turn(ws: WebSocket, session: AgentSession, text: str, events: asyncio.Queue) -> None:
    cfg = getattr(session, "model_cfg", None)
    if cfg is not None and is_loaded(cfg, await asyncio.to_thread(loaded_models, OLLAMA_HOST)) is False:
        # tell the page apart from "thinking": the model must be read into memory first
        await ws.send_json({"event": "loading", "payload": {"model": cfg.name}})
    if True:  # keeps the body below as it was
        await ws.send_json({"event": "started", "payload": {}})
        started = time.monotonic()
        gone = False

        async def forward() -> None:
            nonlocal gone
            while True:
                entry = await events.get()
                if entry is None:
                    return
                if gone:
                    continue
                try:
                    await ws.send_json({"event": "trace", "payload": entry})
                except Exception:
                    gone = True

        forwarder = asyncio.create_task(forward())
        result = None
        failure = ""
        try:
            result = await asyncio.to_thread(session.send, text)
        except Exception as e:  # a bug inside an agent must not take the server down
            failure = f"{type(e).__name__}: {e}"
        events.put_nowait(None)
        await forwarder
        if gone:
            raise WebSocketDisconnect()
        if result is None:
            await ws.send_json({"event": "error", "payload": {
                "message": f"Something went wrong inside the agent ({failure}). Start a new chat to reset it."}})
            return
        await ws.send_json({"event": "reply", "payload": {
            "text": result.final_text,
            "ok": result.ok,
            "stop_reason": result.stop_reason,
            "steps": result.steps,
            "tokens": result.tokens,
            "seconds": round(time.monotonic() - started, 1),
        }})


@app.websocket("/ws/chat/{name}")
async def ws_chat(ws: WebSocket, name: str) -> None:
    if not _origin_ok(ws):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        spec = await asyncio.to_thread(find_spec, name)
    except HTTPException:
        await ws.send_json({"event": "error", "payload": {"message": f"No agent called '{name}'.", "fatal": True}})
        await ws.close()
        return

    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue()

    def on_event(entry: dict[str, Any]) -> None:  # called from the worker thread
        loop.call_soon_threadsafe(events.put_nowait, _clean(entry))

    model_cfg = model_for(spec.model, SETTINGS)[0]

    def new_session() -> AgentSession:
        provider = make_provider(model_cfg)
        apply_options(provider, spec.mode, SETTINGS, writes_files="fs.write" in spec.tools)
        session = AgentSession(spec, provider, base_dir=ROOT, on_event=on_event)
        session.model_cfg = model_cfg  # for the "loading the model" check before a turn
        return session

    try:
        session = new_session()
    except (NotImplementedError, ProviderError) as e:
        await ws.send_json({"event": "error", "payload": {"message": str(e), "fatal": True}})
        await ws.close()
        return

    await ws.send_json({"event": "ready", "payload": {"agent": spec.name, "mode": spec.mode}})
    warming = asyncio.create_task(_prefill_when_free(session, model_key(model_cfg)))
    turn: asyncio.Task | None = None  # the running turn; messages keep being read meanwhile, for Stop
    try:
        while True:
            try:
                data = await ws.receive_json()
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if turn is not None and turn.done():
                turn.result()  # a turn that lost its connection ends the chat here
                turn = None
            if data.get("type") == "stop":
                if turn is not None:
                    session.cancel.set()
                continue
            if data.get("type") != "message":
                continue
            if turn is not None:
                await ws.send_json({"event": "error", "payload": {
                    "message": "The agent is still working on your last message. Wait for it, or press Stop."}})
                continue
            raw = data.get("text")
            text = raw.strip() if isinstance(raw, str) else ""
            try:
                files = attachments.parse(data.get("attachments"))
            except attachments.AttachmentError as e:
                await ws.send_json({"event": "error", "payload": {"message": str(e)}})
                continue
            if not text and not files:
                continue
            if len(text) > MAX_MESSAGE_CHARS:
                await ws.send_json({"event": "error", "payload": {
                    "message": f"That message is too long (limit {MAX_MESSAGE_CHARS} characters)."}})
                continue
            if files:  # attached text files go into the message itself (start and end of a long one)
                text, _ = attachments.compose(text, files, ROOT / "data" / spec.name / "attachments",
                                              f"./data/{spec.name}/attachments", can_read=False)
            if spec.mode == "task":  # task agents start fresh for every message
                try:
                    session = new_session()
                except (NotImplementedError, ProviderError) as e:
                    await ws.send_json({"event": "error", "payload": {"message": str(e)}})
                    continue
            session.cancel.clear()
            turn = asyncio.create_task(_run_turn(ws, session, text, events, model_key(model_cfg)))
    except (WebSocketDisconnect, RuntimeError):
        return
    finally:
        warming.cancel()
        if turn is not None and not turn.done():
            session.cancel.set()  # nobody is listening any more: free the model after this step
            turn.add_done_callback(lambda t: t.cancelled() or t.exception())
