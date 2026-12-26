#!/usr/bin/env python3
"""
Ember — local voice assistant for the family dashboard.

Pipeline: wake word (openWakeWord) -> record speech (Silero VAD) ->
STT (Moonshine ONNX) -> LLM (Ollama) -> TTS (Kokoro).

Runs standalone as a systemd user service. Audio in/out via PipeWire's
'default' device (auto-resamples the CX20755 codec to 16kHz).

LLM is routed through llm.py: local Ollama (LAN offload), Ollama cloud
(ollama.com with an API key), or a BYOK cloud provider. The provider and
model are chosen in the dashboard settings.

Wake-word hardening: a debounce (N consecutive frames above threshold),
a higher threshold, and a post-response cooldown so it only answers a
deliberate "Hey Ember" and doesn't fire on the word "Ember" in
conversation or on its own TTS echo.
"""

import json
import os
import sys
import time
import urllib.request
import urllib.parse
from datetime import datetime

import numpy as np
import sounddevice as sd

import llm
import cameras
import devmode

SAMPLE_RATE = 16000
CHUNK = 1280  # 80ms @ 16kHz (openWakeWord default frame)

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

ASSISTANT_NAME = "Ember"

CONFIG_PATH = os.path.join(BASE_DIR, "voice_config.json")
DATA_DIR = os.path.join(BASE_DIR, "data")
PHOTOS_DIR = os.path.join(BASE_DIR, "photos")
BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000")


def _load_settings():
    """Read the shared settings.json (written by the dashboard UI)."""
    p = os.path.join(DATA_DIR, "settings.json")
    if os.path.exists(p):
        try:
            with open(p) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_settings(s):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, "settings.json"), "w") as f:
        json.dump(s, f, indent=2)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DEFAULTS = {
    "wake_word_model": "models/hey_ember.onnx",  # custom-trained "Hey Ember" model
    "wake_threshold": 0.6,                 # higher = fewer false triggers
    "wake_debounce_frames": 3,             # require N consecutive frames above threshold
    "cooldown_seconds": 5.0,               # ignore wake word for N sec after a response
    "tts_voice": "af_heart",
    "stt_model": "moonshine/tiny",
    "max_speech_seconds": 15.0,
    "silence_seconds": 1.5,
    "custom_verifier": None,  # path to trained .joblib verifier (unused for Ember)
    "custom_verifier_threshold": 0.5,
    "announce_ready": True,
    "followup_seconds": 8.0,       # after Ember speaks, keep listening this long for a follow-up
    "max_conversation_turns": 6,   # max user utterances per wake word
}


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"[config] error reading {CONFIG_PATH}: {e}", flush=True)
    return cfg


# ---------------------------------------------------------------------------
# Dashboard data (notes / chores / calendar) — shared with main.py
# ---------------------------------------------------------------------------
DEFAULT_FAMILY = [
    {"name": "Mom", "color": "#ff7a1a", "stars": 0},
    {"name": "Dad", "color": "#4a9eff", "stars": 0},
]

