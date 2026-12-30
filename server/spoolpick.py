#!/usr/bin/env python3
"""
spoolpick - link the roll you just loaded to its Spoolman spool.

Watches printer slots (Bambu AMS via Home Assistant today; AFC/Box Turtle via
Moonraker later), decides what each newly loaded roll is, links it when the
answer is unambiguous, and otherwise sends a silent notification that opens a
page where one tap finishes the job.

Rules (see ../NOTES.md):
  * Tagged Bambu roll whose serial is already on a spool -> SpoolmanSync handles it.
  * Tagged Bambu roll, new serial -> candidates = untagged spools of the same
    product (filament extra.bambu_code == AMS filament_id, or name fallback)
    and exact colour. Auto-link only if one candidate or all identical.
    Name-fallback matches are never auto.
  * Untagged / third-party roll -> never auto. Pick from same material,
    closest colour first.
  * The AMS remain estimate is rough (23% on a nearly empty roll). It is written
    when far from the record (better than a stale full weight) and marked "est.";
    the page then asks for a real weight. Never used to choose between spools.
    If every candidate is far fuller than the estimate, the page suggests the roll
    may not be in Spoolman yet.
  * Linking a spool into a slot clears whichever spool was there before.

Standard library only. Configure with environment variables (see CONFIG).
Run `python spoolpick.py --check` for a read-only report of what it would do.
"""

import json
import math
import struct
import zlib
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------
def _env(name, default=""):
    return os.environ.get(name, default).strip()


def _token():
    tok = _env("HA_TOKEN")
    path = _env("HA_TOKEN_FILE")
    if not tok and path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            tok = f.read().strip()
    return tok


