# sim_server.py — Marine Engineering Training Simulator v1.0 (GOLD)
# ─────────────────────────────────────────────────────────────────────
# GOLD BUILD: All 52 audit fixes applied.
# ─────────────────────────────────────────────────────────────────────
from __future__ import annotations
import argparse
import asyncio
from collections import deque
from contextlib import suppress
import http.server
import json
import logging
from pathlib import Path
import secrets
import sys
import threading
import time
from typing import Any, Dict, List, Optional
import urllib.parse
import webbrowser

from marine_simulator.core.simulation_engine import SimulationEngine
from marine_simulator.core.assessment_rules import register_module_rules, patch_base_module_inject_fault

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _BASE = Path(sys._MEIPASS)
else:
    _BASE = Path(__file__).resolve().parent

STATIC_DIR = _BASE / "web_ui"
LABS_DIR = _BASE / "labs"
EXAMS_DIR = _BASE / "exams"
VERSION = "2.3"
HOST = "127.0.0.1"
# FIX WINDOWS: Force UTF-8 output so Unicode chars work on any Windows console
import io as _io
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
elif hasattr(sys.stdout, 'buffer'):
    sys.stdout = _io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = _io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("mets")

# ── FIX #22: WebSocket max payload guard ──────────────────────────────────
MAX_WS_PAYLOAD = 256 * 1024  # 256 KB

# ── FIX #2: Auth token generated at startup ───────────────────────────────
_WS_AUTH_TOKEN: str = secrets.token_hex(16)