# Tool definitions for the LLM (qwen3:8b-q8_0 supports tool calling)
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
            "name": "delete_note",
            "description": "Delete a note from the family dashboard by matching its text",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The note text (or a distinctive part of it) to delete"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_chore",
            "description": "Delete a chore from the family dashboard by matching its title",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The chore title to delete"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_calendar_event",
            "description": "Delete an event from the family calendar by matching its title",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The event title to delete"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_calendar_events",
            "description": "List upcoming calendar events so you can find the exact title before editing or deleting",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_chores",
            "description": "List current chores so you can find the exact title before editing or deleting",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_notes",
            "description": "List current notes so you can find the exact text before deleting",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_settings",
            "description": "Read the current dashboard settings (assistant name, voice, location, formats, notification toggles)",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_settings",
            "description": "Change one or more dashboard settings. Valid keys: assistant_name, tts_voice, location, time_format (12h/24h), date_format (weekday/numeric/long), temp_unit (F/C), notify_calendar (true/false), notify_news (true/false), notify_interval (seconds), screensaver_enabled (true/false), screensaver_idle_minutes (number).",
            "parameters": {
                "type": "object",
                "properties": {
                    "changes": {"type": "object", "description": "Map of setting key to new value"},
                },
                "required": ["changes"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_photos",
            "description": "List the photos and videos currently in the screensaver",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_photo",
            "description": "Delete a photo or video from the screensaver by matching its filename",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "The photo/video filename (or a distinctive part of it) to delete"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "import_ical",
            "description": "Import calendar events from a public iCal feed URL (e.g. a Google Calendar public link or school calendar)",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "The iCal (.ics) feed URL to import"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_grocery_item",
            "description": "Add an item to the shared grocery list",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The grocery item to add"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_grocery",
            "description": "List the current grocery list items",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_grocery_item",
            "description": "Remove an item from the grocery list by matching its text",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The grocery item text (or a distinctive part of it) to remove"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_meal_plan",
            "description": "Read the current weekly meal plan",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_meal",
            "description": "Set the meal for a specific day of the week",
            "parameters": {
                "type": "object",
                "properties": {
                    "day": {"type": "string", "description": "Day of the week, e.g. 'Monday'"},
                    "meal": {"type": "string", "description": "The meal name"},
                },
                "required": ["day", "meal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "suggest_meals",
            "description": "Ask Ember to suggest a meal plan for the week (optionally with preferences)",
            "parameters": {
                "type": "object",
                "properties": {
                    "preferences": {"type": "string", "description": "Optional preferences or constraints, e.g. 'no beef, quick meals'"},
                },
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
                "a specific camera, or a short message on the frame, or to turn motion alerts on or off."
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


def _load_json(name, default):
    p = os.path.join(DATA_DIR, name)
    if os.path.exists(p):
        try:
            with open(p) as f:
                return json.load(f)
        except Exception:
            return default
    return default


def _save_json(name, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, name), "w") as f:
        json.dump(data, f, indent=2)


def add_note(text):
    notes = _load_json("notes.json", [])
    notes.append({"text": text})
    _save_json("notes.json", notes)


def add_chore(title, day="", stars=0, assignee=""):
    chores = _load_json("chores.json", [])
    chores.append({"title": title, "day": day, "done": False, "stars": int(stars or 0), "assignee": assignee})
    _save_json("chores.json", chores)


def complete_chore(title):
    chores = _load_json("chores.json", [])
    for c in chores:
        if c.get("title", "").strip().lower() == title.strip().lower() and not c.get("done"):
            c["done"] = True
            stars = int(c.get("stars", 0) or 0)
            assignee = c.get("assignee", "")
            if stars and assignee:
                family = _load_json("family.json", DEFAULT_FAMILY)
                for m in family:
                    if m["name"] == assignee:
                        m["stars"] = int(m.get("stars", 0)) + stars
                        break
                _save_json("family.json", family)
            break
    _save_json("chores.json", chores)


def add_calendar_event(title, day="", time=""):
    events = _load_json("calendar.json", [])
    events.append({"title": title, "day": day, "time": time})
    _save_json("calendar.json", events)


def delete_note(text):
    notes = _load_json("notes.json", [])
    t = text.strip().lower()
    kept = [n for n in notes if t not in n.get("text", "").strip().lower()]
    removed = len(notes) - len(kept)
    _save_json("notes.json", kept)
    return removed


def delete_chore(title):
    chores = _load_json("chores.json", [])
    t = title.strip().lower()
    kept = [c for c in chores if t not in c.get("title", "").strip().lower()]
    removed = len(chores) - len(kept)
    _save_json("chores.json", kept)
    return removed


def delete_calendar_event(title):
    events = _load_json("calendar.json", [])
    t = title.strip().lower()
    kept = [e for e in events if t not in e.get("title", "").strip().lower()]
    removed = len(events) - len(kept)
    _save_json("calendar.json", kept)
    return removed


def list_calendar_events():
    events = _load_json("calendar.json", [])
    return [{"title": e.get("title", ""), "day": e.get("day", ""), "time": e.get("time", "")} for e in events]


def list_chores():
    chores = _load_json("chores.json", [])
    return [{"title": c.get("title", ""), "day": c.get("day", ""), "done": c.get("done", False)} for c in chores]


def list_notes():
    notes = _load_json("notes.json", [])
    return [{"text": n.get("text", "")} for n in notes]


def list_photos():
    """List photos/videos in the screensaver directory."""
    if not os.path.isdir(PHOTOS_DIR):
        return []
    items = []
    for fn in sorted(os.listdir(PHOTOS_DIR)):
        if fn.startswith("."):
            continue
        p = os.path.join(PHOTOS_DIR, fn)
        if os.path.isfile(p):
            items.append({"name": fn, "size": os.path.getsize(p)})
    return items


def delete_photo(name):
    """Delete a photo/video by substring match on filename. Returns count removed."""
    if not os.path.isdir(PHOTOS_DIR):
        return 0
    t = name.strip().lower()
    removed = 0
    for fn in os.listdir(PHOTOS_DIR):
        if t and t in fn.lower():
            try:
                os.remove(os.path.join(PHOTOS_DIR, fn))
                removed += 1
            except OSError:
                pass
    return removed


def import_ical(url):
    """Import events from a public iCal feed via the dashboard backend."""
    url = (url or "").strip()
    if not url:
        return {"ok": False, "error": "no url"}
    try:
        data = json.dumps({"url": url}).encode("utf-8")
        req = urllib.request.Request(
            BACKEND_URL + "/api/calendar/import-ical",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _load_lists():
    return _load_json("lists.json", {"grocery": [], "custom": []})


def _save_lists(l):
    _save_json("lists.json", l)


def add_grocery_item(text):
    l = _load_lists()
    l.setdefault("grocery", []).append({"text": text, "done": False})
    _save_lists(l)


def list_grocery():
    l = _load_lists()
    return [{"text": it.get("text", ""), "done": it.get("done", False)} for it in l.get("grocery", [])]


def remove_grocery_item(text):
    l = _load_lists()
    t = text.strip().lower()
    items = l.get("grocery", [])
    kept = [it for it in items if t not in it.get("text", "").strip().lower()]
    removed = len(items) - len(kept)
    l["grocery"] = kept
    _save_lists(l)
    return removed


def _load_meals():
    return _load_json("meals.json", {"days": {}})


def _save_meals(m):
    _save_json("meals.json", m)


def get_meal_plan():
    m = _load_meals()
    return m.get("days", {})


def set_meal(day, meal):
    m = _load_meals()
    m.setdefault("days", {})[day] = meal
    _save_meals(m)


def suggest_meals(preferences=""):
    """Ask the backend LLM to suggest a weekly meal plan."""
    try:
        data = json.dumps({"preferences": preferences or ""}).encode("utf-8")
        req = urllib.request.Request(
            BACKEND_URL + "/api/meals/suggest",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e)}


# Valid settings keys the voice assistant may change (mirrors main.py DEFAULT_SETTINGS)
_SETTING_KEYS = {
    "assistant_name", "tts_voice", "location", "time_format", "date_format",
    "temp_unit", "notify_calendar", "notify_news", "notify_email", "notify_interval",
    "screensaver_enabled", "screensaver_idle_minutes",
}


def get_settings():
    return _load_settings()


def update_settings(changes):
    s = _load_settings()
    applied = {}
    for k, v in (changes or {}).items():
        if k in _SETTING_KEYS:
            s[k] = v
            applied[k] = v
    _save_settings(s)
    return applied


DEV_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "dev_list_files",
            "description": "Development mode: list Ember's own source files that may be edited.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dev_read_file",
            "description": (
                "Development mode: read one of Ember's source files, with line numbers. "
                "Always read a file before editing it, and copy the exact text you intend "
                "to replace."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path relative to the app directory, e.g. 'main.py' or 'static/index.html'"},
                    "start": {"type": "integer", "description": "Optional first line (1-based)"},
                    "end": {"type": "integer", "description": "Optional last line"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dev_patch_file",
            "description": (
                "Development mode: replace one exact snippet in Ember's source, then commit "
                "and restart the affected service. Auto-rolls-back if the service fails. "
                "The old text must appear exactly once in the file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path, e.g. 'static/index.html'"},
                    "old_string": {"type": "string", "description": "The exact existing text to replace (copy it from dev_read_file)"},
                    "new_string": {"type": "string", "description": "The replacement text"},
                    "summary": {"type": "string", "description": "Short description of the change for the git commit"},
                    "service": {"type": "string", "description": "Which service serves this file: 'dashboard-backend.service' for main.py/static pages, 'ember-voice.service' for voice_assistant.py"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dev_status",
            "description": "Development mode: check whether Ember's services are running, and list recent changes.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dev_restart_service",
            "description": "Development mode: restart a service to apply changes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "description": "'dashboard-backend.service' or 'ember-voice.service'"},
                },
                "required": ["service"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dev_undo_last",
            "description": "Development mode: undo the most recent source change and restore the previous version.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def run_tool(name, args):
    if name == "add_note":
        add_note(args.get("text", ""))
        return "added"
    elif name == "add_chore":
        add_chore(args.get("title", ""), args.get("day", ""), args.get("stars", 0), args.get("assignee", ""))
        return "added"
    elif name == "complete_chore":
        complete_chore(args.get("title", ""))
        return "completed"
    elif name == "add_calendar_event":
        add_calendar_event(args.get("title", ""), args.get("day", ""), args.get("time", ""))
        return "added"
    elif name == "delete_note":
        return ("deleted" if delete_note(args.get("text", "")) else "not_found")
    elif name == "delete_chore":
        return ("deleted" if delete_chore(args.get("title", "")) else "not_found")
    elif name == "delete_calendar_event":
        return ("deleted" if delete_calendar_event(args.get("title", "")) else "not_found")
    elif name == "list_calendar_events":
        return json.dumps(list_calendar_events())
    elif name == "list_chores":
        return json.dumps(list_chores())
    elif name == "list_notes":
        return json.dumps(list_notes())
    elif name == "list_photos":
        return json.dumps(list_photos())
    elif name == "delete_photo":
        return ("deleted" if delete_photo(args.get("name", "")) else "not_found")
    elif name == "import_ical":
        return json.dumps(import_ical(args.get("url", "")))
    elif name == "add_grocery_item":
        add_grocery_item(args.get("text", ""))
        return "added"
    elif name == "list_grocery":
        return json.dumps(list_grocery())
    elif name == "remove_grocery_item":
        return ("deleted" if remove_grocery_item(args.get("text", "")) else "not_found")
    elif name == "get_meal_plan":
        return json.dumps(get_meal_plan())
    elif name == "set_meal":
        set_meal(args.get("day", ""), args.get("meal", ""))
        return "saved"
    elif name == "suggest_meals":
        return json.dumps(suggest_meals(args.get("preferences", "")))
    elif name == "get_settings":
        return json.dumps(get_settings())
    elif name == "update_settings":
        applied = update_settings(args.get("changes", {}))
        return json.dumps({"updated": applied})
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
            resolved = cameras.resolve_camera(cam)
            cam = resolved or cam
        return cameras.activity_summary(cam, hours=hours, person_only=person_only)
    elif name == "control_frame":
        return _tool_control_frame(args)
    # --- development mode (registered only when dev_mode is on) -------------
    elif name == "dev_list_files":
        return "Editable files: " + ", ".join(devmode.list_files())
    elif name == "dev_read_file":
        return devmode.read_file(args.get("path", ""),
                                 args.get("start"), args.get("end"))
    elif name == "dev_patch_file":
        return devmode.patch_file(
            args.get("path", ""),
            args.get("old_string", ""),
            args.get("new_string", ""),
            summary=args.get("summary", ""),
            svc=args.get("service") or None,
        )
    elif name == "dev_status":
        return json.dumps({"services": devmode.status(),
                           "recent_changes": devmode.recent_changes(6)})
    elif name == "dev_restart_service":
        return devmode.restart(args.get("service", ""))[1]
    elif name == "dev_undo_last":
        return devmode.undo_last()
    else:
        print(f"[tool] unknown tool: {name}", flush=True)
        return "unknown"


# Set by _tool_look_at_camera when a live frame should be attached to the next
# model turn. Reset by describe() before each request.
_PENDING_IMAGE = None


def _tool_look_at_camera(args):
    """Grab a live frame and stash it so the model can actually SEE it.

    Returns a text status for the tool-result turn; the image rides along on
    the next user message (Ollama can't attach images to a tool result).
    """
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
    print(f"[camera] captured frame from {cam} for vision", flush=True)
    return (f"Live frame captured from {cam}. The image is attached to the "
            f"next message — describe what you actually see in it.")


def _tool_control_frame(args):
    """Send a mode/alert/message command to the companion Skylight frame."""
    payload = {"source": "voice"}
    for k in ("mode", "camera", "message", "duration_minutes", "motion_alerts"):
        if k in args and args.get(k) is not None:
            payload[k] = args.get(k)
    try:
        req = urllib.request.Request(
            BACKEND_URL + "/api/frame/state",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=4) as r:
            res = json.loads(r.read().decode("utf-8"))
        if not res.get("ok"):
            return res.get("error") or "Could not update the frame."
        st = res.get("state") or {}
    except Exception:
        # Fallback: atomic write directly to frame_state.json if backend is momentarily busy
        aliases = {
            "photo": "photos", "slideshow": "photos", "home": "photos", "idle": "photos",
            "grocery": "kitchen", "groceries": "kitchen", "meals": "kitchen", "meal_plan": "kitchen",
            "chore": "chores", "stars": "chores",
            "camera": "cameras", "cams": "cameras", "security": "cameras",
            "notify": "alert", "message": "alert",
        }
        cur = _load_json("frame_state.json", {
            "mode": "photos", "camera": "", "message": "", "source": "default",
            "updated_at": 0.0, "expires_at": None, "motion_alerts": True,
        })
        if "mode" in payload:
            m = str(payload["mode"]).strip().lower()
            m = aliases.get(m, m)
            if m not in ("photos", "kitchen", "chores", "cameras", "alert"):
                return f"Unknown frame mode '{payload['mode']}'."
            cur["mode"] = m
            if m == "photos":
                cur["camera"] = ""
                cur["message"] = ""
                cur["expires_at"] = None
            else:
                dur = payload.get("duration_minutes")
                ttl = float(dur) * 60.0 if dur is not None else (45.0 if m == "alert" else 180.0)
                cur["expires_at"] = time.time() + ttl if ttl > 0 else None
        if "camera" in payload:
            cam_s = str(payload["camera"]).strip()
            cur["camera"] = (cameras.resolve_camera(cam_s) or cam_s) if cam_s else ""
        if "message" in payload:
            cur["message"] = str(payload["message"]).strip()[:240]
        if isinstance(payload.get("motion_alerts"), bool):
            cur["motion_alerts"] = payload["motion_alerts"]
        cur["source"] = "voice"
        cur["updated_at"] = time.time()
        os.makedirs(DATA_DIR, exist_ok=True)
        dst = os.path.join(DATA_DIR, "frame_state.json")
        tmp = dst + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cur, f, indent=2)
        os.replace(tmp, dst)
        st = cur

    if args.get("mode") is None and args.get("motion_alerts") is not None:
        return "Motion alerts on the frame are now " + ("on." if st.get("motion_alerts") else "off.")
    if st.get("camera") and st.get("mode") in ("cameras", "alert"):
        return f"Showing {st['camera']} camera on the frame."
    if st.get("message") and st.get("mode") == "alert":
        return f"Displayed on the frame: {st['message']}."
    return f"Switched the frame to {st.get('mode', 'photos')}."


def confirmation_for(results):
    phrases = {
        "add_note": "I added that to your notes.",
        "add_chore": "I added that to your chores.",
        "complete_chore": "Nice, I marked that chore done.",
        "add_calendar_event": "I added that to your calendar.",
    }
    # results is a list of (name, status) tuples
    parts = []
    for name, status in results:
        if name in phrases and status == "added":
            parts.append(phrases[name])
        elif name == "complete_chore" and status == "completed":
            parts.append(phrases["complete_chore"])
        elif name in ("delete_note", "delete_chore", "delete_calendar_event", "delete_photo", "remove_grocery_item"):
            if status == "deleted":
                parts.append("I deleted that.")
            else:
                parts.append("I couldn't find anything matching that to delete.")
    return " ".join(parts) if parts else "Done."


def ask_llm(text):
    """One-shot entry point: ask a single question and return the spoken reply.

    Kept because the camera and dev-mode test scripts (test_camera_tools.py,
    test_devmode.py) drive this path directly with a text string and no wake word.
    Internally it is just a throwaway Conversation, so the tool loop, dev tools and
    camera-frame handling are identical to a real spoken turn.
    """
    return Conversation().ask(text)


def handle_tool_calls(msg):
    """Legacy single-round helper — no longer used (the Conversation loop handles tools)."""
    tool_calls = getattr(msg, "tool_calls", None)
    if not tool_calls:
        return msg.content or ""
    results = []
    for tc in tool_calls:
        fn = tc.function
        name = fn.name
        try:
            args = fn.arguments
            if isinstance(args, str):
                args = json.loads(args)
        except Exception:
            args = {}
        print(f"[tool] {name}({args})", flush=True)
        status = run_tool(name, args)
        results.append((name, status))
    return confirmation_for(results)


# ---------------------------------------------------------------------------
# Audio device selection
# ---------------------------------------------------------------------------
def select_devices():
    """Pick the PipeWire 'default' device (auto-resamples to 16kHz).

    The raw ALSA hardware device (hw:1,0 CX20755) only supports 48kHz
    natively and rejects 16kHz capture. PipeWire's 'default' device
    resamples transparently, so we use that for both input and output.
    """
    devices = sd.query_devices()
    in_dev = sd.default.device[0]
    out_dev = sd.default.device[1]
    for i, d in enumerate(devices):
        name = d.get("name", "")
        if name.strip() == "default":
            if d.get("max_input_channels", 0) > 0:
                in_dev = i
            if d.get("max_output_channels", 0) > 0:
                out_dev = i
    return in_dev, out_dev


# ---------------------------------------------------------------------------
# TTS (Kokoro)
# ---------------------------------------------------------------------------
_pipeline = None


def _get_pipeline():
    global _pipeline
    if _pipeline is None:
        from kokoro import KPipeline
        _pipeline = KPipeline(lang_code="a")
    return _pipeline


def speak(text, voice="af_heart"):
    try:
        pipeline = _get_pipeline()
        for _, _, audio in pipeline(text, voice=voice):
            sd.play(audio, 24000)
            sd.wait()
            break
    except Exception as e:
        print(f"[tts] {e}", flush=True)


def chime():
    """Play a short two-tone acknowledgment so the user knows Ember heard
    the wake word and is listening for a command."""
    try:
        sr = 24000
        t1 = np.linspace(0, 0.12, int(sr * 0.12), False)
        t2 = np.linspace(0, 0.12, int(sr * 0.12), False)
        tone1 = 0.35 * np.sin(2 * np.pi * 880.0 * t1)      # A5
        tone2 = 0.35 * np.sin(2 * np.pi * 1174.66 * t2)    # D6
        audio = np.concatenate([tone1, tone2])
        fade = np.linspace(1.0, 0.0, len(audio))
        audio = audio * fade
        sd.play(audio, sr)
        sd.wait()
    except Exception as e:
        print(f"[chime] {e}", flush=True)


def chime_done():
    """Play a short descending two-tone so the user knows Ember finished
    listening and is now thinking. Distinct from the wake chime (which
    ascends)."""
    try:
        sr = 24000
        t1 = np.linspace(0, 0.12, int(sr * 0.12), False)
        t2 = np.linspace(0, 0.12, int(sr * 0.12), False)
        tone1 = 0.35 * np.sin(2 * np.pi * 1174.66 * t1)    # D6
        tone2 = 0.35 * np.sin(2 * np.pi * 880.0 * t2)      # A5
        audio = np.concatenate([tone1, tone2])
        fade = np.linspace(1.0, 0.0, len(audio))
        audio = audio * fade
        sd.play(audio, sr)
        sd.wait()
    except Exception as e:
        print(f"[chime_done] {e}", flush=True)


# ---------------------------------------------------------------------------
# STT (Moonshine ONNX)
# ---------------------------------------------------------------------------
_stt_model = None


def _get_stt_model(name):
    global _stt_model
    if _stt_model is None:
        import moonshine_onnx
        _stt_model = moonshine_onnx.MoonshineOnnxModel(model_name=name)
    return _stt_model


def transcribe(audio_np, model_name="moonshine/tiny"):
    try:
        import moonshine_onnx
        model = _get_stt_model(model_name)
        result = moonshine_onnx.transcribe(audio_np, model=model)
        if isinstance(result, (list, tuple)):
            return " ".join(str(r) for r in result).strip()
        return str(result).strip()
    except Exception as e:
        print(f"[stt] {e}", flush=True)
        return ""


# ---------------------------------------------------------------------------
# LLM (routed via llm.py: local Ollama, or a cloud API)
# ---------------------------------------------------------------------------
def _build_system_prompt():
    today = datetime.now().strftime("%A, %B %d, %Y")
    settings = _load_settings()
    name = settings.get("assistant_name") or ASSISTANT_NAME
    system = (
        f"Today is {today}. You are {name}, the warm, self-hosted family assistant — the light from within the home. "
        "You help the family stay organized and connected. "
        "You are speaking out loud through a speaker, in a real conversation. The user may respond to "
        " anything you say, so a reply is never necessarily the end of the exchange. "
        "Answer in one short sentence, in plain spoken language. No emoji, no lists. "
        "If you need more information to carry out a request — for example which day, which item, or which "
        "family member — ask a short clarifying question instead of guessing. When the user answers, use that answer. "
        "CRITICAL: You are commanded through a speech recognizer, so the user's words appear as a raw "
        "transcript that may contain mishearings. If a request is ambiguous or a tool fails, ask the user "
        "to confirm or repeat. Never assume a tool succeeded silently; treat the tool result as your source "
        "of truth and say what actually happened. "
        "When the user asks you to add a note, chore, or calendar event, use the "
        "appropriate tool to actually save it. When the user asks you to delete, remove, or edit "
        "a note, chore, or calendar event, first use the matching list tool to find the exact "
        "title, then use the matching delete tool with that exact title. For calendar events, resolve relative "
        f"dates (like 'Friday' or 'tomorrow') against today's date ({today}); never default to a past year. "
        "When the user asks you to change a setting (like the assistant name, voice, location, time format, "
        "temperature unit, notification toggles, or screensaver), use the update_settings tool. When they ask what a setting "
        "currently is, use the get_settings tool. "
        "When the user asks about the screensaver photos or videos, use the list_photos tool to see what's there, "
        "and delete_photo to remove one (find the exact filename first). "
        "When the user asks to import a calendar from a link or feed, use the import_ical tool with that URL. "
        "When the user asks to add something to the grocery list, use the add_grocery_item tool. "
        "When they ask what's on the grocery list, use list_grocery. "
        "When they ask to remove something from the grocery list, first use list_grocery to find the exact item, "
        "then use remove_grocery_item with that text. "
        "When the user asks about the meal plan, use get_meal_plan to read it, set_meal to set a specific day's meal, "
        "or suggest_meals to propose a weekly plan. "
        "You have access to the home cameras. Use list_cameras to see what exists. "
        "Use look_at_camera when the user asks about what is happening RIGHT NOW on a camera "
        "(what you see, whether someone is there, what something looks like) — a live picture is "
        "attached and you describe only what is actually visible in it. "
        "Use check_activity for questions about the PAST (did anyone come to the door, what "
        "happened yesterday, any activity overnight); it reports detected events over a time window. "
        "Never invent camera details: if a tool returns no events or no picture, say so plainly. "
        "You can also control the companion Skylight digital frame using control_frame when asked to show "
        "photos, kitchen, grocery list, meal plan, chores, cameras, or a message on the frame, or to toggle motion alerts."
    )
    if devmode.is_enabled(settings):
        system += (
            " DEVELOPMENT MODE IS ON. You may read and change your own source code. "
            "To change behaviour: read the file first with dev_read_file (copy the exact "
            "text), then dev_patch_file with the smallest snippet that needs to change and "
            "the file's service (dashboard-backend.service for main.py or static pages, "
            "ember-voice.service for voice_assistant.py). The edit is committed to git and "
            "the service restarted automatically; if it fails to come back you roll it back "
            "yourself. Make ONE focused change at a time and confirm it works before the next. "
            "Never invent code you have not read. If a change is large or risky, say what you "
            "would do and ask first."
        )
    return system
class Conversation:
    """Holds the running message history for one wake-word session.

    multi-turn: after Ember speaks, the loop can feed the next user
    utterance into the same Conversation so clarifications ("which day?",
    "did you mean tomorrow?") work without re-waking.

    Dev mode: when development mode is on, the dev_* tools are registered alongside
    the normal ones, and the tool loop runs longer because dev work chains
    (read -> patch -> verify) rather than completing in one round.
    """

    def __init__(self):
        self.messages = [{"role": "system", "content": _build_system_prompt()}]

    def ask(self, text):
        """Send one user utterance, run any tool rounds, return the spoken reply."""
        settings = _load_settings()
        fmt = llm.tool_format(settings)
        dev_on = devmode.is_enabled(settings)
        active_tools = TOOLS + (DEV_TOOLS if dev_on else [])
        # 8 rounds when dev mode is on (read -> patch -> verify chains); 4 otherwise.
        rounds = 8 if dev_on else 4
        self.messages.append({"role": "user", "content": text})
        last_results = []
        for _ in range(rounds):
            try:
                resp = llm.chat(self.messages, settings=settings, tools=active_tools)
            except Exception as e:
                # Never die silently: speak the failure so the user knows.
                print(f"[llm] error: {e}", flush=True)
                self.messages.pop()  # drop this user turn; history stays clean
                return "Sorry, I had trouble reaching my brain just now. Could you say that again?"
            tool_calls = resp.tool_calls
            if not tool_calls:
                reply = (resp.content or "").strip()
                # Drop the user turn on a failed/empty reply so history stays sane
                if not reply:
                    self.messages.pop()
                    return "I heard you but didn't catch what to do. Could you say that another way?"
                return reply
            # Append the assistant's tool-call turn
            self.messages.append(llm.assistant_message(resp.content, tool_calls, fmt))
            # Execute each tool and append its result
            last_results = []
            for tc in tool_calls:
                name = tc.name
                args = tc.arguments
                print(f"[tool] {name}({args})", flush=True)
                status = run_tool(name, args)
                last_results.append((name, status))
                self.messages.append(llm.tool_result_message(tc, status, fmt))
            # A camera frame was captured this round: attach it so the model can
            # actually look at it. Ollama cannot put images on a tool result, so it
            # rides on an extra user turn instead.
            global _PENDING_IMAGE
            if _PENDING_IMAGE:
                shot = _PENDING_IMAGE
                _PENDING_IMAGE = None
                q = shot.get("question") or "Describe what you see in this live camera view."
                self.messages.append(llm.user_message(
                    f"[live image from {shot['camera']}] {q}", images=[shot["b64"]]))
        # If we exhausted rounds, fall back to a confirmation phrase
        return confirmation_for(last_results) or "Done."



# ---------------------------------------------------------------------------
# VAD (Silero)
# ---------------------------------------------------------------------------
_vad_model = None


def _get_vad():
    global _vad_model
    if _vad_model is None:
        from silero_vad import load_silero_vad
        _vad_model = load_silero_vad()
    return _vad_model


def _int16_to_float32(audio_int16):
    """Convert int16 PCM to float32 in [-1, 1]."""
    return audio_int16.astype(np.float32) / 32768.0


# ---------------------------------------------------------------------------
# Wake word (openWakeWord)
# ---------------------------------------------------------------------------
def build_wake_model(cfg):
    import openwakeword
    from openwakeword import get_pretrained_model_paths

    model_name = cfg["wake_word_model"]

    # Support a direct path to a custom-trained model (e.g. "models/hey_ember.onnx").
    # Resolve relative paths against BASE_DIR so it works regardless of CWD.
    if model_name.endswith(".onnx"):
        candidate = model_name if os.path.isabs(model_name) else os.path.join(BASE_DIR, model_name)
        if os.path.exists(candidate):
            model_path = candidate
        else:
            raise RuntimeError(f"Wake word model {model_name} not found at {candidate}")
    else:
        paths = get_pretrained_model_paths()
        model_path = None
        for p in paths:
            if model_name in p:
                model_path = p
                break
        if model_path is None:
            raise RuntimeError(f"Wake word model {model_name} not found in {paths}")

    kwargs = {}
    if cfg.get("custom_verifier"):
        base_key = os.path.basename(model_path)[:-5]  # strip .onnx
        kwargs["custom_verifier_models"] = {base_key: cfg["custom_verifier"]}
        kwargs["custom_verifier_threshold"] = cfg["custom_verifier_threshold"]

    oww = openwakeword.Model(wakeword_model_paths=[model_path], **kwargs)
    return oww, os.path.basename(model_path)[:-5]


def main():
    cfg = load_config()
    in_dev, out_dev = select_devices()
    sd.default.device = (in_dev, out_dev)
    sd.default.samplerate = SAMPLE_RATE
    sd.default.channels = 1

    print(f"[init] input device: {in_dev}, output device: {out_dev}", flush=True)
    print(f"[init] wake word model: {cfg['wake_word_model']}", flush=True)
    print(f"[init] wake threshold: {cfg['wake_threshold']}, "
          f"debounce: {cfg['wake_debounce_frames']} frames, "
          f"cooldown: {cfg['cooldown_seconds']}s", flush=True)

    oww, wake_key = build_wake_model(cfg)
    print(f"[init] wake word key: {wake_key}", flush=True)

    # Warm up models (first-use downloads happen here)
    print("[init] warming up STT + TTS + VAD...", flush=True)
    _get_stt_model(cfg["stt_model"])
    _get_pipeline()
    _get_vad()
    print("[init] ready. Listening for wake word...", flush=True)

    if cfg.get("announce_ready", True):
        name = _load_settings().get("assistant_name") or ASSISTANT_NAME
        speak(f"{name} is ready.")

    # One continuous input stream for the whole session (no per-chunk
    # stream open/close, which would create gaps that break wake-word
    # detection).
    stream = sd.InputStream(
        samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=CHUNK
    )
    stream.start()

    from silero_vad import get_speech_timestamps
    import torch

    vad = _get_vad()

    # Wake-word hardening state
    wake_frames = 0
    last_response = 0.0
    debounce = max(1, int(cfg.get("wake_debounce_frames", 3)))
    cooldown = float(cfg.get("cooldown_seconds", 5.0))
    followup_s = float(cfg.get("followup_seconds", 8.0))
    max_turns = int(cfg.get("max_conversation_turns", 6))

    def record_utterance(max_seconds=None):
        """Record speech until silence. Returns trimmed f32 audio or None."""
        limit = max_seconds or cfg["max_speech_seconds"]
        speech_chunks = []
        heard_speech = False
        silence_frames = 0
        max_frames = int(limit * SAMPLE_RATE / CHUNK)
        silence_frames_needed = int(cfg["silence_seconds"] * SAMPLE_RATE / CHUNK)

        for _ in range(max_frames):
            c, _ = stream.read(CHUNK)
            c = c.flatten()
            speech_chunks.append(c)

            # VAD on accumulated audio
            audio_f32 = _int16_to_float32(np.concatenate(speech_chunks))
            tensor = torch.from_numpy(audio_f32)
            ts = get_speech_timestamps(
                tensor, vad, sampling_rate=SAMPLE_RATE, threshold=0.5
            )
            if ts:
                heard_speech = True
                last_end = ts[-1]["end"] / SAMPLE_RATE
                elapsed = len(audio_f32) / SAMPLE_RATE
                if elapsed - last_end >= cfg["silence_seconds"]:
                    break
            else:
                if heard_speech:
                    silence_frames += 1
                    if silence_frames >= silence_frames_needed:
                        break

        if not heard_speech:
            return None

        speech = np.concatenate(speech_chunks)
        speech_f32 = _int16_to_float32(speech)

        # Trim to speech region
        tensor = torch.from_numpy(speech_f32)
        ts = get_speech_timestamps(
            tensor, vad, sampling_rate=SAMPLE_RATE, threshold=0.5
        )
        if ts:
            start = ts[0]["start"]
            end = ts[-1]["end"]
            speech_f32 = speech_f32[start:end]

        if len(speech_f32) < SAMPLE_RATE * 0.3:  # < 0.3s, too short
            return None
        return speech_f32

    def wake_detected(score):
        """True when the wake word fires (debounced, not in cooldown)."""
        nonlocal wake_frames
        if score >= cfg["wake_threshold"]:
            wake_frames += 1
        else:
            wake_frames = 0
        in_cooldown = (time.time() - last_response) < cooldown
        if wake_frames >= debounce and not in_cooldown:
            wake_frames = 0
            return True
        return False

    def converse(first_text):
        """Run a multi-turn conversation.

        Turns: user speaks -> Ember replies -> listen for a follow-up
        (no wake word needed) for followup_seconds. Ends when the
        follow-up window expires with no speech, or after max_turns.
        """
        convo = Conversation()
        text = first_text
        for turn in range(max_turns):
            print(f"[conv] turn {turn + 1}", flush=True)
            reply = convo.ask(text)
            print(f"[llm] {reply!r}", flush=True)
            voice = _load_settings().get("tts_voice") or cfg["tts_voice"]
            if reply:
                speak(reply, voice)

            # Follow-up window: after Ember speaks, keep listening for a
            # response (a clarifying answer, "also add...", "never mind").
            # Wake word is NOT required in this window. Saying "Hey Ember"
            # in this window is just part of the next utterance; the outer
            # loop's cooldown (set when the conversation ends) prevents a
            # second session from double-triggering.
            audio = record_utterance(max_seconds=followup_s)
            if audio is None:
                print("[conv] no follow-up, closing conversation", flush=True)
                return
            text = transcribe(audio, cfg["stt_model"])
            print(f"[stt] {text!r}", flush=True)
            if not text:
                print("[conv] unintelligible follow-up, closing", flush=True)
                return

    while True:
        try:
            # 1. Listen for wake word (continuous stream)
            chunk, _ = stream.read(CHUNK)
            chunk = chunk.flatten()
            prediction = oww.predict(chunk)
            score = prediction.get(wake_key, 0.0)

            if wake_detected(score):
                print(f"[wake] detected ({score:.2f})", flush=True)

                # Acknowledge the wake word with a short chime so the user
                # knows Ember is listening, then record the command.
                chime()
                time.sleep(0.25)  # let the chime tail clear before recording

                # 2. Record speech until silence (VAD)
                speech_f32 = record_utterance()

                if speech_f32 is None:
                    print("[wake] no speech captured", flush=True)
                    last_response = time.time()
                    continue

                # Done listening — acknowledge with a descending chime so the
                # user knows Ember captured the command and is now thinking.
                chime_done()

                # 3. STT
                text = transcribe(speech_f32, cfg["stt_model"])
                print(f"[stt] {text!r}", flush=True)
                if not text:
                    # False trigger or no intelligible speech — stay silent.
                    print("[wake] no speech, ignoring", flush=True)
                    last_response = time.time()
                    continue

                # 4+5. LLM (multi-turn, tool calling) + TTS
                print("[llm] thinking...", flush=True)
                converse(text)
                last_response = time.time()

        except KeyboardInterrupt:
            print("[exit] bye", flush=True)
            break
        except Exception as e:
            print(f"[loop] {e}", flush=True)
            time.sleep(1)

    stream.stop()
    stream.close()


if __name__ == "__main__":
    main()
