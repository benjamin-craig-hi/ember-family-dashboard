import json
import os
import re
import time
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import llm
import cameras
import devmode

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path):
    """Load KEY=VALUE pairs from a .env file into os.environ (never overrides)."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


_load_dotenv(os.path.join(BASE_DIR, ".env"))

DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
PHOTOS_DIR = os.path.join(BASE_DIR, "photos")
os.makedirs(PHOTOS_DIR, exist_ok=True)

app = FastAPI(title="Family Dashboard")


def _load(name, default):
    p = os.path.join(DATA_DIR, name)
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return default


def _save(name, data):
    with open(os.path.join(DATA_DIR, name), "w") as f:
        json.dump(data, f, indent=2)


DEFAULT_FAMILY = [
    {"name": "Mom", "color": "#ff7a1a", "stars": 0},
    {"name": "Dad", "color": "#4a9eff", "stars": 0},
]
DEFAULT_REWARDS = [
    {"title": "Extra screen time", "cost": 10, "claimed": False},
    {"title": "Pick the movie", "cost": 5, "claimed": False},
]
DEFAULT_MILESTONES = [
    {"threshold": 10, "label": "10 stars!", "emoji": "⭐"},
    {"threshold": 25, "label": "25 stars!", "emoji": "🌟"},
    {"threshold": 50, "label": "50 stars!", "emoji": "🏆"},
]

DEFAULT_SETTINGS = {
    "location": "",                 # empty until the user sets it (geocoded to lat/lon)
    "latitude": None,
    "longitude": None,
    "time_format": "12h",          # "12h" or "24h"
    "date_format": "weekday",      # "weekday" | "numeric" | "long"
    "temp_unit": "F",              # "F" or "C"
    "assistant_name": "Ember",
    "wake_word": "Hey Ember",     # display only; actual wake-word model is models/hey_ember.onnx
    "tts_voice": "af_heart",
    # Notification feed
    "notify_calendar": True,
    "notify_news": False,
    "notify_email": False,
    "news_feeds": [],               # empty until the user adds RSS/Atom feeds
    "notify_interval": 10,         # seconds between rotating feed items
    # Calendar connections (configured now; sync is a later phase)
    "calendar_connections": [],    # [{provider, url}]
    # Screensaver (Phase 3)
    "screensaver_enabled": True,
    "screensaver_idle_minutes": 5,
    # LLM routing (model picker / BYOK)
    "llm_provider": "local",          # "local" | "api"
    "llm_model": "",                  # empty = provider default
    "llm_api_provider": "ollama",     # key into llm.API_PROVIDERS (when provider == "api")
    "llm_base_url": "",               # override for the API endpoint
    "llm_api_key": "",                # stored locally; never returned by the API
    "llm_num_ctx": 32768,             # context window (tokens); gemma4:31b supports up to 256K
    # Development mode — lets the assistant read and rewrite its own source.
    # Off by default: when off, the dev tools are never offered to the model.
    "dev_mode": False,
    # Home management (Phase 5)
    "pin": "",                     # 4-digit parental PIN (empty = no lock)
    "sleep_mode": False,            # dim screen + pause feed during sleep hours
    "sleep_start": "22:00",         # 24h HH:MM
    "sleep_end": "06:00",
    "countdowns": [],               # [{title, date}]
}


def _load_family():
    return _load("family.json", DEFAULT_FAMILY)


def _load_rewards():
    return _load("rewards.json", DEFAULT_REWARDS)


def _load_milestones():
    return _load("milestones.json", DEFAULT_MILESTONES)


def _load_settings():
    s = dict(DEFAULT_SETTINGS)
    s.update(_load("settings.json", {}))
    return s


def _save_settings(s):
    _save("settings.json", s)


class ChatRequest(BaseModel):
    content: str


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "add_note",
            "description": "Add a note to the family dashboard",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The note text"}
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_chore",
            "description": "Add a chore to the family dashboard",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The chore title"},
                    "day": {"type": "string", "description": "Optional day of the week"},
                    "stars": {"type": "integer", "description": "Optional star value for completing this chore"},
                    "assignee": {"type": "string", "description": "Optional family member the chore is assigned to"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_chore",
            "description": "Mark a chore as done and award its stars",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The chore title to complete"}
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_calendar_event",
            "description": "Add an event to the family calendar",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The event title"},
                    "day": {"type": "string", "description": "The day or date, e.g. 'tomorrow' or 'Monday'"},
                    "time": {"type": "string", "description": "The time, e.g. '5pm'"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_cameras",
            "description": "List the cameras available in the home camera system.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "look_at_camera",
            "description": (
                "Look at a camera's CURRENT live view and describe or answer a question about "
                "what is visible right now. Use this when the user asks to see, look at, or "
                "check something on a camera (e.g. 'is anyone in the living room', "
                "'what does the porch look like', 'check if the dog is on the couch')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "camera": {
                        "type": "string",
                        "description": "Which camera to look at (e.g. 'reolink_e1', 'kiosk_webcam'). If unsure, call list_cameras first.",
                    },
                    "question": {
                        "type": "string",
                        "description": "What to determine from the view, in plain language.",
                    },
                },
                "required": ["camera"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_activity",
            "description": (
                "Report recent DETECTED EVENTS (people, animals, vehicles) on the cameras over "
                "a time window. Use this for questions about the past: 'did anyone come to the "
                "door today', 'what happened while I was out yesterday', 'any activity "
                "overnight'. For the current live scene, use look_at_camera instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "camera": {
                        "type": "string",
                        "description": "Optional camera name; omit to check all cameras.",
                    },
                    "hours": {
                        "type": "number",
                        "description": "How many hours back to look. Default 12. Use 24 for 'today', 48 for 'yesterday'.",
                    },
                    "person_only": {
                        "type": "boolean",
                        "description": "Only report people (ignores dogs, cats, cars).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_frame",
            "description": (
                "Control the companion Skylight digital frame display. Use this when the user asks "
                "to show photos/slideshow, kitchen/grocery list/meal plan, chores/stars, cameras, "
                "a specific camera, or a message on the frame, or to turn motion alerts on or off."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "description": "Display mode: 'photos', 'kitchen', 'chores', 'cameras', or 'alert'.",
                    },
                    "camera": {
                        "type": "string",
                        "description": "Optional camera name to focus when mode is 'cameras' or 'alert'.",
                    },
                    "message": {
                        "type": "string",
                        "description": "Optional short banner message to display on the frame.",
                    },
                    "duration_minutes": {
                        "type": "number",
                        "description": "Optional number of minutes before returning to photos (default 3 min for views, 45s for alerts).",
                    },
                    "motion_alerts": {
                        "type": "boolean",
                        "description": "Optional toggle to enable or disable automatic camera pop-up on person detection.",
                    },
                },
            },
        },
    },
]


def _run_tool(name, args):
    if name == "add_note":
        notes = _load("notes.json", [])
        notes.append({"text": args.get("text", "")})
        _save("notes.json", notes)
    elif name == "add_chore":
        chores = _load("chores.json", [])
        chores.append({
            "title": args.get("title", ""),
            "day": args.get("day", ""),
            "done": False,
            "stars": int(args.get("stars", 0) or 0),
            "assignee": args.get("assignee", ""),
        })
        _save("chores.json", chores)
    elif name == "complete_chore":
        chores = _load("chores.json", [])
        title = args.get("title", "")
        for c in chores:
            if c.get("title", "").strip().lower() == title.strip().lower() and not c.get("done"):
                c["done"] = True
                stars = int(c.get("stars", 0) or 0)
                assignee = c.get("assignee", "")
                if stars and assignee:
                    family = _load_family()
                    for m in family:
                        if m["name"] == assignee:
                            m["stars"] = int(m.get("stars", 0)) + stars
                            break
                    _save("family.json", family)
                break
        _save("chores.json", chores)
    elif name == "add_calendar_event":
        events = _load("calendar.json", [])
        events.append({"title": args.get("title", ""), "day": args.get("day", ""), "time": args.get("time", "")})
        _save("calendar.json", events)
    elif name == "list_cameras":
        cams = cameras.list_cameras()
        if not cams:
            return "The camera system is not responding, or no cameras are configured."
        return "Available cameras: " + ", ".join(cams) + "."
    elif name == "look_at_camera":
        return _tool_look_at_camera(args)
    elif name == "check_activity":
        hours = float(args.get("hours") or 12)
        person_only = bool(args.get("person_only"))
        cam = args.get("camera") or None
        if cam:
            cam = cameras.resolve_camera(cam) or cam
        return cameras.activity_summary(cam, hours=hours, person_only=person_only)
    elif name == "control_frame":
        dur_min = args.get("duration_minutes")
        duration_sec = float(dur_min) * 60.0 if dur_min is not None else None
        res = _update_frame_state(
            mode=args.get("mode"),
            camera=args.get("camera"),
            message=args.get("message"),
            source="chat",
            duration_sec=duration_sec,
            motion_alerts=args.get("motion_alerts"),
        )
        if not res.get("ok"):
            return res.get("error") or "Could not update the frame."
        st = res["state"]
        if args.get("mode") is None and args.get("motion_alerts") is not None:
            return "Motion alerts on the frame are now " + ("on." if st["motion_alerts"] else "off.")
        if st.get("camera") and st.get("mode") in ("cameras", "alert"):
            return f"Showing {st['camera']} camera on the frame."
        if st.get("message") and st.get("mode") == "alert":
            return f"Displayed message on the frame: {st['message']}"
        return f"Switched the frame to {st['mode']}."
    return None


# Set by _tool_look_at_camera; consumed by the chat loop so the captured frame
# can be attached to the next model turn (tool results carry no images).
_PENDING_IMAGE = None


def _tool_look_at_camera(args):
    """Capture a live frame and stash it for the vision turn."""
    global _PENDING_IMAGE
    spoken = (args.get("camera") or "").strip()
    cam = cameras.resolve_camera(spoken)
    if not cam:
        cams = cameras.list_cameras()
        if not cams:
            return "The camera system is not responding right now."
        return ("I don't have a camera called '%s'. Available: %s."
                % (spoken, ", ".join(cams)))
    img, err = cameras.look(cam)
    if not img:
        return err or f"I couldn't get a picture from {cam} right now."
    _PENDING_IMAGE = {"camera": cam, "b64": img,
                      "question": (args.get("question") or "").strip()}
    return (f"Live frame captured from {cam}. The image is attached to the "
            f"next message — describe what you actually see in it.")


@app.post("/api/chat")
def api_chat(req: ChatRequest):
    global _PENDING_IMAGE
    _PENDING_IMAGE = None
    today = datetime.now().strftime("%A, %B %d, %Y")
    settings = _load_settings()
    messages = [
        {"role": "system", "content": f"Today is {today}. You are Ember, the warm, self-hosted family assistant — the light from within the home. You help the family stay organized and connected. Answer in one short sentence, warm and plain-spoken. No emoji. When the user asks you to add a note, chore, or calendar event, use the appropriate tool to actually save it. For calendar events, resolve relative dates (like 'Friday' or 'tomorrow') against today's date ({today}); never default to a past year. You have access to the home cameras: use list_cameras to see what exists, look_at_camera to see what is happening RIGHT NOW (a live picture is attached and you describe only what is actually visible), and check_activity for questions about the past such as whether anyone came to the door or what happened yesterday. Never invent camera details; if a tool returns nothing, say so plainly. You can control the companion Skylight frame using control_frame when asked to show photos, kitchen/grocery/meals, chores, cameras, or a message on the frame, or to toggle motion alerts."},
        {"role": "user", "content": req.content},
    ]
    fmt = llm.tool_format(settings)
    for _ in range(4):
        resp = llm.chat(messages, settings=settings, tools=TOOLS)
        if not resp.tool_calls:
            return {"reply": resp.content}
        messages.append(llm.assistant_message(resp.content, resp.tool_calls, fmt))
        for tc in resp.tool_calls:
            result = _run_tool(tc.name, tc.arguments)
            messages.append(llm.tool_result_message(tc, result, fmt))
        # Attach any freshly captured camera frame so the model can see it.
        if _PENDING_IMAGE:
            shot = _PENDING_IMAGE
            _PENDING_IMAGE = None
            q = shot.get("question") or "Describe what you see in this live camera view."
            messages.append(llm.user_message(
                f"[live image from {shot['camera']}] {q}", images=[shot["b64"]]))
    return {"reply": "Sorry, I could not finish that request."}


@app.get("/api/chores")
def get_chores():
    return _load("chores.json", [])


# ---------------------------------------------------------------------------
# Cameras (Frigate)
# ---------------------------------------------------------------------------
@app.get("/api/cameras")
def api_cameras():
    """Camera list, for the Cameras page."""
    cams = cameras.list_cameras()
    return {"cameras": cams}


@app.get("/api/cameras/status")
def api_cameras_status():
    """System availability + which cameras report frames."""
    if not cameras.is_available():
        return {"available": False, "cameras": []}
    cams = cameras.list_cameras()
    online = [c for c in cams if cameras.camera_online(c)]
    return {"available": True, "cameras": online, "all": cams}


@app.get("/api/cameras/events")
def api_cameras_events(hours: float = 24, limit: int = 12, camera: str = None):
    """Recent detection events, newest first."""
    return {"events": cameras.get_events(camera, hours=hours, limit=limit)}


@app.get("/api/cameras/{name}/snapshot.jpg")
def api_camera_snapshot(name: str, height: int = 720):
    """Latest still frame. Used by the dashboard tiles (and vision tools)."""
    data = cameras.snapshot_bytes(name, height=height)
    if not data:
        return Response(content=b"", status_code=503, media_type="image/jpeg")
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Development mode
# ---------------------------------------------------------------------------
@app.get("/api/dev/status")
def api_dev_status():
    """Service health + recent self-edits. Safe to call with dev mode off."""
    settings = _load_settings()
    return {"dev_mode": devmode.is_enabled(settings),
            "services": devmode.status(),
            "recent_changes": devmode.recent_changes(8)}

@app.post("/api/chores")
async def add_chore(request: Request):
    body = await request.json()
    chores = _load("chores.json", [])
    body.setdefault("done", False)
    chores.append(body)
    _save("chores.json", chores)
    return {"ok": True}


@app.post("/api/chores/{index}/done")
async def set_chore_done(index: int, request: Request):
    body = await request.json()
    chores = _load("chores.json", [])
    if not (0 <= index < len(chores)):
        return {"ok": False, "error": "index out of range"}
    chore = chores[index]
    new_done = bool(body.get("done", False))
    # Award stars only on the transition from not-done -> done
    if new_done and not chore.get("done"):
        stars = int(chore.get("stars", 0) or 0)
        assignee = chore.get("assignee", "")
        if stars and assignee:
            family = _load_family()
            for m in family:
                if m["name"] == assignee:
                    m["stars"] = int(m.get("stars", 0)) + stars
                    break
            _save("family.json", family)
    chore["done"] = new_done
    _save("chores.json", chores)
    return {"ok": True}


@app.put("/api/chores/{index}")
async def update_chore(index: int, request: Request):
    body = await request.json()
    chores = _load("chores.json", [])
    if not (0 <= index < len(chores)):
        return {"ok": False, "error": "index out of range"}
    for k in ("title", "day", "stars", "assignee", "done"):
        if k in body:
            chores[index][k] = body[k]
    _save("chores.json", chores)
    return {"ok": True}


@app.delete("/api/chores/{index}")
async def delete_chore(index: int):
    chores = _load("chores.json", [])
    if not (0 <= index < len(chores)):
        return {"ok": False, "error": "index out of range"}
    chores.pop(index)
    _save("chores.json", chores)
    return {"ok": True}


@app.get("/api/notes")
def get_notes():
    return _load("notes.json", [])


@app.post("/api/notes")
async def add_note(request: Request):
    body = await request.json()
    notes = _load("notes.json", [])
    notes.append(body)
    _save("notes.json", notes)
    return {"ok": True}


@app.get("/api/calendar")
def get_calendar():
    return _load("calendar.json", [])


@app.post("/api/calendar")
async def add_calendar_event(request: Request):
    body = await request.json()
    events = _load("calendar.json", [])
    body.setdefault("color", "")
    events.append(body)
    _save("calendar.json", events)
    return {"ok": True}


@app.put("/api/calendar/{index}")
async def update_calendar_event(index: int, request: Request):
    body = await request.json()
    events = _load("calendar.json", [])
    if not (0 <= index < len(events)):
        return {"ok": False, "error": "index out of range"}
    for k in ("title", "day", "time", "color"):
        if k in body:
            events[index][k] = body[k]
    _save("calendar.json", events)
    return {"ok": True}


@app.delete("/api/calendar/{index}")
async def delete_calendar_event(index: int):
    events = _load("calendar.json", [])
    if not (0 <= index < len(events)):
        return {"ok": False, "error": "index out of range"}
    events.pop(index)
    _save("calendar.json", events)
    return {"ok": True}


# ---------------------------------------------------------------------------
# iCal feed import (Phase 4) — parse a public .ics feed into calendar events.
# ---------------------------------------------------------------------------

def _unfold_ical(text):
    """Unfold RFC 5545 line continuations (CRLF + space/tab)."""
    return re.sub(r"\r?\n[ \t]", "", text)


def _ical_to_events(ics_text):
    """Parse a VCALENDAR into a list of {title, day, time, color, source}."""
    events = []
    # Split into VEVENT blocks
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", ics_text, re.S | re.I):
        props = {}
        for line in _unfold_ical(block).splitlines():
            if ":" not in line:
                continue
            name, _, val = line.partition(":")
            name = name.split(";")[0].strip().upper()
            val = val.strip()
            if name in ("SUMMARY", "DTSTART", "DTEND", "UID", "LOCATION", "DESCRIPTION"):
                props.setdefault(name, val)
        if not props.get("SUMMARY") or not props.get("DTSTART"):
            continue
        dt = props["DTSTART"]
        # Parse DTSTART (support DATE and DATE-TIME, with or without Z)
        day = None
        time_str = ""
        m = re.match(r"^(\d{4})(\d{2})(\d{2})T?(\d{2})?(\d{2})?(\d{2})?Z?$", dt)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            day = f"{y:04d}-{mo:02d}-{d:02d}"
            if m.group(4):
                hh, mm = int(m.group(4)), int(m.group(5) or 0)
                # Convert to 12-hour display
                ampm = "am" if hh < 12 else "pm"
                h12 = hh % 12 or 12
                time_str = f"{h12}:{mm:02d}{ampm}"
        if not day:
            continue
        events.append({
            "title": props["SUMMARY"],
            "day": day,
            "time": time_str,
            "color": "",
            "source": "ical",
            "uid": props.get("UID", ""),
        })
    return events


@app.post("/api/calendar/import-ical")
async def import_ical(request: Request):
    """Import events from a public iCal feed URL (merge, dedupe by UID)."""
    body = await request.json()
    url = (body.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "no url"}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Ember/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            ics = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        return {"ok": False, "error": f"fetch failed: {e}"}
    imported = _ical_to_events(ics)
    if not imported:
        return {"ok": False, "error": "no events found in feed"}
    events = _load("calendar.json", [])
    existing_uids = {e.get("uid") for e in events if e.get("uid")}
    added = 0
    for ev in imported:
        if ev.get("uid") and ev["uid"] in existing_uids:
            continue
        events.append(ev)
        if ev.get("uid"):
            existing_uids.add(ev["uid"])
        added += 1
    _save("calendar.json", events)
    return {"ok": True, "added": added, "total": len(imported)}


@app.get("/api/family")
def get_family():
    return _load_family()


@app.get("/api/rewards")
def get_rewards():
    return _load_rewards()


@app.post("/api/rewards")
async def add_reward(request: Request):
    body = await request.json()
    rewards = _load_rewards()
    rewards.append({"title": body.get("title", ""), "cost": int(body.get("cost", 0)), "claimed": False})
    _save("rewards.json", rewards)
    return {"ok": True}


@app.post("/api/rewards/{index}/claim")
async def claim_reward(index: int, request: Request):
    body = await request.json()
    assignee = body.get("assignee", "")
    rewards = _load_rewards()
    family = _load_family()
    if not (0 <= index < len(rewards)):
        return {"ok": False, "error": "index out of range"}
    reward = rewards[index]
    cost = int(reward.get("cost", 0))
    member = next((m for m in family if m["name"] == assignee), None)
    if member is None:
        return {"ok": False, "error": "unknown member"}
    if int(member.get("stars", 0)) < cost:
        return {"ok": False, "error": "not enough stars"}
    member["stars"] = int(member.get("stars", 0)) - cost
    reward["claimed"] = True
    _save("family.json", family)
    _save("rewards.json", rewards)
    return {"ok": True}


@app.get("/api/milestones")
def get_milestones():
    return _load_milestones()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
@app.get("/api/settings")
def get_settings():
    s = _load_settings()
    # Never return the API key to the client — only a flag that one is set.
    s["llm_api_key_set"] = bool((s.get("llm_api_key") or "").strip())
    s["llm_api_key"] = ""
    return s


@app.put("/api/settings")
async def put_settings(request: Request):
    body = await request.json()
    s = _load_settings()
    for k in DEFAULT_SETTINGS:
        if k in body:
            # An empty api_key means "keep the existing one" (the client never
            # sees the stored key, so it can't echo it back).
            if k == "llm_api_key" and not (body[k] or "").strip():
                continue
            s[k] = body[k]
    _save_settings(s)
    s["llm_api_key_set"] = bool((s.get("llm_api_key") or "").strip())
    s["llm_api_key"] = ""
    return s


# ---------------------------------------------------------------------------
# Weather (Open-Meteo, no API key required)
# ---------------------------------------------------------------------------
def _geocode(query):
    url = "https://geocoding-api.open-meteo.com/v1/search?count=1&format=json&name=" + urllib.parse.quote(query)
    with urllib.request.urlopen(url, timeout=8) as r:
        data = json.loads(r.read().decode())
    res = (data.get("results") or [None])[0]
    if not res:
        return None
    return {
        "name": res.get("name"),
        "admin1": res.get("admin1"),
        "country": res.get("country"),
        "latitude": res.get("latitude"),
        "longitude": res.get("longitude"),
    }


@app.get("/api/weather")
def get_weather():
    s = _load_settings()
    lat = s.get("latitude")
    lon = s.get("longitude")
    if lat is None or lon is None:
        return {"ok": False, "error": "no location set"}
    unit = s.get("temp_unit", "F")
    temp_unit = "fahrenheit" if unit == "F" else "celsius"
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,weather_code,relative_humidity_2m,apparent_temperature,is_day"
        f"&daily=temperature_2m_max,temperature_2m_min,weather_code,moon_phase&timezone=auto&temperature_unit={temp_unit}"
    )
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            data = json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "error": str(e)}
    cur = data.get("current", {})
    daily = data.get("daily", {})
    return {
        "ok": True,
        "location": s.get("location", ""),
        "temp": cur.get("temperature_2m"),
        "apparent": cur.get("apparent_temperature"),
        "humidity": cur.get("relative_humidity_2m"),
        "code": cur.get("weather_code"),
        "is_day": cur.get("is_day"),
        "moon_phase": (daily.get("moon_phase") or [None])[0],
        "unit": unit,
        "today_high": (daily.get("temperature_2m_max") or [None])[0],
        "today_low": (daily.get("temperature_2m_min") or [None])[0],
    }


@app.post("/api/geocode")
async def geocode(request: Request):
    body = await request.json()
    q = body.get("query", "")
    if not q:
        return {"ok": False, "error": "empty query"}
    try:
        res = _geocode(q)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if not res:
        return {"ok": False, "error": "location not found"}
    return {"ok": True, "result": res}


# ---------------------------------------------------------------------------
# Family member management
# ---------------------------------------------------------------------------
@app.post("/api/family")
async def add_member(request: Request):
    body = await request.json()
    family = _load_family()
    family.append({
        "name": body.get("name", "").strip(),
        "color": body.get("color", "#ff7a1a"),
        "stars": int(body.get("stars", 0) or 0),
    })
    _save("family.json", family)
    return {"ok": True}


@app.put("/api/family/{index}")
async def update_member(index: int, request: Request):
    body = await request.json()
    family = _load_family()
    if not (0 <= index < len(family)):
        return {"ok": False, "error": "index out of range"}
    m = family[index]
    if "name" in body:
        m["name"] = body["name"].strip()
    if "color" in body:
        m["color"] = body["color"]
    if "stars" in body:
        m["stars"] = int(body["stars"] or 0)
    _save("family.json", family)
    return {"ok": True}


@app.delete("/api/family/{index}")
async def delete_member(index: int):
    family = _load_family()
    if not (0 <= index < len(family)):
        return {"ok": False, "error": "index out of range"}
    family.pop(index)
    _save("family.json", family)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Notification feed (calendar events + optional RSS news)
# ---------------------------------------------------------------------------
def _resolve_day(day_str):
    """Mirror the frontend resolveDay(): free-text day -> date (or None)."""
    s = str(day_str or "").strip().lower()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    today = datetime.now().date()
    if s == "today":
        return today
    if s == "tomorrow":
        return today + timedelta(days=1)
    if s == "yesterday":
        return today - timedelta(days=1)
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    if s in days:
        idx = days.index(s)
        diff = idx - today.weekday()
        if diff < 0:
            diff += 7
        return today + timedelta(days=diff)
    return None


def _clean_xml_text(text):
    """Strip CDATA wrappers and any remaining tags from an XML text node."""
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.S)
    text = re.sub(r"<[^>]+>", "", text)
    return text.strip()


def _fetch_rss(url, limit=5):
    """Fetch an RSS/Atom feed and return a list of {title, link}."""
    req = urllib.request.Request(url, headers={"User-Agent": "Ember/1.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        xml = r.read().decode("utf-8", "ignore")
    items = re.findall(r"<item>(.*?)</item>", xml, re.S)
    if not items:
        items = re.findall(r"<entry>(.*?)</entry>", xml, re.S)
    out = []
    for it in items:
        t = re.search(r"<title[^>]*>(.*?)</title>", it, re.S)
        l = re.search(r"<link[^>]*href=[\"'](.*?)[\"']", it, re.S) or re.search(r"<link[^>]*>(.*?)</link>", it, re.S)
        if t:
            title = _clean_xml_text(t.group(1))
            if title:
                out.append({
                    "title": title,
                    "link": (l.group(1).strip() if l else ""),
                })
        if len(out) >= limit:
            break
    return out


@app.get("/api/notifications")
def get_notifications():
    s = _load_settings()
    feed = []

    # 1. Upcoming calendar events (next 7 days)
    if s.get("notify_calendar", True):
        events = _load("calendar.json", [])
        today = datetime.now().date()
        for e in events:
            d = _resolve_day(e.get("day", ""))
            if d and today <= d <= today + timedelta(days=7):
                label = "Today" if d == today else ("Tomorrow" if d == today + timedelta(days=1) else d.strftime("%A"))
                feed.append({
                    "type": "calendar",
                    "icon": "📅",
                    "text": f"{label}: {e.get('title', '')}" + (f" at {e['time']}" if e.get("time") else ""),
                })

    # 2. News feed (optional RSS — one or more feeds)
    if s.get("notify_news"):
        feeds = s.get("news_feeds") or []
        if isinstance(feeds, str):
            feeds = [feeds]
        # backward-compat: older settings used a single news_feed_url
        if not feeds and s.get("news_feed_url"):
            feeds = [s["news_feed_url"]]
        for url in feeds:
            if not url:
                continue
            try:
                for item in _fetch_rss(url, 5):
                    feed.append({"type": "news", "icon": "📰", "text": item["title"], "link": item["link"]})
            except Exception:
                feed.append({"type": "news", "icon": "📰", "text": "News feed unavailable"})

    # 3. Email notifications (placeholder — no email integration yet)
    if s.get("notify_email"):
        feed.append({"type": "email", "icon": "✉️", "text": "Email notifications coming soon"})

    return {"ok": True, "items": feed, "interval": s.get("notify_interval", 10)}


# ---------------------------------------------------------------------------
# Photos & videos (Phase 3 — screensaver)
# ---------------------------------------------------------------------------
_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
_VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".webm"}


@app.get("/api/photos")
def list_photos():
    files = []
    for fn in sorted(os.listdir(PHOTOS_DIR)):
        ext = os.path.splitext(fn)[1].lower()
        if ext in _PHOTO_EXTS or ext in _VIDEO_EXTS:
            files.append({
                "name": fn,
                "url": "/photos/" + fn,
                "type": "video" if ext in _VIDEO_EXTS else "image",
            })
    return {"ok": True, "photos": files}


@app.post("/api/photos")
async def upload_photo(request: Request):
    name = os.path.basename(request.query_params.get("name", ""))
    if not name or "." not in name:
        return {"ok": False, "error": "invalid name"}
    ext = os.path.splitext(name)[1].lower()
    if ext not in _PHOTO_EXTS and ext not in _VIDEO_EXTS:
        return {"ok": False, "error": "unsupported file type"}
    data = await request.body()
    if not data:
        return {"ok": False, "error": "empty body"}
    if len(data) > 200 * 1024 * 1024:
        return {"ok": False, "error": "file too large (200 MB max)"}
    with open(os.path.join(PHOTOS_DIR, name), "wb") as f:
        f.write(data)
    return {"ok": True, "name": name, "url": "/photos/" + name}


@app.delete("/api/photos/{name}")
def delete_photo(name: str):
    name = os.path.basename(name)
    p = os.path.join(PHOTOS_DIR, name)
    if os.path.exists(p) and os.path.isfile(p):
        os.remove(p)
        return {"ok": True}
    return {"ok": False, "error": "not found"}


# ---------------------------------------------------------------------------
# Lists (Phase 5) — shared grocery list + custom lists
# ---------------------------------------------------------------------------

def _load_lists():
    return _load("lists.json", {"grocery": [], "custom": []})


def _save_lists(l):
    _save("lists.json", l)


@app.get("/api/lists")
def get_lists():
    return {"ok": True, "lists": _load_lists()}


@app.post("/api/lists/grocery")
async def add_grocery_item(request: Request):
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "empty text"}
    l = _load_lists()
    l.setdefault("grocery", []).append({"text": text, "done": False})
    _save_lists(l)
    return {"ok": True}


@app.put("/api/lists/grocery/{index}")
async def toggle_grocery_item(index: int, request: Request):
    body = await request.json()
    l = _load_lists()
    items = l.setdefault("grocery", [])
    if 0 <= index < len(items):
        if "done" in body:
            items[index]["done"] = bool(body["done"])
        if "text" in body:
            items[index]["text"] = (body.get("text") or "").strip()
        _save_lists(l)
        return {"ok": True}
    return {"ok": False, "error": "index out of range"}


@app.delete("/api/lists/grocery/{index}")
def delete_grocery_item(index: int):
    l = _load_lists()
    items = l.setdefault("grocery", [])
    if 0 <= index < len(items):
        items.pop(index)
        _save_lists(l)
        return {"ok": True}
    return {"ok": False, "error": "index out of range"}


@app.post("/api/lists/custom")
async def create_custom_list(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "empty name"}
    l = _load_lists()
    if any(c.get("name", "").lower() == name.lower() for c in l.setdefault("custom", [])):
        return {"ok": False, "error": "list already exists"}
    l["custom"].append({"name": name, "items": []})
    _save_lists(l)
    return {"ok": True}


@app.delete("/api/lists/custom/{index}")
def delete_custom_list(index: int):
    l = _load_lists()
    lists = l.setdefault("custom", [])
    if 0 <= index < len(lists):
        lists.pop(index)
        _save_lists(l)
        return {"ok": True}
    return {"ok": False, "error": "index out of range"}


@app.post("/api/lists/custom/{index}/items")
async def add_custom_item(index: int, request: Request):
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "empty text"}
    l = _load_lists()
    lists = l.setdefault("custom", [])
    if 0 <= index < len(lists):
        lists[index].setdefault("items", []).append({"text": text, "done": False})
        _save_lists(l)
        return {"ok": True}
    return {"ok": False, "error": "index out of range"}


@app.put("/api/lists/custom/{index}/items/{item_index}")
async def toggle_custom_item(index: int, item_index: int, request: Request):
    body = await request.json()
    l = _load_lists()
    lists = l.setdefault("custom", [])
    if 0 <= index < len(lists):
        items = lists[index].setdefault("items", [])
        if 0 <= item_index < len(items):
            if "done" in body:
                items[item_index]["done"] = bool(body["done"])
            if "text" in body:
                items[item_index]["text"] = (body.get("text") or "").strip()
            _save_lists(l)
            return {"ok": True}
    return {"ok": False, "error": "index out of range"}


@app.delete("/api/lists/custom/{index}/items/{item_index}")
def delete_custom_item(index: int, item_index: int):
    l = _load_lists()
    lists = l.setdefault("custom", [])
    if 0 <= index < len(lists):
        items = lists[index].setdefault("items", [])
        if 0 <= item_index < len(items):
            items.pop(item_index)
            _save_lists(l)
            return {"ok": True}
    return {"ok": False, "error": "index out of range"}


# ---------------------------------------------------------------------------
# Grocery export (Phase 6) — replaces Instacart with a plain-text export
# ---------------------------------------------------------------------------

@app.get("/api/lists/grocery/export")
def export_grocery():
    """Return the grocery list as plain text (one item per line, unchecked only)."""
    l = _load_lists()
    items = [it.get("text", "") for it in l.get("grocery", []) if not it.get("done")]
    return {"ok": True, "text": "\n".join(items)}


@app.get("/api/lists/grocery/export.txt")
def export_grocery_txt():
    """Plain-text download of the grocery list (for copy/paste or sharing)."""
    l = _load_lists()
    items = [it.get("text", "") for it in l.get("grocery", []) if not it.get("done")]
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse("\n".join(items) + ("\n" if items else ""))


# ---------------------------------------------------------------------------
# Meal planning (Phase 6)
# ---------------------------------------------------------------------------

def _load_meals():
    return _load("meals.json", {"days": {}})


def _save_meals(m):
    _save("meals.json", m)


@app.get("/api/meals")
def get_meals():
    return {"ok": True, "meals": _load_meals()}


@app.put("/api/meals")
async def put_meals(request: Request):
    body = await request.json()
    days = body.get("days", {})
    if not isinstance(days, dict):
        return {"ok": False, "error": "days must be an object"}
    m = _load_meals()
    m["days"] = days
    _save_meals(m)
    return {"ok": True}


@app.post("/api/meals/suggest")
async def suggest_meals(request: Request):
    """Ask the LLM to suggest a meal plan for the week."""
    body = await request.json()
    days = body.get("days") or ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    preferences = (body.get("preferences") or "").strip()
    today = datetime.now().strftime("%A, %B %d, %Y")
    prompt = (
        f"Today is {today}. Suggest a simple, family-friendly dinner for each day. "
        f"Days: {', '.join(days)}."
    )
    if preferences:
        prompt += f" Preferences/constraints: {preferences}."
    prompt += " Return ONLY a JSON object mapping each day name to a short meal name (e.g. {\"Monday\": \"Spaghetti\"}). No other text."
    try:
        resp = llm.chat(
            [{"role": "user", "content": prompt}],
            settings=_load_settings(),
        )
        content = (resp.content or "").strip()
        # Extract JSON object from the response (strip any markdown fences)
        m = re.search(r"\{.*\}", content, re.S)
        if not m:
            return {"ok": False, "error": "could not parse suggestion"}
        plan = json.loads(m.group(0))
        return {"ok": True, "plan": plan}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Companion Frame (Skylight 100-FRM) state & remote control
# ---------------------------------------------------------------------------

FRAME_MODES = ("photos", "kitchen", "chores", "cameras", "alert")
FRAME_MODE_ALIASES = {
    "photo": "photos",
    "slideshow": "photos",
    "home": "photos",
    "idle": "photos",
    "ambient": "photos",
    "clear": "photos",
    "grocery": "kitchen",
    "groceries": "kitchen",
    "meals": "kitchen",
    "meal": "kitchen",
    "meal_plan": "kitchen",
    "dinner": "kitchen",
    "chore": "chores",
    "stars": "chores",
    "rewards": "chores",
    "camera": "cameras",
    "cams": "cameras",
    "security": "cameras",
    "warning": "alert",
    "notify": "alert",
    "notification": "alert",
    "message": "alert",
}

DEFAULT_FRAME_STATE = {
    "mode": "photos",
    "camera": "",
    "message": "",
    "source": "default",
    "updated_at": 0.0,
    "expires_at": None,
    "motion_alerts": True,
}


def _save_atomic(name, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    dst = os.path.join(DATA_DIR, name)
    tmp = dst + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, dst)


def _normalize_frame_mode(raw):
    if raw is None:
        return None
    m = str(raw).strip().lower()
    if not m:
        return None
    m = FRAME_MODE_ALIASES.get(m, m)
    if m not in FRAME_MODES:
        return False
    return m


def _load_frame_state():
    raw = _load("frame_state.json", {})
    state = dict(DEFAULT_FRAME_STATE)
    if isinstance(raw, dict):
        state.update({k: raw[k] for k in DEFAULT_FRAME_STATE if k in raw})
    if state.get("mode") not in FRAME_MODES:
        state["mode"] = "photos"
    exp = state.get("expires_at")
    if isinstance(exp, (int, float)) and state["mode"] != "photos" and time.time() > float(exp):
        state["mode"] = "photos"
        state["camera"] = ""
        state["message"] = ""
        state["expires_at"] = None
        state["source"] = "auto_expire"
        state["updated_at"] = time.time()
        _save_atomic("frame_state.json", state)
    return state


def _update_frame_state(
    mode=None,
    camera=None,
    message=None,
    source="api",
    duration_sec=None,
    sticky=False,
    motion_alerts=None,
):
    state = _load_frame_state()
    norm_mode = _normalize_frame_mode(mode)
    if norm_mode is False:
        return {"ok": False, "error": f"Unknown frame mode: {mode!r}. Valid modes: {', '.join(FRAME_MODES)}."}

    mode_changed = False
    if norm_mode is not None:
        state["mode"] = norm_mode
        mode_changed = True
        if norm_mode == "photos":
            state["camera"] = ""
            state["message"] = ""
            state["expires_at"] = None
        elif camera is None:
            state["camera"] = ""
        if norm_mode != "photos" and message is None:
            state["message"] = ""

    if camera is not None:
        cam_str = str(camera).strip()
        if cam_str:
            state["camera"] = cameras.resolve_camera(cam_str) or cam_str
        else:
            state["camera"] = ""

    if message is not None:
        state["message"] = str(message).strip()[:240]

    if isinstance(motion_alerts, bool):
        state["motion_alerts"] = motion_alerts

    if state["mode"] == "photos" or sticky:
        state["expires_at"] = None
    elif duration_sec is not None:
        try:
            d = float(duration_sec)
            state["expires_at"] = (time.time() + d) if d > 0 else None
        except (TypeError, ValueError):
            return {"ok": False, "error": "duration_sec must be a number"}
    elif mode_changed:
        default_ttl = 45.0 if state["mode"] == "alert" else 180.0
        state["expires_at"] = time.time() + default_ttl

    state["source"] = str(source or "api")
    state["updated_at"] = time.time()
    _save_atomic("frame_state.json", state)
    return {"ok": True, "state": state}


@app.get("/api/frame/state")
def get_frame_state():
    return {"ok": True, "state": _load_frame_state(), "server_time": time.time()}


@app.post("/api/frame/state")
@app.put("/api/frame/state")
async def set_frame_state(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return {"ok": False, "error": "JSON object required"}
    duration_sec = body.get("duration_sec")
    if duration_sec is None and body.get("duration_minutes") is not None:
        try:
            duration_sec = float(body["duration_minutes"]) * 60.0
        except (TypeError, ValueError):
            return {"ok": False, "error": "duration_minutes must be a number"}
    motion_alerts = body.get("motion_alerts")
    if motion_alerts is not None and not isinstance(motion_alerts, bool):
        return {"ok": False, "error": "motion_alerts must be a boolean"}
    return _update_frame_state(
        mode=body.get("mode"),
        camera=body.get("camera") if "camera" in body else None,
        message=body.get("message") if "message" in body else None,
        source=body.get("source") or "api",
        duration_sec=duration_sec,
        sticky=bool(body.get("sticky", False)),
        motion_alerts=motion_alerts,
    )


@app.post("/api/frame/clear")
def clear_frame_state():
    return _update_frame_state(
        mode="photos",
        camera="",
        message="",
        source="clear",
        sticky=True,
    )


app.mount("/photos", StaticFiles(directory=PHOTOS_DIR), name="photos")
app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"), html=True), name="static")