def bind_available(create, first_port):
    """Bind directly, without checking a port and releasing it before startup."""
    for port in (*range(first_port, first_port + 20), 0):
        try:
            return create(port)
        except OSError:
            if port == 0:
                raise


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(STATIC_DIR), **kw)

    def log_message(self, *a): pass
    def log_error(self, fmt, *a): log.warning("HTTP: " + fmt % a)

    def end_headers(self):
        # FIX #37: Security headers
        self.send_header("Content-Security-Policy",
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "script-src 'self' 'unsafe-inline'; "
            "connect-src 'self' ws://localhost:* ws://127.0.0.1:*; "
            "img-src 'self' data:;")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def send_head(self):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        if host not in {f"localhost:{port}", f"{HOST}:{port}"}:
            self.send_error(400, "Use the local simulator address")
            return None
        decoded = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if ".." in decoded or "\\" in decoded:
            self.send_error(403)
            return None
        if decoded == "/ws_port.js":
            import io

            ws_port = self.server.ws_port
            body = (
                f"window.METS_HTTP_PORT = {port};\n"
                f"window.METS_WS_PORT = {ws_port};\n"
                f"window.METS_WS_URL = 'ws://{HOST}:{ws_port}';\n"
                f"window.METS_AUTH_TOKEN = {json.dumps(_WS_AUTH_TOKEN)};\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return io.BytesIO(body)
        return super().send_head()


_ACTION_STATE_GUARDS = {
    ("boiler", "start_boiler"): lambda st, args: "Boiler already running" if st.get("running") else None,
    ("boiler", "stop_boiler"): lambda st, args: "Boiler already stopped" if not st.get("running") else None,
    ("oily_water_separator", "start_separator"): lambda st, args: "Separator already running" if st.get("running") else None,
    ("oily_water_separator", "stop_separator"): lambda st, args: "Separator already stopped" if not st.get("running") else None,
    ("oily_water_separator", "clean_separator"): lambda st, args: "Stop the separator before cleaning" if st["separator_running"] else None,
    ("refrigeration", "start_compressor"): lambda st, args: "Compressor already running" if st.get("compressor_running") else None,
    ("refrigeration", "stop_compressor"): lambda st, args: "Compressor already stopped" if not st.get("compressor_running") else None,
    ("fw_generator", "check_tubes"): lambda st, args: "Stop production before checking the tubes" if st["running"] else None,
    ("fw_generator", "start_production"): lambda st, args: "Restore ejector, tube integrity and heating before restarting" if not st["ejector_running"] or st["tube_condition"] < .8 or st["jw_temp_c"] <= 65 else None,
    ("boiler", "increase_firing"): lambda st, args: "Light the burner before increasing firing" if not st["flame_on"] else None,
    ("diesel_generator", "transfer_load"): lambda st, args: "Close CB2 before transferring load" if not st["dg2_cb_closed"] else None,
    ("steering_gear", "set_rudder_order"): lambda st, args: "Select manual steering after feedback loss" if not st["feedback_ok"] and not st["manual_mode"] else None,
}

MODULE_REGISTRY = {
    "boiler":               ("marine_simulator.modules.boiler.boiler_module",             "BoilerModule"),
    "oily_water_separator": ("marine_simulator.modules.oily_water_separator.ows_module",   "OWSModule"),
    "diesel_generator":     ("marine_simulator.modules.diesel_generator.dg_module",        "DGModule"),
    "refrigeration":        ("marine_simulator.modules.refrigeration.refrig_module",       "RefrigerationModule"),
    "fuel_separator":       ("marine_simulator.modules.fuel_separator.fsep_module",        "FuelSeparatorModule"),
    "hydrophore":           ("marine_simulator.modules.hydrophore.hydro_module",           "HydrophoreModule"),
    "fw_generator":         ("marine_simulator.modules.fw_generator.fwg_module",           "FWGModule"),
    "steering_gear":        ("marine_simulator.modules.steering_gear.steer_module",        "SteeringModule"),
    "fuel_conditioning":    ("marine_simulator.modules.fuel_conditioning.fcm_module",      "FCMModule"),
    "cooling_system":       ("marine_simulator.modules.cooling_system.csf_module",         "CoolingSystemModule"),
}

MODULE_CLASSES: Dict[str, type] = {}


def _load_modules():
    patch_base_module_inject_fault()
    for mid, (package, class_name) in MODULE_REGISTRY.items():
        cls = getattr(__import__(package, fromlist=[class_name]), class_name)
        register_module_rules(cls())
        MODULE_CLASSES[mid] = cls
    log.info("Engine ready - %d modules", len(MODULE_CLASSES))


class TrainingSession:
    """One independent virtual engine room for each browser connection."""

    def __init__(self):
        self.engine = SimulationEngine()
        self.modules = {mid: cls() for mid, cls in MODULE_CLASSES.items()}
        self.lab = None
        self.mode = "guided"
        self.exam = None
        self.alarms = deque(maxlen=200)
        self.active_alarms = {}
        self.acknowledged_alarms = set()
        self.hard_fail_sent = False
        self.timelines = {}
        for mid, module in self.modules.items():
            module.start()
            module.alarm_raised.connect(lambda aid, severity, module_id=mid: self.record_alarm(module_id, aid, severity))
            module.alarm_cleared.connect(lambda aid, _, module_id=mid: self.record_alarm(module_id, aid, 0))
            self.engine.register(module)

    def record_alarm(self, mid, alarm_id, severity):
        key = (mid, alarm_id)
        if self.active_alarms.get(key, 0) == severity:
            return
        if severity:
            self.active_alarms[key] = severity
        else:
            self.active_alarms.pop(key, None)
            self.acknowledged_alarms.discard(key)
        if self.lab == mid:
            self.alarms.append({"module": mid, "alarm_id": alarm_id, "severity": severity,
                                "tick": self.engine.tick_count, "ts": time.monotonic()})

    def reset_lab(self, mid):
        self.lab = mid
        self.modules[mid].reset()
        self.engine.sync_power()
        self.timelines.pop(mid, None)
        self.alarms.clear()
        self.active_alarms = {key: severity for key, severity in self.active_alarms.items() if key[0] != mid}
        self.acknowledged_alarms = {key for key in self.acknowledged_alarms if key[0] != mid}
        self.hard_fail_sent = False

    def inject_fault(self, mid, scenario_id):
        if not self.modules[mid].inject_fault(scenario_id):
            return False
        self.hard_fail_sent = False
        self.acknowledged_alarms = {key for key in self.acknowledged_alarms if key[0] != mid}
        self.engine.sync_power()
        _start_module_timeline(self, mid, scenario_id)
        return True

    def acknowledge_alarm(self, mid, alarm_id):
        candidates = [aid for module, aid in self.active_alarms
                      if module == mid and (mid, aid) not in self.acknowledged_alarms]
        alarm_id = alarm_id or next(iter(candidates), "")
        if alarm_id not in candidates:
            return "No matching active alarm to acknowledge"
        self.acknowledged_alarms.add((mid, alarm_id))
        self.modules[mid].acknowledge_alarm(alarm_id)
        return None


_lab_defs: Dict[str, dict] = {}

def _load_labs():
    if not LABS_DIR.exists():
        log.warning("labs/ not found at %s", LABS_DIR); return
    for p in sorted(LABS_DIR.glob("*.json")):
        try:
            d = json.loads(p.read_text("utf-8"))
            _lab_defs[d.get("module_id", p.stem)] = d
        except Exception as e:
            log.warning("Lab %s: %s", p.name, e)
    log.info("Labs: %d loaded", len(_lab_defs))

def _load_exams():
    _theory_exams.clear()
    _practical_exams.clear()
    theory_path = EXAMS_DIR / "theory.json"
    if theory_path.exists():
        try:
            data = json.loads(theory_path.read_text("utf-8"))
            exams = data.get("exams", []) if isinstance(data, dict) else data
            if isinstance(exams, dict):
                exams = [exams]
            for exam in exams:
                exam_id = exam.get("id", "")
                if exam_id:
                    _theory_exams[exam_id] = exam
        except Exception as e:
            log.warning("Theory exams: %s", e)
    practical_dir = EXAMS_DIR / "practical"
    if practical_dir.exists():
        for p in sorted(practical_dir.glob("*.json")):
            try:
                exam = json.loads(p.read_text("utf-8"))
                exam_id = exam.get("id", "")
                if exam_id:
                    _practical_exams[exam_id] = exam
            except Exception as e:
                log.warning("Practical exam %s: %s", p.name, e)
    log.info("Exams: theory=%d practical=%d", len(_theory_exams), len(_practical_exams))

def _theory_exam_summary(exam: dict) -> dict:
    return {
        "id": exam.get("id", ""),
        "title_en": exam.get("title_en", exam.get("id", "")),
        "title_ua": exam.get("title_ua", exam.get("title_en", exam.get("id", ""))),
        "pass_score_pct": int(exam.get("pass_score_pct", 70)),
        "time_limit_s": int(exam.get("time_limit_s", 1800)),
        "question_count": len(exam.get("questions", [])),
    }

def _practical_exam_summary(exam: dict) -> dict:
    return {
        "id": exam.get("id", ""),
        "title_en": exam.get("title_en", exam.get("id", "")),
        "title_ua": exam.get("title_ua", exam.get("title_en", exam.get("id", ""))),
        "module_id": exam.get("module_id", ""),
        "scenario_id": exam.get("scenario_id", ""),
        "pass_score_pct": int(exam.get("pass_score_pct", 75)),
        "time_limit_s": int(exam.get("time_limit_s", 900)),
        "steps_required": list(exam.get("steps_required", [])),
    }

def _build_exam_catalog(module_id: str = "") -> dict:
    practical = [_practical_exam_summary(ex) for ex in _practical_exams.values()]
    if module_id:
        practical = [ex for ex in practical if ex.get("module_id") == module_id]
    return {
        "type": "exam_catalog",
        "theory": [_theory_exam_summary(ex) for ex in _theory_exams.values()],
        "practical": practical,
    }

def _sanitize_theory_questions(exam: dict) -> List[dict]:
    clean = []
    for q in exam.get("questions", []):
        clean.append({
            "id": q.get("id", ""),
            "text_en": q.get("text_en", q.get("text", "")),
            "text_ua": q.get("text_ua", q.get("text_en", q.get("text", ""))),
            "choices": [{
                "id": c.get("id", ""),
                "text_en": c.get("text_en", c.get("text", "")),
                "text_ua": c.get("text_ua", c.get("text_en", c.get("text", ""))),
            } for c in q.get("choices", [])],
        })
    return clean

def _build_exam_session_payload(session: Optional[dict]) -> Optional[dict]:
    if not session:
        return None
    payload = {
        "kind": session.get("kind", ""),
        "exam_id": session.get("exam_id", ""),
        "title_en": session.get("title_en", session.get("exam_id", "")),
        "title_ua": session.get("title_ua", session.get("title_en", session.get("exam_id", ""))),
        "started_ts": round(session.get("started_ts", time.time()), 1),
        "deadline_ts": round(session.get("deadline_ts", time.time()), 1),
        "time_limit_s": int(session.get("time_limit_s", 0)),
        "pass_score_pct": int(session.get("pass_score_pct", 0)),
    }
    if session.get("kind") == "theory":
        payload["question_count"] = len(session.get("questions", []))
    if session.get("kind") == "practical":
        payload["module_id"] = session.get("module_id", "")
        payload["scenario_id"] = session.get("scenario_id", "")
        payload["steps_required"] = list(session.get("steps_required", []))
    return payload

def _grade_theory_exam(session: dict, answers: dict) -> dict:
    questions = session.get("questions", [])
    total = len(questions)
    correct = 0
    mistakes = []
    for q in questions:
        qid = q.get("id", "")
        expected = q.get("correct_option", "")
        given = answers.get(qid, "")
        if given == expected:
            correct += 1
        else:
            mistakes.append({
                "type": "wrong_answer",
                "question_id": qid,
                "expected": expected,
                "given": given,
            })
    score_pct = round((correct / total) * 100.0, 1) if total else 0.0
    timed_out = time.monotonic() >= session["deadline_monotonic"]
    if timed_out:
        mistakes.append({"type": "timeout", "time_limit_s": session.get("time_limit_s", 0)})
    result = "PASS" if score_pct >= session.get("pass_score_pct", 70) and not timed_out else "FAIL"
    return {
        "kind": "theory",
        "exam_id": session.get("exam_id", ""),
        "title_en": session.get("title_en", session.get("exam_id", "")),
        "title_ua": session.get("title_ua", session.get("title_en", session.get("exam_id", ""))),
        "score": score_pct,
        "result": result,
        "correct_answers": correct,
        "question_count": total,
        "mistakes": mistakes,
        "timeline": [{
            "event": "submitted",
            "ts": round(time.time(), 1),
            "answered": len([v for v in answers.values() if v]),
        }],
    }

def _grade_practical_exam(session: dict, state: dict, timeline_log: list) -> dict:
    proc = state.get("procedure") or {}
    report = dict(proc.get("report") or {})
    steps = proc.get("steps", []) or []
    done_steps = {s.get("step_id") for s in steps if s.get("done")}
    missing_required = [sid for sid in session.get("steps_required", []) if sid not in done_steps]
    score_pct = round(float(report.get("score_pct", proc.get("score_pct", 0.0))), 1)
    timed_out = time.monotonic() >= session["deadline_monotonic"]
    mistakes = list(report.get("mistakes", []))
    for sid in missing_required:
        mistakes.append({"type": "required_step_missing", "step_id": sid})
    if timed_out:
        mistakes.append({"type": "timeout", "time_limit_s": session.get("time_limit_s", 0)})
    timeline = list(report.get("timeline", []))
    if not timeline:
        timeline = list(timeline_log)
    if not timeline:
        timeline = list(proc.get("history", []))
    hard_fail = proc.get("hard_fail") or report.get("hard_fail")
    if hard_fail and not any(item.get("type") == "hard_fail" for item in mistakes):
        mistakes.append({"type": "hard_fail", "reason": proc.get("hard_fail_reason")})
    missing_critical = any(step.get("critical") and not step.get("done") for step in steps)
    valid_scenario = state.get("scenario_id") == session["scenario_id"]
    passed = (valid_scenario and not (timed_out or missing_required or missing_critical or hard_fail)
              and score_pct >= session["pass_score_pct"])
    result = "PASS" if passed else "FAIL"
    return {
        "kind": "practical",
        "exam_id": session.get("exam_id", ""),
        "title_en": session.get("title_en", session.get("exam_id", "")),
        "title_ua": session.get("title_ua", session.get("title_en", session.get("exam_id", ""))),
        "module_id": session.get("module_id", ""),
        "scenario_id": session.get("scenario_id", ""),
        "score": score_pct,
        "result": result,
        "mistakes": mistakes,
        "timeline": timeline,
        "elapsed_s": report.get("elapsed_s", 0.0),
        "steps_required": list(session.get("steps_required", [])),
        "missing_required": missing_required,
        "report": report,
    }

async def _finalize_practical_exam(w, run, state):
    session = run.exam
    if not session or session["kind"] != "practical":
        return
    run.exam = None
    timeline = run.timelines.get(session["module_id"], {}).get("log", [])
    await _ws_send(w, {"type": "exam_result", "result": _grade_practical_exam(session, state, timeline)})


def _get_scenario_def(module_id: str, scenario_id: str) -> dict:
    scenarios = _lab_defs.get(module_id, {}).get("scenarios", [])
    return next((sc for sc in scenarios if sc.get("id") == scenario_id), {})

def _start_module_timeline(run, module_id: str, scenario_id: str) -> None:
    scenario = _get_scenario_def(module_id, scenario_id)
    events = list(scenario.get("timeline") or [])
    run.timelines[module_id] = {
        "scenario_id": scenario_id,
        "start_tick": run.engine.tick_count,
        "events": events,
        "executed": set(),
        "log": [],
    }

def _apply_timeline_event(run, module_id: str, event: dict, elapsed_s: int) -> None:
    mod = run.modules.get(module_id)
    if mod is None:
        return
    action = event.get("action", "")
    ok = True
    note = event.get("note_en") or event.get("note") or event.get("message") or action
    if action == "inject_fault":
        scenario_id = event.get("scenario_id", "")
        ok = bool(scenario_id) and bool(mod.inject_fault(scenario_id))
    elif action == "command":
        cmd = event.get("command", "")
        args = event.get("args", [])
        fn = getattr(mod, cmd, None)
        if callable(fn) and not cmd.startswith("_"):
            try:
                fn(*args)
            except Exception:
                ok = False
        else:
            ok = False
    elif action == "note":
        ok = True
    else:
        ok = False
    run.timelines[module_id]["log"].append({
        "t": elapsed_s,
        "action": action,
        "ok": ok,
        "note": note,
    })

def _run_timeline_events(run) -> None:
    tick_now = run.engine.tick_count
    for mid, state in list(run.timelines.items()):
        elapsed_s = max(0, tick_now - state.get("start_tick", tick_now))
        for idx, event in enumerate(state.get("events", [])):
            if idx in state["executed"]:
                continue
            if int(event.get("t", 0)) <= elapsed_s:
                _apply_timeline_event(run, mid, event, elapsed_s)
                state["executed"].add(idx)

def _build_training_state(run, module_id: str, mode: str, state: dict) -> dict:
    timeline_state = run.timelines.get(module_id, {})
    proc = state.get("procedure") or {}
    report = proc.get("report")
    training_report = None
    if report:
        training_report = dict(report)
        training_report["timeline"] = list(timeline_state.get("log", []))
        training_report["mode"] = mode
    return {
        "mode": mode,
        "timeline": {
            "planned": len(timeline_state.get("events", [])),
            "executed": len(timeline_state.get("executed", set())),
            "log": list(timeline_state.get("log", [])),
        },
        "report": training_report,
    }

def _check_action_guard(module_id: str, action: str, args: list, state: dict) -> Optional[str]:
    if module_id != "diesel_generator" and not state.get("power_available", True) and action.startswith(("start_", "restore_", "relight_")):
        return "No power available. Restore power in the generator lab first"
    guard = _ACTION_STATE_GUARDS.get((module_id, action))
    return guard(state, args) if guard else None

def _check_physics_alarms(run):
    rules = (
        ("boiler", "SRV_BOILER_LOW_LEVEL", 3, "water_level_pct", lambda value: value < 20),
        ("boiler", "SRV_BOILER_HIGH_LEVEL", 2, "water_level_pct", lambda value: value > 80),
        ("fw_generator", "SRV_FWG_HIGH_SALINITY", 3, "salinity_ppm", lambda value: value > 5),
        ("fuel_separator", "SRV_FSEP_SLUDGE_FULL", 2, "sludge_level_pct", lambda value: value > 95),
    )
    for mid, aid, severity, key, alarm in rules:
        run.record_alarm(mid, aid, severity if alarm(run.modules[mid].get_state()[key]) else 0)


async def _ws_send(w: asyncio.StreamWriter, data: dict) -> bool:
    try:
        raw = json.dumps(data, allow_nan=False).encode()
        n   = len(raw)
        hdr = (bytes([0x81, n]) if n < 126 else
               bytes([0x81, 126]) + n.to_bytes(2, "big") if n < 65536 else
               bytes([0x81, 127]) + n.to_bytes(8, "big"))
        w.write(hdr + raw)
        await asyncio.wait_for(w.drain(), timeout=0.5)
        return True
    except (OSError, TimeoutError):
        w.close()
        return False

def _decode_frame(buf: bytes):
    if len(buf) < 2: return None, 0
    masked  = bool(buf[1] & 0x80)
    pay_len = buf[1] & 0x7F
    idx     = 2
    if pay_len == 126:
        if len(buf) < 4: return None, 0
        pay_len = int.from_bytes(buf[2:4], "big"); idx = 4
    elif pay_len == 127:
        if len(buf) < 10: return None, 0
        pay_len = int.from_bytes(buf[2:10], "big"); idx = 10
        # FIX #22: Reject oversized frames
        if pay_len > MAX_WS_PAYLOAD:
            return "__close__", len(buf)
    need = idx + (4 if masked else 0) + pay_len
    if len(buf) < need: return None, 0
    if masked:
        mask = buf[idx:idx+4]; idx += 4
        payload = bytes(buf[idx+i] ^ mask[i%4] for i in range(pay_len))
    else:
        payload = buf[idx:idx+pay_len]
    opcode = buf[0] & 0x0F
    if opcode == 8: return "__close__", need
    if opcode == 9: return "__ping__",  need
    try:    return payload.decode(), need
    except: return None, need

def _ws_upgrade(raw: bytes, origins):
    import base64, hashlib
    txt = raw.decode("utf-8", errors="replace")
    lines = txt.split("\r\n")
    if lines[0] != "GET / HTTP/1.1":
        return b""
    headers = {name.strip().lower(): value.strip() for name, _, value in
               (line.partition(":") for line in lines[1:] if ":" in line)}
    if headers.get("origin") not in origins or headers.get("upgrade", "").lower() != "websocket":
        return b""
    if headers.get("sec-websocket-version") != "13":
        return b""
    key = headers.get("sec-websocket-key", "")
    try:
        if len(base64.b64decode(key, validate=True)) != 16:
            return b""
    except ValueError:
        return b""
    acc = base64.b64encode(hashlib.sha1(
        (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n").encode()

_theory_exams: Dict[str, dict] = {}
_practical_exams: Dict[str, dict] = {}

COMMON_ACTIONS = {"identify_fault", "log_fault_entry", "notify_bridge"}
MODULE_ACTIONS = {
    "boiler": {"start_boiler", "stop_boiler", "secure_fuel", "purge_furnace",
               "relight_burner", "start_standby_pump", "increase_firing"},
    "oily_water_separator": {"start_separator", "stop_separator", "switch_recirculate",
                             "switch_overboard", "restore_heater", "clean_separator"},
    "diesel_generator": {"start_dg", "stop_dg", "close_breaker", "open_breaker",
                         "sync_dg2", "transfer_load"},
    "refrigeration": {"start_compressor", "stop_compressor", "increase_cooling",
                      "check_condenser", "isolate_leak"},
    "fuel_separator": {"switch_standby", "restore_heating", "discharge_sludge"},
    "hydrophore": {"start_pump", "stop_pump", "recharge_air", "reduce_demand"},
    "fw_generator": {"start_production", "stop_production", "restore_ejector", "check_tubes", "increase_jw_temp"},
    "steering_gear": {"start_pump", "stop_pump", "switch_manual", "inform_bridge",
                      "isolate_leak", "set_rudder_order"},
    "fuel_conditioning": {"restore_heating", "start_pump", "bypass_viscometer"},
    "cooling_system": {"start_pump", "stop_pump", "clean_hx", "reset_pump_trip"},
}


def _valid_action_args(mid, action, args):
    if action == "set_rudder_order":
        return len(args) == 1 and type(args[0]) in (int, float) and -35 <= args[0] <= 35
    if action in {"start_dg", "stop_dg", "close_breaker", "open_breaker"} or (
        mid in {"hydrophore", "steering_gear", "cooling_system"}
        and action in {"start_pump", "stop_pump", "reset_pump_trip"}
    ):
        if not args:
            return True
        if len(args) != 1:
            return False
        if mid == "cooling_system":
            return args[0] in ("P1", "P2")
        return type(args[0]) is int and args[0] in (1, 2)
    return not args


async def _error(w, message):
    await _ws_send(w, {"type": "error", "message": message})


async def _send_lab_started(w, run):
    mid = run.lab
    await _ws_send(w, {"type": "lab_started", "module": mid, "module_id": mid,
                      "lab_def": _lab_defs[mid], "training_mode": run.mode})
    await _ws_send(w, _build_exam_catalog(mid))


async def _hello(w, run):
    await _ws_send(w, {"type": "connected", "server": f"METS v{VERSION}", "training_mode": run.mode})
    await _ws_send(w, {"type": "lab_list", "labs": [
        {"id": mid, "module_id": mid, "lab_no": i,
         "name_en": d.get("title_en", ""), "name_ua": d.get("title_ua", ""),
         "gauges": d.get("gauges", []), "scenarios": d.get("scenarios", [])}
        for i, (mid, d) in enumerate(_lab_defs.items(), start=1)
    ]})
    await _ws_send(w, _build_exam_catalog())


async def _tick_loop(w, run):
    while not w.is_closing():
        await asyncio.sleep(1)
        if run.lab:
            run.engine.tick()
            _check_physics_alarms(run)
            _run_timeline_events(run)
            mid = run.lab
            state = run.modules[mid].get_state()
            state["blocked_controls"] = {
                action: reason for action in sorted(MODULE_ACTIONS[mid])
                if (reason := _check_action_guard(mid, action, [], state))
            }
            procedure = state.get("procedure") or {}
            exam = run.exam
            alarms = list(run.alarms)
            run.alarms.clear()
            await _ws_send(w, {
                "type": "telemetry", "module_id": mid, "module": mid,
                "tick": run.engine.tick_count, "data": state,
                "training_mode": run.mode, "training": _build_training_state(run, mid, run.mode, state),
                "alarms": alarms,
            })
            if run.lab != mid:
                continue
            if procedure.get("hard_fail") and not run.hard_fail_sent:
                run.hard_fail_sent = True
                await _ws_send(w, {"type": "hard_fail", "module": mid,
                                  "reason": procedure.get("hard_fail_reason")})
            if exam and run.exam is exam and exam["kind"] == "practical" and (
                procedure.get("report") or procedure.get("hard_fail")
                or time.monotonic() >= exam["deadline_monotonic"]
            ):
                await _finalize_practical_exam(w, run, state)
        if run.exam and run.exam["kind"] == "theory" and time.monotonic() >= run.exam["deadline_monotonic"]:
            await _submit_theory(w, run, {})


async def _start_exam(w, run, kind, exam_id):
    catalog = {"theory": _theory_exams, "practical": _practical_exams}.get(kind)
    exam = catalog.get(exam_id) if catalog is not None else None
    if not exam:
        await _error(w, "Unknown exam")
        return
    if kind == "practical":
        mid = exam["module_id"]
        run.reset_lab(mid)
        if not run.inject_fault(mid, exam["scenario_id"]):
            await _error(w, "Could not start the practical scenario")
            return
    limit = exam["time_limit_s"]
    now = time.time()
    run.exam = {**exam, "kind": kind, "exam_id": exam_id, "started_ts": now,
                "deadline_ts": now + limit, "deadline_monotonic": time.monotonic() + limit}
    run.mode = "exam"
    payload = _build_exam_session_payload(run.exam)
    await _ws_send(w, {"type": "mode_ack", "mode": run.mode})
    if kind == "theory":
        payload["questions"] = _sanitize_theory_questions(exam)
        await _ws_send(w, {"type": "theory_exam_started", "exam": payload})
    else:
        await _send_lab_started(w, run)
        await _ws_send(w, {"type": "practical_exam_started", "ok": True, "exam": payload})


async def _submit_theory(w, run, answers):
    exam = run.exam
    run.exam = None
    await _ws_send(w, {"type": "exam_result", "result": _grade_theory_exam(exam, answers)})


async def _dispatch(w, msg, run):
    try:
        cmd = json.loads(msg)
    except ValueError:
        return
    if not isinstance(cmd, dict):
        return
    kind = cmd.get("type")
    if not isinstance(kind, str):
        return
    token = cmd.get("auth_token")
    if not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(token, _WS_AUTH_TOKEN):
        await _error(w, "Unauthorized")
        return
    if kind in ("hello", "connect"):
        await _hello(w, run)
        return
    if kind == "get_exam_catalog":
        await _ws_send(w, _build_exam_catalog(run.lab or ""))
        return

    if kind == "submit_theory_exam":
        answers = cmd.get("answers")
        if not run.exam or run.exam["kind"] != "theory":
            await _error(w, "No active theory exam")
        elif not isinstance(answers, dict) or any(not isinstance(value, str) for value in answers.values()):
            await _error(w, "Invalid theory answers")
        else:
            await _submit_theory(w, run, answers)
        return
    if kind == "submit_practical_exam":
        if run.exam and run.exam["kind"] == "practical":
            await _finalize_practical_exam(w, run, run.modules[run.lab].get_state())
        else:
            await _error(w, "No active practical exam")
        return

    mid = cmd.get("lab_id") or cmd.get("module_id") or cmd.get("module") or run.lab
    action = cmd.get("action", "") if kind == "command" else kind
    args = cmd.get("args", []) if kind == "command" else []
    if not isinstance(action, str) or not isinstance(args, list):
        await _error(w, "Invalid control command")
        return
    if run.exam and (kind in {"select_lab", "start_exam", "set_mode", "start_guided"}
                     or action in {"reset", "inject_fault"}
                     or run.exam["kind"] == "theory"):
        await _error(w, "Finish the active exam first")
        return
    if kind == "start_exam" and ("exam_id" in cmd or "exam_kind" in cmd):
        exam_id = cmd.get("exam_id")
        exam_kind = cmd.get("exam_kind", "practical")
        if isinstance(exam_id, str) and isinstance(exam_kind, str):
            await _start_exam(w, run, exam_kind, exam_id)
        else:
            await _error(w, "Invalid exam selection")
        return
    if kind in {"set_mode", "start_exam", "start_guided"}:
        desired = {"start_exam": "exam", "start_guided": "guided"}.get(kind, cmd.get("mode"))
        run.mode = "exam" if desired == "exam" else "guided"
        await _ws_send(w, {"type": "mode_ack", "mode": run.mode})
        return
    if not isinstance(mid, str) or mid not in run.modules:
        await _error(w, "Select a valid laboratory")
        return
    if kind == "select_lab":
        run.reset_lab(mid)
        await _send_lab_started(w, run)
        return
    if mid != run.lab:
        await _error(w, "Command does not match the active laboratory")
        return
    if kind not in {"command", "inject_fault", "reset", "ack_alarm"}:
        await _error(w, "Unknown command")
        return

    mod = run.modules[mid]
    if action == "reset" and not args:
        run.reset_lab(mid)
        await _ws_send(w, {"type": "reset_ack", "module": mid})
    elif action == "inject_fault":
        scenario_id = cmd.get("scenario_id") if kind == "inject_fault" else (args[0] if len(args) == 1 else None)
        scenario_id = scenario_id if isinstance(scenario_id, str) else ""
        ok = bool(scenario_id) and run.inject_fault(mid, scenario_id)
        await _ws_send(w, {"type": "fault_injected", "module": mid,
                          "scenario_id": scenario_id, "ok": ok})
    elif action in {"ack_alarm", "acknowledge_alarm"}:
        alarm_id = cmd.get("alarm_id", "") if kind == "ack_alarm" else (args[0] if args else "")
        if len(args) > 1 or not isinstance(alarm_id, str):
            await _error(w, "Invalid alarm")
        else:
            problem = run.acknowledge_alarm(mid, alarm_id)
            if problem:
                await _error(w, problem)
            else:
                await _ws_send(w, {"type": "alarm_ack", "module": mid,
                                  "alarm_id": mod.get_state()["procedure"]["last_acked_alarm_id"]})
    elif action not in (COMMON_ACTIONS | MODULE_ACTIONS[mid]) or not _valid_action_args(mid, action, args):
        await _error(w, "Unknown control or invalid arguments")
    else:
        problem = _check_action_guard(mid, action, args, mod.get_state())
        if problem:
            await _error(w, problem)
            return
        getattr(mod, action)(*args)
        state = mod.get_state()
        if run.exam and state["procedure"].get("hard_fail"):
            await _finalize_practical_exam(w, run, state)


async def _handle_client(r, w, origins):
    tick_task = None
    try:
        header = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=5)
        response = _ws_upgrade(header, origins)
        if not response:
            return
        w.write(response)
        await w.drain()
        run = TrainingSession()
        await _hello(w, run)
        tick_task = asyncio.create_task(_tick_loop(w, run))
        buf = b""
        while chunk := await r.read(4096):
            buf += chunk
            if len(buf) > MAX_WS_PAYLOAD * 2:
                return
            while buf:
                message, consumed = _decode_frame(buf)
                if not consumed:
                    break
                buf = buf[consumed:]
                if message == "__close__":
                    return
                if message == "__ping__":
                    w.write(b"\x8a\x00")
                    await w.drain()
                elif message:
                    await _dispatch(w, message, run)
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        if tick_task is not None:
            tick_task.cancel()
            with suppress(asyncio.CancelledError):
                await tick_task
        w.close()
        with suppress(OSError):
            await w.wait_closed()


async def _serve(no_browser):
    with bind_available(lambda port: http.server.ThreadingHTTPServer((HOST, port), _QuietHandler), 8080) as httpd:
        http_port = httpd.server_port
        origins = {f"http://{host}:{http_port}" for host in (HOST, "localhost")}
        for port in (*range(8765, 8785), 0):
            try:
                server = await asyncio.start_server(lambda r, w: _handle_client(r, w, origins), HOST, port, limit=16384)
                break
            except OSError:
                if port == 0:
                    raise
        async with server:
            httpd.ws_port = server.sockets[0].getsockname()[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="mets-http")
            thread.start()
            url = f"http://{HOST}:{http_port}"
            print(f"METS v{VERSION}  {url}", flush=True)
            if not no_browser:
                threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
            try:
                await server.serve_forever()
            finally:
                httpd.shutdown()
                thread.join()


def main():
    parser = argparse.ArgumentParser(description="METS Marine Engineering Training Simulator")
    parser.add_argument("--no-browser", action="store_true", help="Start the server without opening a browser")
    args = parser.parse_args()
    _load_modules()
    _load_labs()
    _load_exams()
    if set(_lab_defs) != set(MODULE_CLASSES):
        parser.exit(1, "Laboratory definitions do not match the simulation modules\n")
    try:
        asyncio.run(_serve(args.no_browser))
    except KeyboardInterrupt:
        print("METS stopped.")


if __name__ == "__main__":
    main()