SPOOLMAN = _env("SPOOLMAN_URL", "http://localhost:7912").rstrip("/")
HA_URL = _env("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = _token()
PORT = int(_env("PORT", "8088"))
PUBLIC_URL = _env("PUBLIC_URL", "http://localhost:8088").rstrip("/")   # link in notifications
NOTIFY_URL = _env("NOTIFY_URL", "")   # e.g. /3d-printer/spools: opens the HA dashboard in the app (works away from home)
PICTURE_URL = _env("PICTURE_URL", PUBLIC_URL).rstrip("/")  # where phones fetch spool pictures (reachable away from home)
NOTIFY_SCRIPT = _env("NOTIFY_SCRIPT", "script.notify_phones")
NOTIFY_LEVEL = _env("NOTIFY_LEVEL", "passive")              # FYI only: silent
NOTIFY_LEVEL_ACTION = _env("NOTIFY_LEVEL_ACTION", "active")  # needs a tap from you: normal alert
DATA_DIR = _env("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
DRY_RUN = _env("DRY_RUN", "0") == "1"
NOTIFY_IN_DRY_RUN = _env("NOTIFY_IN_DRY_RUN", "0") == "1"   # test mode: real notifications, no Spoolman writes
POLL_SECONDS = int(_env("POLL_SECONDS", "5"))
SETTLE_SECONDS = int(_env("SETTLE_SECONDS", "15"))       # ride out quick swaps
UNKNOWN_WAIT = int(_env("UNKNOWN_WAIT", "90"))           # idle: give the AMS time to read a tag before asking about "?"
AUTO_WEIGHT_GAP = float(_env("AUTO_WEIGHT_GAP", "0.25"))  # fraction of roll size
CLOSEST_MARGIN = float(_env("CLOSEST_MARGIN", "0.10"))    # fraction of roll size

BAMBU_PREFIX = _env("BAMBU_ENTITY_PREFIX", "sensor.my_printer_")   # ha-bambulab sensor prefix
BAMBU_PRINTER = _env("BAMBU_PRINTER_NAME", "My Printer")   # used in Spoolman locations
BAMBU_SLOTS = [s for s in _env("BAMBU_SLOTS", ",".join([
    "ams_1_tray_1", "ams_1_tray_2", "ams_1_tray_3", "ams_1_tray_4",
    "ams_2_tray_1", "ams_2_tray_2", "ams_2_tray_3", "ams_2_tray_4",
    "ams_ht_tray_1", "ams_ht2_tray_1",
    "externalspool_external_spool", "externalspool2_external_spool",
])).split(",") if s.strip()]
BAMBU_BUSY_ENTITY = _env("BAMBU_BUSY_ENTITY", BAMBU_PREFIX + "print_status")
BAMBU_BUSY_STATES = {"running", "prepare", "pause", "slicing"}

NULL_UUID = "0" * 32
BAMBU_VENDOR = "Bambu Lab"
DEFAULT_SPOOL_TARE = 250.0
ESTIMATE_NOTE = "weight from AMS estimate"
UNRESOLVED_NOTE = "COLOUR UNRESOLVED"
PLACEHOLDER_HEX = "808080"
DENSITY = {"PLA": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07,
           "TPU": 1.21, "PC": 1.20, "PA": 1.14, "PVA": 1.23}

LOCK = threading.RLock()


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def _req(url, method="GET", payload=None, headers=None, timeout=20):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode()
        return json.loads(body) if body else None


def ha(path, method="GET", payload=None):
    if not HA_TOKEN:
        raise RuntimeError("HA token missing (set HA_TOKEN or HA_TOKEN_FILE)")
    return _req(HA_URL + path, method, payload,
                headers={"Authorization": "Bearer " + HA_TOKEN})


WRITES = []   # what a dry run would have done


def sm(path, method="GET", payload=None):
    if method != "GET" and DRY_RUN:
        WRITES.append((method, path, payload))
        log(f"DRY RUN {method} {path} {json.dumps(payload)[:300]}")
        return {"id": -1, **(payload or {})}
    return _req(SPOOLMAN + "/api/v1" + path, method, payload)


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------
# Persistent state (action log for undo, learned tray strings, notified slots)
# --------------------------------------------------------------------------
STATE_FILE = os.path.join(DATA_DIR, "state.dryrun.json" if DRY_RUN else "state.json")  # test mode never touches the live undo log
STATE = {"actions": [], "tray_strings": {}, "notified": {}, "next_action": 1}


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                STATE.update(json.load(f))
        except Exception as e:
            log(f"state file unreadable, starting fresh: {e}")


def save_state():
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, indent=1)
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------
# Spoolman helpers
# --------------------------------------------------------------------------
def extra_get(obj, key):
    raw = (obj.get("extra") or {}).get(key)
    if raw is None:
        return None
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        val = str(raw).strip('"')
    return val if val not in ("", None) else None


def extra_merge(obj, updates):
    merged = dict(obj.get("extra") or {})
    for k, v in updates.items():
        merged[k] = json.dumps("" if v is None else v)
    return merged


def norm_hex(h):
    return (h or "").lstrip("#")[:6].upper()


def hex_dist(a, b):
    try:
        ra, ga, ba = (int(a[i:i + 2], 16) for i in (0, 2, 4))
        rb, gb, bb = (int(b[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):
        return 999
    return ((ra - rb) ** 2 + (ga - gb) ** 2 + (ba - bb) ** 2) ** 0.5


def vendor_name(f):
    return ((f or {}).get("vendor") or {}).get("name") or ""


def spool_tare(f):
    return float((f or {}).get("spool_weight")
                 or ((f or {}).get("vendor") or {}).get("empty_spool_weight")
                 or DEFAULT_SPOOL_TARE)


def filament_fields():
    try:
        return {x["key"] for x in sm("/field/filament")}
    except Exception:
        return set()


_EXT_CACHE = {"t": 0, "rows": []}


def external_filaments():
    if time.time() - _EXT_CACHE["t"] > 3600:
        _EXT_CACHE["rows"] = sm("/external/filament") or []
        _EXT_CACHE["t"] = time.time()
    return _EXT_CACHE["rows"]


# --------------------------------------------------------------------------
# Bambu adapter (Home Assistant + ha-bambulab)
# --------------------------------------------------------------------------
def bambu_label(slot):
    m = re.match(r"ams_(ht2|ht|\d+)_tray_(\d+)$", slot)
    if m:
        unit = m.group(1)
        unit = {"ht": "AMS HT", "ht2": "AMS HT 2"}.get(unit, f"AMS {unit}")
        return f"{unit} Tray {m.group(2)}"
    if slot.startswith("externalspool"):
        return "External Spool" + (" 2" if "externalspool2" in slot else "")
    return slot


def loc_key(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").split(" - ")[-1].lower())


def learn_tray_strings(spools):
    """label key -> active_tray string, learned from spools already assigned."""
    learned = dict(STATE.get("tray_strings") or {})
    for s in spools:
        at = extra_get(s, "active_tray")
        loc = s.get("location") or ""
        if at and " - " in loc:
            learned[loc_key(loc)] = at
    if learned != STATE.get("tray_strings"):
        STATE["tray_strings"] = learned
        save_state()
    return learned


def tray_string(label, learned):
    key = loc_key(label)
    if key in learned:
        return learned[key]
    m = re.match(r"^(.*?)tray(\d+)$", key)       # sibling in the same unit
    if not m:
        return None
    for k, at in learned.items():
        km = re.match(r"^(.*?)tray(\d+)$", k)
        if km and km.group(1) == m.group(1):
            return re.sub(r"_tray_\d+$", f"_tray_{m.group(2)}", at)
    return None


def bambu_busy():
    try:
        return ha(f"/api/states/{BAMBU_BUSY_ENTITY}")["state"] in BAMBU_BUSY_STATES
    except Exception:
        return None          # unknown: don't treat an HA hiccup as a print ending or starting


def bambu_slots():
    states = {s["entity_id"]: s for s in ha("/api/states")}
    out = []
    for slot in BAMBU_SLOTS:
        ent = BAMBU_PREFIX + slot
        st = states.get(ent)
        if not st or st.get("state") == "unavailable":   # HA restarting: not the same as an empty tray
            continue
        a = st.get("attributes", {})
        uuid = (a.get("tray_uuid") or "").upper()
        remain = a.get("remain")
        try:
            remain = int(remain)
        except (TypeError, ValueError):
            remain = -1
        try:
            size = float(a.get("tray_weight") or 0) or 1000.0
        except (TypeError, ValueError):
            size = 1000.0
        name = a.get("name") or ""
        out.append({
            "id": ent,
            "printer": BAMBU_PRINTER,
            "label": bambu_label(slot),
            "empty": a.get("empty", True) is not False,
            "unknown": bool(a.get("unknown")) or name in ("", "?"),
            "uuid": uuid if uuid and uuid != NULL_UUID else "",
            "code": a.get("filament_id") or "",
            "line": re.sub(r"^Bambu\s+", "", name).strip() if name.lower().startswith("bambu") else "",
            "name": name,
            "material": (a.get("type") or "").upper(),
            "colour": norm_hex(a.get("color")),
            "remain": remain if 0 <= remain <= 100 else None,
            "size": size,
            "nozzle": (a.get("nozzle_temp_min"), a.get("nozzle_temp_max")),
        })
    return out


def get_slots():
    """All printer slots. Add a Moonraker/AFC adapter here later."""
    return bambu_slots()


def slot_signature(s):
    return "" if s["empty"] else f'{s["uuid"]}|{s["name"]}|{s["colour"]}'


def still_confirmed(slot):
    """Has someone said which roll this is, since it was last loaded? Emptying the tray
    forgets it. The preset name isn't the roll: editing it in Studio/Handy ('PLA' ->
    'Panchroma PLA') doesn't mean a new roll, so only the tag and colour count. A roll
    picked while it showed "?" stays picked when it's then set on the printer."""
    c = STATE.get("confirmed", {}).get(slot["id"])
    if c is None or slot["empty"]:
        return False
    uuid, name, colour = (c.split("|") + ["", "", ""])[:3]
    if uuid != (slot["uuid"] or ""):
        return False
    return colour == slot["colour"] or name in ("", "?")


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------
def line_matches(f, line):
    """Name fallback until filaments carry bambu_code: 'PLA Basic' matches
    'PLA Basic' and 'PLA Basic Jade White' but not 'PLA Basic Gradient …'?
    (only whole-word prefix, so 'PLA Silk' never matches 'PLA Silk+ …')."""
    n = (f.get("name") or "").strip()
    return bool(line) and (n == line or n.startswith(line + " "))


def base_material(m):
    """The printer only knows 'ABS', SpoolmanDB says 'ABS+MATTE' or 'PLA+': same family.
    'ASA-CF' stays apart from 'ASA', the printer does know those."""
    return (m or "").upper().split("+")[0].strip()


def house_name(line, name):
    """'PLA Basic' + 'Jade White' -> 'PLA Basic Jade White';
    'PLA Matte' + 'Matte Ivory White' -> 'PLA Matte Ivory White';
    already-house names are returned unchanged."""
    name = (name or "").strip()
    if not line or name == line or name.startswith(line + " "):
        return name
    parts = line.split(" ", 1)                       # ['PLA', 'Matte']
    if len(parts) > 1:
        name = re.sub(r"^" + re.escape(parts[1]) + r"(?:\s+|$)", "", name)
    return f"{line} {name}".strip()


def describe(s):
    f = s.get("filament") or {}
    return {
        "id": s["id"],
        "name": f.get("name") or "?",
        "vendor": vendor_name(f),
        "material": f.get("material") or "",
        "colour": norm_hex(f.get("color_hex")),
        "remaining": round(s.get("remaining_weight") or 0),
        "initial": round(s.get("initial_weight") or f.get("weight") or 1000),
        "location": s.get("location") or "",
        "estimate": ESTIMATE_NOTE in (s.get("comment") or ""),
        "placeholder": norm_hex(f.get("color_hex")) == PLACEHOLDER_HEX,
    }


def spool_text(d):
    """'Polymaker PolyLite Black ASA (#10, 1000 g)' - what a person recognises."""
    brand = "" if d.get("vendor") in ("", BAMBU_VENDOR, None) else d["vendor"] + " "
    mat = d.get("material") or ""
    name = d.get("name") or "?"
    if mat and mat.upper() not in name.upper():
        name += " " + mat
    return f"{brand}{name} ({d.get('remaining', 0)} g left)"   # no spool numbers: nobody remembers 100+ of them


def ams_estimate(slot):
    return None if slot["remain"] is None else round(slot["size"] * slot["remain"] / 100)


def decide(slot, spools, learned):
    """Return the view of one slot: status, candidates, and an auto pick."""
    label = slot["label"]
    view = {k: slot[k] for k in ("id", "printer", "label", "name", "material",
                                 "colour", "remain", "size", "code")}
    view.update(tagged=bool(slot["uuid"]), candidates=[], auto=None,
                estimate=ams_estimate(slot), current=None,
                can_place=tray_string(label, learned) is not None)

    here = [s for s in spools if loc_key(s.get("location")) == loc_key(label)]
    if here:
        view["current"] = describe(here[0])

    if slot["empty"]:
        view["status"] = "empty"
        return view
    if slot.get("unknown") and not slot["uuid"]:
        # The printer doesn't know the roll: tag not read (swapped mid-print, or no tag) and
        # nothing set on the printer. Offer every free spool, fullest first.
        confirmed = here and still_confirmed(slot)
        view["status"] = "linked" if confirmed else "unknown"
        free = [s for s in spools if not s.get("archived") and s not in here and not extra_get(s, "active_tray")]
        # After a run-out you usually load the same thing again: the roll that was here
        # sets the order (same filament, then same colour, then same material), fullest first.
        ref = (here[0].get("filament") or {}) if here else {}

        def likely(s):
            f = s.get("filament") or {}
            if ref and f.get("id") == ref.get("id"):
                return 0
            same_mat = ref and (f.get("material") or "").upper() == (ref.get("material") or "").upper()
            if same_mat and hex_dist(norm_hex(f.get("color_hex")), norm_hex(ref.get("color_hex"))) < 50:
                return 1
            return 2 if same_mat else 3
        view["candidates"] = [dict(describe(s), likely=likely(s) < 2)
                              for s in sorted(free, key=lambda s: (likely(s), -(s.get("remaining_weight") or 0), s["id"]))]
        return view

    by_tag = {(extra_get(s, "tag") or "").upper(): s for s in spools if extra_get(s, "tag")}
    if slot["uuid"] and slot["uuid"] in by_tag:
        view["status"] = "linked"
        view["current"] = describe(by_tag[slot["uuid"]])
        return view

    live = [s for s in spools if not s.get("archived") and not extra_get(s, "tag")]

    if slot["uuid"]:                                   # Bambu roll, new serial
        exact, fallback, placeholders = [], [], []
        for s in live:
            f = s.get("filament") or {}
            if vendor_name(f) != BAMBU_VENDOR:
                continue
            code = extra_get(f, "bambu_code")
            if code:
                same_line = code == slot["code"]
            else:
                # house-named ('PLA Basic …') or SpoolmanDB-named ('Jade White',
                # same material, not yet renamed) - both are suggestions only
                n = f.get("name") or ""
                db_named = (f.get("material") or "").upper() == slot["material"] \
                    and not n.upper().startswith((f.get("material") or "").upper())
                same_line = line_matches(f, slot["line"]) or db_named
            if not same_line:
                continue
            fhex = norm_hex(f.get("color_hex"))
            if fhex == PLACEHOLDER_HEX:
                placeholders.append(s)
            elif fhex == slot["colour"]:
                (exact if code else fallback).append(s)
        free = lambda s: not extra_get(s, "active_tray") or s in here   # noqa: E731
        exact = [s for s in exact if free(s)]
        fallback = [s for s in fallback if free(s)]
        pool = exact + fallback + placeholders
        view["candidates"] = rank(pool, view["estimate"])
        if exact and not fallback:
            view["auto"] = auto_pick(exact, view["estimate"], slot["size"])
        view["status"] = "auto" if view["auto"] else ("pick" if pool else "missing")
        return view

    # untagged: third-party, or a Bambu roll where no reader sees it (external
    # holder). Never automatic. If the slot's preset is a specific Bambu
    # product (not a generic GFx9x code), that product line ranks first.
    pool = [s for s in live if base_material((s.get("filament") or {}).get("material")) == base_material(slot["material"])]
    bambu_line = slot["line"] and not re.match(r"^GF[A-Z]9\d$", slot["code"] or "")

    def same_line(s):
        f = s.get("filament") or {}
        code = extra_get(f, "bambu_code")
        return vendor_name(f) == BAMBU_VENDOR and ((code == slot["code"]) if code else line_matches(f, slot["line"]))

    pool.sort(key=lambda s: (0 if (bambu_line and same_line(s)) else 1,
                             hex_dist(norm_hex(s["filament"].get("color_hex")), slot["colour"]),
                             -(s.get("remaining_weight") or 0)))
    view["candidates"] = [describe(s) for s in pool]
    if here and still_confirmed(slot):
        view["status"] = "linked"        # someone picked it: that beats what the printer calls the material
    elif here and here[0] in pool:
        view["status"] = "assigned"      # still the same roll? asked after each reload
    else:
        view["status"] = "pick" if pool else "missing"
    return view


def rank(pool, estimate):
    # fullest first; the AMS estimate is too unreliable to sort by
    return [describe(s) for s in sorted(pool, key=lambda s: (-(s.get("remaining_weight") or 0), s["id"]))]


def auto_pick(cands, estimate, size):
    if len(cands) == 1:
        return cands[0]["id"]
    weights = {round(s.get("remaining_weight") or 0) for s in cands}
    if len(weights) == 1:                              # interchangeable
        return min(s["id"] for s in cands)
    return None


def build_state():
    spools = sm("/spool") or []
    learned = learn_tray_strings(spools)
    return [decide(s, spools, learned) for s in get_slots()], spools, learned


# --------------------------------------------------------------------------
# Actions (each records an undo entry)
# --------------------------------------------------------------------------
def _snapshot(s):
    return {"id": s["id"], "extra": s.get("extra") or {}, "location": s.get("location") or "",
            "remaining_weight": s.get("remaining_weight"), "comment": s.get("comment") or "",
            "filament_id": (s.get("filament") or {}).get("id"), "archived": bool(s.get("archived"))}


def record(kind, text, before, created=None, slot=None):
    with LOCK:
        aid = STATE["next_action"]
        STATE["next_action"] = aid + 1
        STATE["actions"].insert(0, {"id": aid, "t": int(time.time()), "kind": kind, "text": text,
                                    "slot": slot, "before": before, "created": created or [],
                                    "undone": False})
        del STATE["actions"][60:]
        save_state()
    log(f"[{kind}] {text}")
    return aid


def add_note(comment, note):
    comment = comment or ""
    return comment if note in comment else (comment + ("; " if comment else "") + note)


def drop_note(comment, note):
    return re.sub(r";?\s*" + re.escape(note) + r"[^;]*", "", comment or "").strip("; ").strip()


def link(slot_id, spool_id, kind="link", use_estimate_if_far=True):
    with LOCK:
        spools = sm("/spool") or []
        learned = learn_tray_strings(spools)
        slot = next((s for s in get_slots() if s["id"] == slot_id), None)
        spool = next((s for s in spools if s["id"] == int(spool_id)), None)
        if not slot or not spool:
            return {"ok": False, "error": "slot or spool not found"}
        if slot["empty"]:
            return {"ok": False, "error": f"{slot['label']} is empty now"}
        label = slot["label"]
        at = tray_string(label, learned)
        if not slot["uuid"] and not at:
            return {"ok": False, "error": f"Don't know how to address {label} yet. "
                    "Assign any spool there once in SpoolmanSync and spoolpick will learn it."}

        before, notes = [_snapshot(spool)], []
        # clear whoever is in this slot now
        for other in spools:
            if other["id"] == spool["id"]:
                continue
            if loc_key(other.get("location")) == loc_key(label) or (at and extra_get(other, "active_tray") == at):
                before.append(_snapshot(other))
                sm(f"/spool/{other['id']}", "PATCH",
                   {"extra": extra_merge(other, {"active_tray": ""}), "location": ""})
                notes.append(f"cleared #{other['id']}")

        patch, upd = {}, {}
        if slot["uuid"]:
            upd["tag"] = slot["uuid"]
        if at:
            upd["active_tray"] = at
            patch["location"] = f"{slot['printer']} - {label}"
        patch["extra"] = extra_merge(spool, upd)

        f = spool.get("filament") or {}
        if norm_hex(f.get("color_hex")) == PLACEHOLDER_HEX and slot["colour"] and not slot.get("unknown"):
            new_fid = resolve_placeholder(f, slot)
            if new_fid:
                patch["filament_id"] = new_fid
                patch["comment"] = drop_note(spool.get("comment"), UNRESOLVED_NOTE)
                notes.append(f"colour set to #{slot['colour']}")

        est = ams_estimate(slot)
        rw = spool.get("remaining_weight") or 0
        # The estimate is rough (57% on a sealed roll, 23% on an empty one) but beats a
        # stale full weight. Write it, mark it, and ask for a real weight.
        if use_estimate_if_far and est is not None and abs(rw - est) > AUTO_WEIGHT_GAP * slot["size"]:
            patch["remaining_weight"] = est
            patch["comment"] = add_note(patch.get("comment", spool.get("comment")), ESTIMATE_NOTE)
            notes.append(f"weight {round(rw)} g -> ~{est} g ({ESTIMATE_NOTE})")

        sm(f"/spool/{spool['id']}", "PATCH", patch)

        # Naming rule C: a Bambu filament added elsewhere ("Jade White") gets the
        # house name ("PLA Basic Jade White") and its bambu_code once the AMS tells us the line.
        fil_before = []
        if slot["uuid"] and slot["line"] and vendor_name(f) == BAMBU_VENDOR and "filament_id" not in patch:
            fpatch = {}
            want = house_name(slot["line"], f.get("name") or "")
            if want != f.get("name"):
                fpatch["name"] = want
                notes.append(f"renamed filament to '{want}'")
            if "bambu_code" in filament_fields() and not extra_get(f, "bambu_code") and slot["code"]:
                fpatch["extra"] = extra_merge(f, {"bambu_code": slot["code"]})
            if fpatch:
                fil_before.append({"id": f["id"], "name": f.get("name"), "extra": f.get("extra") or {}})
                sm(f"/filament/{f['id']}", "PATCH", fpatch)

        STATE.setdefault("confirmed", {})[slot_id] = slot_signature(slot)   # you (or auto) said which roll this is
        pr = STATE.get("print")
        if pr is not None:                             # mid-print swap: remember the roll order
            pr.setdefault("chains", {}).setdefault(slot_id, []).append(spool["id"])
            save_state()
        text = f"{label}: linked {f.get('name', '')}" + (f" ({', '.join(notes)})" if notes else "")
        aid = record(kind, text, before, slot=slot_id)
        if fil_before:
            with LOCK:
                STATE["actions"][0]["filaments_before"] = fil_before
                save_state()
        return {"ok": True, "message": text, "action": aid,
                "weigh": est is not None and abs(rw - est) > AUTO_WEIGHT_GAP * slot["size"],
                "spool_id": spool["id"]}


def resolve_placeholder(f, slot):
    """Find or create a filament like f but with the real colour."""
    hexv = slot["colour"]
    base = re.sub(r"\s*(Classic Pack|Pastel Pack|Pack)?\s*UNKNOWN\s*$", "", f.get("name") or "").strip()
    for g in sm("/filament") or []:
        if vendor_name(g) == vendor_name(f) and (g.get("material") or "") == (f.get("material") or "") \
                and norm_hex(g.get("color_hex")) == hexv and (g.get("name") or "").startswith(base):
            return g["id"]
    colour_name = db_colour_name(vendor_name(f), f.get("material"), hexv)
    payload = {k: f.get(k) for k in ("material", "density", "diameter", "weight", "spool_weight",
                                     "settings_extruder_temp", "settings_bed_temp") if f.get(k) is not None}
    payload.update(name=f"{base} {colour_name or '#' + hexv}".strip(), color_hex=hexv,
                   vendor_id=(f.get("vendor") or {}).get("id"))
    if "bambu_code" in filament_fields() and slot.get("code"):
        payload["extra"] = {"bambu_code": json.dumps(slot["code"])}
    return sm("/filament", "POST", payload)["id"]


def db_colour_name(manufacturer, material, hexv):
    best = None
    for e in external_filaments():
        if (e.get("manufacturer") or "").lower() == (manufacturer or "").lower() \
                and (e.get("material") or "").upper() == (material or "").upper() \
                and norm_hex(e.get("color_hex")) == hexv:
            best = e["name"]
            break
    return best


def weigh(spool_id, gross=None, use_estimate_slot=None, net=None):
    with LOCK:
        spool = sm(f"/spool/{int(spool_id)}")
        f = spool.get("filament") or {}
        if net is not None:                            # typed in: filament left, no spool
            net = max(0, round(float(net)))
            comment, how = drop_note(spool.get("comment"), ESTIMATE_NOTE), "entered"
        elif gross is not None:
            net = max(0, round(float(gross) - spool_tare(f)))
            comment, how = drop_note(spool.get("comment"), ESTIMATE_NOTE), f"scale {gross} g - tare {spool_tare(f):.0f} g"
        else:
            slot = next((s for s in get_slots() if s["id"] == use_estimate_slot), None)
            net = ams_estimate(slot) if slot else None
            if net is None:
                return {"ok": False, "error": "AMS has no estimate for this roll"}
            comment, how = add_note(spool.get("comment"), ESTIMATE_NOTE), "AMS estimate"
        before = [_snapshot(spool)]
        sm(f"/spool/{spool['id']}", "PATCH", {"remaining_weight": net, "comment": comment})
        text = f"{f.get('name', '')}: {round(spool.get('remaining_weight') or 0)} g -> {net} g ({how})"
        aid = record("weigh", text, before)
        return {"ok": True, "message": text, "action": aid}


def ensure_vendor(name):
    for v in sm("/vendor") or []:
        if v["name"].lower() == name.lower():
            return v["id"]
    return sm("/vendor", "POST", {"name": name})["id"]


def create(slot_id, external_id=None, manual=None):
    """Create a spool (from SpoolmanDB entry or manual fields), then link it."""
    with LOCK:
        if slot_id:
            slot = next((s for s in get_slots() if s["id"] == slot_id), None)
            if not slot or slot["empty"]:
                return {"ok": False, "error": "slot is empty"}
        else:                                          # shelf roll: create only, no link
            slot = {"id": "", "label": "shelf", "line": "", "code": "", "name": "", "uuid": "",
                    "material": "", "colour": "", "size": 1000.0, "remain": None}
        fields = filament_fields()
        if external_id:
            e = next((x for x in external_filaments() if x["id"] == external_id), None)
            if not e:
                return {"ok": False, "error": "SpoolmanDB entry not found"}
            vendor = e["manufacturer"]
            name = e["name"]
            if vendor == BAMBU_VENDOR and slot["line"]:
                name = house_name(slot["line"], name)
            fil = {"name": name, "material": e["material"], "density": e.get("density"),
                   "diameter": e.get("diameter") or 1.75, "weight": e.get("weight") or slot["size"],
                   "spool_weight": e.get("spool_weight"), "color_hex": norm_hex(e.get("color_hex")) or slot["colour"],
                   "settings_extruder_temp": e.get("extruder_temp"), "settings_bed_temp": e.get("bed_temp"),
                   "external_id": e["id"]}
        else:
            m = manual or {}
            if not (m.get("name") or slot["name"]):
                return {"ok": False, "error": "Give it a name first"}
            vendor = (m.get("vendor") or "Generic").strip()
            mat = (m.get("material") or slot["material"] or "PLA").upper()
            fil = {"name": (m.get("name") or slot["name"] or "Unknown").strip(), "material": mat,
                   "density": DENSITY.get(mat, 1.24), "diameter": 1.75,
                   "weight": float(m.get("weight") or slot["size"] or 1000),
                   "spool_weight": float(m["spool_weight"]) if m.get("spool_weight") else None,
                   "color_hex": norm_hex(m.get("colour") or slot["colour"]) or "808080"}
        fil = {k: v for k, v in fil.items() if v is not None}
        fil["vendor_id"] = ensure_vendor(vendor)
        if vendor == BAMBU_VENDOR and slot["code"] and "bambu_code" in fields:
            fil["extra"] = {"bambu_code": json.dumps(slot["code"])}

        fid = None
        for g in sm("/filament") or []:
            if (g.get("vendor") or {}).get("id") == fil["vendor_id"] and g.get("name") == fil["name"] \
                    and norm_hex(g.get("color_hex")) == fil["color_hex"]:
                fid = g["id"]
                break
        created = []
        if fid is None:
            fid = sm("/filament", "POST", fil)["id"]
            created.append(("filament", fid))
        est = ams_estimate(slot)
        size = fil.get("weight") or slot["size"]
        sp = sm("/spool", "POST", {"filament_id": fid, "initial_weight": size,
                                   "remaining_weight": est if est is not None else size,
                                   "comment": f"Added by spoolpick from {slot['label']}"
                                   + (f"; {ESTIMATE_NOTE}" if est is not None and est < size * 0.95 else "")})
        created.append(("spool", sp["id"]))
        if DRY_RUN:                                    # nothing really exists to link
            text = f"add {fil['name']} ({vendor})" + (f" and link it to {slot['label']}" if slot_id else "")
            return {"ok": True, "message": text}
        if not slot_id:
            text = f"added {fil['name']} ({vendor})"
            aid = record("add", text, [], created=created)
            return {"ok": True, "message": text, "action": aid}
        res = link(slot_id, sp["id"], kind="create", use_estimate_if_far=False)
        if res.get("ok"):
            with LOCK:
                STATE["actions"][0]["created"] = created
                STATE["actions"][0]["text"] = f"{slot['label']}: added + linked {fil['name']}"
                save_state()
            res["message"] = STATE["actions"][0]["text"]
        return res


def undo(action_id):
    with LOCK:
        act = next((a for a in STATE["actions"] if a["id"] == int(action_id)), None)
        if not act or act["undone"]:
            return {"ok": False, "error": "nothing to undo"}
        # Never put a roll back into a tray another roll has taken since. Spools this same
        # undo moves don't count: they're on their way out.
        mine = {snap["id"] for snap in act["before"]}
        others = [s for s in sm("/spool") or [] if s["id"] not in mine]
        shelved = []
        for snap in act["before"]:
            extra, location = snap["extra"] or {}, snap["location"]
            at = extra_get(snap, "active_tray")
            if (location or at) and any((location and loc_key(s.get("location")) == loc_key(location))
                                        or (at and extra_get(s, "active_tray") == at) for s in others):
                extra, location = extra_merge(snap, {"active_tray": ""}), ""
                shelved.append(snap["id"])
            payload = {"extra": extra, "location": location,
                       "remaining_weight": snap["remaining_weight"], "comment": snap["comment"],
                       "archived": snap.get("archived", False)}
            if snap.get("filament_id"):
                payload["filament_id"] = snap["filament_id"]
            sm(f"/spool/{snap['id']}", "PATCH", payload)
        for fb in act.get("filaments_before") or []:
            sm(f"/filament/{fb['id']}", "PATCH", {"name": fb["name"], "extra": fb["extra"]})
        for kind, oid in reversed(act.get("created") or []):
            try:
                sm(f"/{kind}/{oid}", "DELETE")
            except urllib.error.HTTPError as e:
                log(f"undo: could not delete {kind} {oid}: {e}")
        act["undone"] = True
        save_state()
        if shelved:
            log(f"undo: tray taken since, left on the shelf: {shelved}")
        return {"ok": True, "message": "Undone: " + act["text"] + (" (its tray has another roll now, so it's on the shelf)" if shelved else "")}


# --------------------------------------------------------------------------
# Notifications (with a picture of a spool in the roll's colour)
# --------------------------------------------------------------------------
_PNG_CACHE = {}


def spool_png(hexv, size=256, ss=3):
    """A spool seen face-on, filament in the given colour. Standard library only."""
    hexv = (hexv or "888888")[:6]
    fr, fg, fb = (int(hexv[i:i + 2], 16) for i in (0, 2, 4))
    lum = (0.299 * fr + 0.587 * fg + 0.114 * fb) / 255
    N = size * ss
    c = (N - 1) / 2
    R_FLANGE, R_FIL, R_HUB, R_HOLE = 0.49 * N, 0.43 * N, 0.20 * N, 0.075 * N
    acc = [0.0] * (size * size * 4)
    for y in range(N):
        dy = y - c
        light = 1.06 - 0.22 * (y / N)                       # lit from the top
        row = (y // ss) * size
        for x in range(N):
            dx = x - c
            d = math.hypot(dx, dy)
            if d > R_FLANGE or d < R_HOLE:
                continue
            if d > R_FIL:                                    # flange rim
                edge = (R_FLANGE - d) / (R_FLANGE - R_FIL)
                v = 58 + 30 * edge
                col = (v * light, (v + 3) * light, (v + 8) * light)
            elif d > R_HUB:                                  # wound filament
                t = (d - R_HUB) / (R_FIL - R_HUB)
                ring = 0.93 if int(d / (ss * 3.2)) % 2 else 1.0
                shade = light * ring * (0.88 + 0.12 * t)
                if lum > 0.85:                               # keep white visible
                    shade *= 0.94
                lift = (1 - lum) * (30 if ring == 1.0 else 16) * light   # winding lines show on dark rolls too
                col = (min(255, fr * shade + lift), min(255, fg * shade + lift), min(255, fb * shade + lift))
                if R_FIL - d < ss * 2.2 or d - R_HUB < ss * 2.2:   # crisp edges
                    col = tuple(v * 0.7 for v in col)
            else:                                            # hub
                t = (d - R_HOLE) / (R_HUB - R_HOLE)
                spoke = 0.9 if (int((math.atan2(dy, dx) + math.pi) / (math.pi / 3)) % 2) and t > 0.35 else 1.0
                v = (196 + 28 * t) * light * spoke
                col = (v, v + 2, v + 6)
            i = (row + x // ss) * 4
            acc[i] += col[0]; acc[i + 1] += col[1]; acc[i + 2] += col[2]; acc[i + 3] += 255
    n = ss * ss
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        for x in range(size):
            i = (y * size + x) * 4
            a = acc[i + 3]
            if a:
                raw += bytes((int(acc[i] * 255 / a), int(acc[i + 1] * 255 / a), int(acc[i + 2] * 255 / a), int(a / n)))
            else:
                raw += b"\0\0\0\0"
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def spool_picture(hexv):
    hexv = norm_hex(hexv) or "888888"
    if hexv not in _PNG_CACHE:
        _PNG_CACHE[hexv] = spool_png(hexv)
    return _PNG_CACHE[hexv]


def notify(title, message, slot_id, action=False, colour=None):
    if NOTIFY_URL:   # the HA dashboard; the card opens this tray's popup (or scrolls to "Check these")
        url = f"{NOTIFY_URL}{'&' if '?' in NOTIFY_URL else '?'}tray={urllib.parse.quote(slot_id)}"
    else:
        url = f"{PUBLIC_URL}/?slot={urllib.parse.quote(slot_id)}"
    level = NOTIFY_LEVEL_ACTION if action else NOTIFY_LEVEL
    log(f"notify ({level}): {title} | {message} | {url}")
    if DRY_RUN and not NOTIFY_IN_DRY_RUN:
        return
    if DRY_RUN:
        title = "[test] " + title
    domain, name = NOTIFY_SCRIPT.split(".", 1)
    tag = "spoolpick_" + slot_id.split(".")[-1]
    try:
        ha(f"/api/services/{domain}/{name}", "POST",
           {"title": title, "message": message, "url": url, "tag": tag,
            "level": level, "image": f"{PICTURE_URL}/spool/{norm_hex(colour)}.png" if norm_hex(colour) else ""})
    except Exception as e:
        log(f"notify failed: {e}")
        return
    with LOCK:
        alerts = STATE.setdefault("alerts", {})
        if action:
            alerts[tag] = slot_id          # open until it's sorted out, on any phone or anywhere else
        else:
            alerts.pop(tag, None)          # an FYI replaced it (same tag)
        save_state()


def clear_alerts():
    """Take answered alerts off every phone. An alert is answered when its tray no longer
    needs anyone (picked on another phone, on the card, the printer read the tag, emptied...)
    or, for the post-print one, when no check card is waiting."""
    alerts = dict(STATE.get("alerts") or {})
    if not alerts:
        return
    views, _, _ = build_state()
    status = {v["id"]: v["status"] for v in views}
    open_post = any(not x.get("done") and x["kind"] in ("untracked", "used_up") for x in STATE.get("post", []))
    domain, name = NOTIFY_SCRIPT.split(".", 1)
    for tag, slot_id in alerts.items():
        # a tray HA doesn't report (it's restarting) isn't answered: leave its alert alone
        waiting = open_post if slot_id == "post" else status.get(slot_id) in (None, "pick", "missing", "assigned", "unknown")
        if waiting:
            continue
        if not (DRY_RUN and not NOTIFY_IN_DRY_RUN):
            try:
                ha(f"/api/services/{domain}/{name}", "POST", {"message": "clear_notification", "tag": tag, "level": "passive"})
            except Exception as e:
                log(f"clearing {tag} failed: {e}")
                continue
        log(f"cleared alert {tag} from the phones")
        with LOCK:
            STATE.get("alerts", {}).pop(tag, None)
            save_state()


# --------------------------------------------------------------------------
# After a print: grams nobody was charged for, and rolls that ran out mid-print
# --------------------------------------------------------------------------
POST_PRINT_DELAY = int(_env("POST_PRINT_DELAY", "120"))   # let SpoolmanSync deduct first
UNTRACKED_MIN_G = float(_env("UNTRACKED_MIN_G", "1.0"))
USED_UP_G = float(_env("USED_UP_G", "30"))


def _ha_state(suffix):
    try:
        return ha(f"/api/states/{BAMBU_PREFIX}{suffix}")
    except Exception:
        return {"state": None, "attributes": {}}


RUNOUT_RE = re.compile(r"(AMS-HT|AMS) ([A-D]) [Ss]lot ([1-4]) filament has run out")


def runout_slots():
    """Trays the printer says ran out, from its HMS messages ('AMS-HT A Slot 1 filament has run out')."""
    try:
        a = ha(f"/api/states/{BAMBU_PREFIX.replace('sensor.', 'binary_sensor.', 1)}hms_errors").get("attributes") or {}
    except Exception:
        a = {}
    out = set()
    for k, v in a.items():
        m = RUNOUT_RE.search(str(v)) if k.endswith("-Error") else None
        if not m:
            continue
        unit, letter, n = m.group(1), "ABCD".index(m.group(2)) + 1, m.group(3)
        key = (f"ams_{letter}_tray_{n}" if unit == "AMS" else ("ams_ht_tray_1" if letter == 1 else f"ams_ht{letter}_tray_1"))
        out.add(BAMBU_PREFIX + key)
    return out


def print_started():
    views, spools, _ = build_state()
    with LOCK:
        STATE["print"] = {"t": int(time.time()), "task": _ha_state("task_name")["state"],
                          "used": {str(s["id"]): s.get("used_weight") or 0 for s in spools},
                          "rem": {str(s["id"]): s.get("remaining_weight") or 0 for s in spools},
                          "trays": {v["id"]: (v["current"] or {}).get("id") for v in views if v["status"] != "empty"}}
        save_state()
    log(f"print started: {STATE['print']['task']}")


def print_finished():
    with LOCK:
        p = STATE.pop("print", None)
        save_state()
    if not p:
        return
    status = (_ha_state("print_status")["state"] or "").lower()
    try:
        planned = float(_ha_state("print_weight")["state"])
    except (TypeError, ValueError):
        planned = None
    task = p.get("task") or "last print"
    split_lines = split_runouts(p, task)
    views, spools, _ = build_state()
    by_id = {s["id"]: s for s in spools}
    tracked = sum(max(0.0, (s.get("used_weight") or 0) - p["used"].get(str(s["id"]), s.get("used_weight") or 0))
                  for s in spools)
    now_trays = {v["id"]: (v["current"] or {}).get("id") for v in views if v["status"] != "empty"}
    changed = [sid for sid, old in p["trays"].items() if now_trays.get(sid) != old]
    items, lines = [], list(split_lines)

    # grams nobody was charged for (only a finished print has a trustworthy total)
    gap = round(planned - tracked, 1) if planned is not None and status == "finish" else 0
    log(f"print finished ({status}): {task}, planned {planned} g, tracked {tracked:.1f} g, swapped trays {changed}")
    if gap >= UNTRACKED_MIN_G:
        order = [now_trays.get(s) for s in changed] + [p["trays"].get(s) for s in changed] + \
                [v["current"]["id"] for v in views if v["status"] != "empty" and v.get("current")]
        seen, cands = set(), []
        for i in order:
            if i and i in by_id and i not in seen:
                seen.add(i)
                cands.append(describe(by_id[i]))
        unlinked = [v["label"] for v in views if v["status"] not in ("empty", "linked", "assigned")]
        items.append({"kind": "untracked", "grams": gap, "task": task, "spools": cands[:8], "unlinked": unlinked})
        lines.append(f"{gap} g not tracked")

    # A roll swapped out during a print: if the printer reported it ran out (HMS message),
    # or Spoolman has it near empty, archive it automatically. Otherwise ask.
    # Printer said a tray ran out but it still points at the old roll (the new one was
    # never identified): the old roll is still finished.
    for sid in p.get("runouts", []):
        old = by_id.get(p["trays"].get(sid))
        if sid in changed or not old or old.get("archived") or now_trays.get(sid) != old["id"]:
            continue
        d = describe(old)
        aid = archive_now(old, f"ran out during {task}")
        items.append({"kind": "archived", "task": task, "spool": d, "action": aid})
        lines.append(f"{d['name']} ran out and was archived")

    for sid in changed:
        old = by_id.get(p["trays"].get(sid))
        if not old:
            continue
        d = describe(old)
        if sid in set(p.get("runouts", [])) or (old.get("remaining_weight") or 0) <= USED_UP_G:
            aid = archive_now(old, f"ran out during {task}")
            items.append({"kind": "archived", "task": task, "spool": d, "action": aid})
            lines.append(f"{d['name']} ran out and was archived")
        else:
            items.append({"kind": "used_up", "task": task, "spool": d})
            lines.append(f"{spool_text(d)} was taken out mid-print - ran out?")

    if not items and not split_lines:
        return
    needs_you = [it for it in items if it["kind"] in ("untracked", "used_up")]
    with LOCK:
        post = STATE.setdefault("post", [])
        for it in items:
            it.update(id=STATE.get("next_post", 1), t=int(time.time()), done=None)
            STATE["next_post"] = it["id"] + 1
            post.insert(0, it)
        del post[20:]
        save_state()
    notify(f"Print done: {task}", ", ".join(lines) + (" - tap to sort it out." if needs_you else "."), "post",
           action=bool(needs_you),
           colour=((items[0].get("spool") or (items[0].get("spools") or [{}])[0]).get("colour") if items else None))


def split_runouts(p, task):
    """SpoolmanSync charges a tray's whole share to the spool linked at the end.
    If the tray went through several rolls, the earlier ones ran out: charge each
    what it had left (down to 0) and the last roll the rest."""
    lines = []
    for slot_id, linked in (p.get("chains") or {}).items():
        chain = []
        for i in [p["trays"].get(slot_id)] + linked:
            if i and (not chain or chain[-1] != i):
                chain.append(i)
        if len(chain) < 2:
            continue
        now = {i: sm(f"/spool/{i}") for i in chain}
        delta = {i: (now[i].get("used_weight") or 0) - p["used"].get(str(i), now[i].get("used_weight") or 0)
                 for i in chain}
        total = sum(delta.values())
        if any(delta[i] > 0.05 for i in chain[:-1]):
            # SpoolmanSync already charged the earlier rolls during the print (it deducts when
            # the printer switches trays), so the new roll's charge is right. The earlier rolls
            # ran out: whatever Spoolman still shows on them is gone.
            plan = {i: p["rem"].get(str(i), 0) for i in chain[:-1]}
            plan[chain[-1]] = delta[chain[-1]]
        else:
            # Everything landed on the roll linked at the end: give the earlier rolls what
            # they had left and the last roll the rest.
            plan, left = {}, total
            for i in chain[:-1]:
                c = min(p["rem"].get(str(i), 0), left)
                plan[i], left = c, left - c
            plan[chain[-1]] = left
        fix = [i for i in chain if abs(plan[i] - delta[i]) > 0.05]
        if not fix:
            continue
        with LOCK:
            before = [_snapshot(now[i]) for i in fix]
            for i in fix:
                sm(f"/spool/{i}", "PATCH", {"remaining_weight": round(p["rem"].get(str(i), 0) - plan[i], 2)})
            text = (f"{task}: split {total:.1f} g across the rolls in one tray: " +
                    ", ".join(f"#{i} {plan[i]:.1f} g" for i in chain))
            record("split", text, before, slot=slot_id)
        nm = lambda i: (now[i].get("filament") or {}).get("name") or "?"   # noqa: E731
        lines.append("split " + " + ".join(f"{nm(i)} {plan[i]:.0f} g" for i in chain))
    return lines


def removed_nearly_empty(slot):
    """A roll taken out between prints that Spoolman shows as nearly empty: probably tossed.
    Ask once (silently) whether to archive it; a roll with plenty left is ignored."""
    try:
        spools = sm("/spool") or []
    except Exception:
        return
    old = next((x for x in spools if loc_key(x.get("location")) == loc_key(slot["label"])), None)
    if not old or (old.get("remaining_weight") or 0) > USED_UP_G:
        return
    if any(it.get("spool", {}).get("id") == old["id"] and not it.get("done") for it in STATE.get("post", [])):
        return
    d = describe(old)
    with LOCK:
        it = {"kind": "removed_low", "task": slot["label"], "spool": d,
              "id": STATE.get("next_post", 1), "t": int(time.time()), "done": None}
        STATE["next_post"] = it["id"] + 1
        STATE.setdefault("post", []).insert(0, it)
        save_state()
    notify(f"{slot['label']}: roll removed", f"{d['name']} came out with about {d['remaining']} g left. "
           "Finished with it? Tap to archive it.", "post", colour=d["colour"])


LOW_G = float(_env("LOW_G", "100"))


def summary():
    """Compact status for Home Assistant: trays, what needs you, checks, recent actions, the print."""
    views, spools, _ = build_state()
    trays = []
    for v in views:
        trays.append({k: v.get(k) for k in ("id", "label", "status", "name", "material", "colour", "remain", "tagged")}
                     | {"current": v.get("current"), "candidates": len(v.get("candidates") or [])})
    needs = [t for t in trays if t["status"] in ("pick", "missing", "assigned", "unknown")]
    post = [x for x in STATE.get("post", []) if not x.get("done") and x["kind"] in ("untracked", "used_up", "removed_low")]
    low = [t["current"] for t in trays if t["current"] and t["status"] != "empty" and t["current"]["remaining"] <= LOW_G]
    st = _ha_state("print_status")["state"]
    pr = {"status": st, "task": _ha_state("task_name")["state"], "weight": _ha_state("print_weight")["state"],
          "progress": _ha_state("print_progress")["state"], "tracking": bool(STATE.get("print"))}
    return {"printer": BAMBU_PRINTER, "dry_run": DRY_RUN, "trays": trays, "needs_you": len(needs) + len(post),
            "needs": [t["label"] for t in needs], "checks": STATE.get("post", [])[:10], "open_checks": len(post),
            "low": low, "print": pr, "actions": STATE["actions"][:10], "page": PUBLIC_URL}


def _post_item(post_id):
    it = next((x for x in STATE.get("post", []) if x["id"] == int(post_id)), None)
    if not it or it.get("done"):
        raise ValueError("already handled")
    return it


def charge(post_id, spool_id):
    with LOCK:
        it = _post_item(post_id)
        spool = sm(f"/spool/{int(spool_id)}")
        before = [_snapshot(spool)]
        sm(f"/spool/{spool['id']}/use", "PUT", {"use_weight": it["grams"]})
        text = f"{it['grams']} g from {it['task']} charged to {(spool.get('filament') or {}).get('name', '')}"
        aid = record("charge", text, before)
        it["done"] = text
        save_state()
        return {"ok": True, "message": text, "action": aid}


def archive_now(spool, why):
    """Archive a spool that's finished; returns the undo action id."""
    with LOCK:
        before = [_snapshot(spool)]
        sm(f"/spool/{spool['id']}", "PATCH", {"archived": True, "remaining_weight": 0, "location": "",
                                              "extra": extra_merge(spool, {"active_tray": ""})})
        return record("archive", f"archived {(spool.get('filament') or {}).get('name', '')} ({why})", before)


def archive_spool(post_id, spool_id):
    with LOCK:
        it = _post_item(post_id)
        spool = sm(f"/spool/{int(spool_id)}")
        before = [_snapshot(spool)]
        sm(f"/spool/{spool['id']}", "PATCH", {"archived": True, "location": "",
                                              "extra": extra_merge(spool, {"active_tray": ""})})
        text = f"archived {(spool.get('filament') or {}).get('name', '')} (used up)"
        aid = record("archive", text, before)
        it["done"] = text
        save_state()
        return {"ok": True, "message": text, "action": aid}


def dismiss(post_id):
    with LOCK:
        it = _post_item(post_id)
        it["done"] = "dismissed"
        save_state()
        return {"ok": True, "message": "Dismissed"}


# --------------------------------------------------------------------------
# Watcher: notice slot changes, wait for SpoolmanSync, then act
# --------------------------------------------------------------------------
def handle_change(slot_id, sig, busy=False, waited=False):
    """Returns True to be called again later (a "?" roll the AMS may still be reading)."""
    views, _, _ = build_state()
    v = next((x for x in views if x["id"] == slot_id), None)
    if v:
        cur = f' current=#{v["current"]["id"]}' if v.get("current") else ""
        log(f'change {v["label"]}: {v["name"] or v["material"]} #{v["colour"]} -> {v["status"]}'
            f'{" auto=#" + str(v["auto"]) if v.get("auto") else ""}{cur} ({len(v["candidates"])} candidates)')
    if not v or v["status"] in ("empty", "linked"):
        return
    if v["status"] == "unknown" and not busy and not waited:
        return True                                     # idle: the AMS may still be reading the tag
    if STATE["notified"].get(slot_id) == sig:
        return
    STATE["notified"][slot_id] = sig
    save_state()
    what = v["name"] or v["material"]
    if v["status"] == "auto":
        res = link(slot_id, v["auto"], kind="auto")
        if res.get("ok"):
            extra = " Weight is an AMS guess, tap to weigh it." if res.get("weigh") else ""
            d = next((c for c in v["candidates"] if c["id"] == v["auto"]), {"id": v["auto"]})
            notify(f"{v['label']}: linked", f"Linked to {spool_text(d)}.{extra} Tap if that's wrong.", slot_id, colour=v['colour'])
        return
    if v["status"] == "pick":
        c = v["candidates"]
        top = "; ".join(spool_text(x) for x in c[:2]) + (f"; +{len(c) - 2} more" if len(c) > 2 else "")
        notify(f"{v['label']}: which spool?", f"{what} loaded. Could be: {top}. Tap to pick.", slot_id, action=True, colour=v['colour'])
    elif v["status"] == "assigned":
        notify(f"{v['label']}: same roll?", f"{what} loaded. Is it still {spool_text(v['current'])}? Tap to confirm or pick another.", slot_id, action=True, colour=v['colour'])
    elif v["status"] == "unknown":
        cur = f" If it's still {spool_text(v['current'])}, tap that." if v.get("current") else ""
        why = "A roll loaded during a print isn't read by the printer" if busy else "The printer couldn't read this roll"
        notify(f"{v['label']}: which roll?", f"{why}, so its usage can't be tracked until you pick it.{cur} Tap to pick.",
               slot_id, action=True)
    elif v["status"] == "missing":
        notify(f"{v['label']}: not in Spoolman", f"{what} loaded, but no spool like it is in Spoolman. Tap to add it.", slot_id, action=True, colour=v['colour'])


def watcher():
    seen, pending, waited = {}, {}, set()
    next_clear = 0
    first = True
    was_busy, post_due = None, None
    while True:
        try:
            slots = get_slots()
            busy = bambu_busy()
            now = time.time()
            if busy is not None:                       # None = HA hiccup, change nothing
                if busy and not was_busy and was_busy is not None and not STATE.get("print"):
                    print_started()
                if busy and was_busy is None and not STATE.get("print"):
                    log("started mid-print: no baseline, skipping the post-print check for this one")
                if not busy and STATE.get("print") and post_due is None:
                    post_due = now + POST_PRINT_DELAY  # print over (or ended while we were down)
                if busy:
                    post_due = None
                was_busy = busy
            pr = STATE.get("print")
            if busy and pr is not None:
                new = runout_slots() - set(pr.get("runouts", []))
                if new:
                    pr.setdefault("runouts", []).extend(sorted(new))
                    save_state()
                    log(f"printer reports run-out: {', '.join(sorted(new))}")
            if post_due and now >= post_due:
                post_due = None
                print_finished()
            for s in slots:
                sig = slot_signature(s)
                if first:
                    # catch up on anything loaded while spoolpick was down;
                    # handle_change skips slots already handled for this roll
                    seen[s["id"]] = sig
                    if sig:
                        pending[s["id"]] = (sig, now)
                    continue
                if sig != seen.get(s["id"]):
                    # mid-print changes count too: a run-out swap is exactly when
                    # the new roll must be linked, or its usage goes untracked
                    log(f'{s["label"]}: {"emptied" if not sig else "loaded " + (s["name"] or "?")}'
                        f'{" (during a print)" if busy and sig else ""}')
                    seen[s["id"]] = sig
                    if sig:
                        pending[s["id"]] = (sig, now + SETTLE_SECONDS)
                    else:
                        pending.pop(s["id"], None)
                    if not sig:
                        STATE.get("confirmed", {}).pop(s["id"], None)
                        STATE["notified"].pop(s["id"], None)
                        save_state()   # next roll here gets asked about, even if it looks identical
                        if busy is False and not STATE.get("print"):
                            removed_nearly_empty(s)
            first = False
            if STATE.get("alerts") and now >= next_clear:
                next_clear = now + 15
                clear_alerts()
            for sid, (sig, due) in list(pending.items()):
                if now >= due:
                    pending.pop(sid)
                    if seen.get(sid) == sig:
                        again = handle_change(sid, sig, busy=bool(busy), waited=sid in waited)
                        if again and sid not in waited:
                            waited.add(sid)
                            pending[sid] = (sig, now + UNKNOWN_WAIT)
                        elif not again:
                            waited.discard(sid)
        except Exception as e:
            log(f"watcher error: {e}")
        time.sleep(POLL_SECONDS)


# --------------------------------------------------------------------------
# Web
# --------------------------------------------------------------------------
def db_search(slot_id, q):
    slot = next((s for s in get_slots() if s["id"] == slot_id), None) or {}
    q = (q or "").lower().strip()
    rows = []
    for e in external_filaments():
        if slot.get("material") and (e.get("material") or "").upper() != slot["material"] and not q:
            continue
        if not slot and not q:
            continue                                   # shelf add: need search words
        if abs(float(e.get("diameter") or 1.75) - 1.75) > 0.05:
            continue                                   # all printers here are 1.75 mm
        if slot.get("uuid") and e.get("manufacturer") != BAMBU_VENDOR:
            continue
        hay = f'{e.get("manufacturer", "")} {e.get("name", "")} {e.get("material", "")}'.lower()
        if q and not all(w in hay for w in q.split()):
            continue
        rows.append((hex_dist(norm_hex(e.get("color_hex")), slot.get("colour") or ""), e))
    rows.sort(key=lambda r: r[0])
    return [{"id": e["id"], "name": e["name"], "vendor": e["manufacturer"], "material": e["material"],
             "colour": norm_hex(e.get("color_hex")), "weight": e.get("weight")} for _, e in rows[:25]]


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        raw = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _outside(self):
        # Anything that came through Cloudflare (the tunnel) carries these headers.
        # Outside requests may only fetch spool pictures; the page and actions are home-only.
        return any(self.headers.get(h) for h in ("CF-Ray", "CF-Connecting-IP", "CF-Visitor", "X-Forwarded-For"))

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if self._outside() and not re.fullmatch(r"/spool/[0-9A-Fa-f]{6}\.png", u.path):
            return self._send(404, json.dumps({"error": "not found"}))
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            m = re.fullmatch(r"/spool/([0-9A-Fa-f]{6})\.png", u.path)
            if m:
                return self._send(200, spool_picture(m.group(1)), "image/png")
            if u.path == "/api/summary":
                return self._send(200, json.dumps(summary()))
            if u.path == "/api/candidates":
                views, _, _ = build_state()
                v = next((x for x in views if x["id"] == qs.get("slot", [""])[0]), None)
                return self._send(200, json.dumps({"slot": v and {k: v[k] for k in ("id", "label", "status", "name", "material", "colour", "tagged")},
                                                   "candidates": (v or {}).get("candidates", []),
                                                   "current": (v or {}).get("current"),
                                                   "estimate": (v or {}).get("estimate")}))
            if u.path == "/api/state":
                views, _, _ = build_state()
                post = [dict(x) for x in STATE.get("post", []) if not x.get("done") or time.time() - x["t"] < 6 * 3600]
                for x in post:                         # a tray linked after the print: offer its spool first
                    if x["kind"] == "untracked" and not x.get("done"):
                        now = [v["current"] for v in views if v["label"] in x.get("unlinked", []) and v.get("current")]
                        ids = {c["id"] for c in now}
                        x["spools"] = now + [c for c in x["spools"] if c["id"] not in ids]
                        x["unlinked"] = [v["label"] for v in views
                                         if v["label"] in x.get("unlinked", []) and not v.get("current")]
                return self._send(200, json.dumps({"slots": views, "actions": STATE["actions"][:15], "post": post,
                                                   "dry_run": DRY_RUN, "spoolman": SPOOLMAN}))
            if u.path == "/api/db":
                return self._send(200, json.dumps(db_search(qs.get("slot", [""])[0], qs.get("q", [""])[0])))
            self._send(404, json.dumps({"error": "not found"}))
        except Exception as e:
            traceback.print_exc()
            self._send(500, json.dumps({"ok": False, "error": str(e)}))

    def do_POST(self):
        if self._outside():
            return self._send(404, json.dumps({"error": "not found"}))
        try:
            n = int(self.headers.get("Content-Length") or 0)
            d = json.loads(self.rfile.read(n) or b"{}")
            p = urllib.parse.urlparse(self.path).path
            if p == "/api/link":
                out = link(d["slot"], d["spool_id"])
            elif p == "/api/weigh":
                out = weigh(d["spool_id"], gross=d.get("gross"), use_estimate_slot=d.get("estimate_slot"),
                            net=d.get("net"))
            elif p == "/api/create":
                out = create(d["slot"], external_id=d.get("external_id"), manual=d.get("manual"))
            elif p == "/api/undo":
                out = undo(d["action"])
            elif p == "/api/charge":
                out = charge(d["post"], d["spool_id"])
            elif p == "/api/archive" and d.get("post") is None:     # "It's empty" on a tray card
                sp_ = sm(f"/spool/{int(d['spool_id'])}")
                aid = archive_now(sp_, "marked empty")
                out = {"ok": True, "message": f"archived {(sp_.get('filament') or {}).get('name', '')}", "action": aid}
            elif p == "/api/archive":
                out = archive_spool(d["post"], d["spool_id"])
            elif p == "/api/dismiss":
                out = dismiss(d["post"])
            else:
                return self._send(404, json.dumps({"error": "not found"}))
            self._send(200, json.dumps(out))
            threading.Thread(target=_clear_soon, daemon=True).start()   # answered here: clear the other phones
        except urllib.error.HTTPError as e:
            self._send(200, json.dumps({"ok": False, "error": f"HTTP {e.code}: {e.read().decode()[:300]}"}))
        except Exception as e:
            traceback.print_exc()
            self._send(200, json.dumps({"ok": False, "error": str(e)}))

    def log_message(self, *a):
        pass


def _clear_soon():
    try:
        clear_alerts()
    except Exception as e:
        log(f"clearing alerts: {e}")


def check():
    """Read-only report: what would spoolpick do with each slot right now."""
    views, _, learned = build_state()
    print(f"learned tray strings: {len(learned)}")
    for v in views:
        if v["status"] == "empty":
            continue
        cur = f' current=#{v["current"]["id"]} {v["current"]["name"]}' if v["current"] else ""
        print(f'{v["label"]:16} {v["name"]:18} #{v["colour"]} code={v["code"]:6} remain={v["remain"]} '
              f'est={v["estimate"]} -> {v["status"].upper()}{" auto=#" + str(v["auto"]) if v["auto"] else ""}{cur}')
        for c in v["candidates"][:4]:
            print(f'     cand #{c["id"]:3} {c["name"]:30} #{c["colour"]} {c["remaining"]} g {c["location"]}')


if __name__ == "__main__":
    load_state()
    if "--check" in sys.argv:
        DRY_RUN = True
        check()
        sys.exit(0)
    log(f"spoolpick :{PORT} spoolman={SPOOLMAN} ha={HA_URL} dry_run={DRY_RUN}")
    threading.Thread(target=watcher, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
