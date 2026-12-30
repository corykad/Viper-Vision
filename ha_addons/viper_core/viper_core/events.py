import asyncio
import logging
import queue
import random
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html import escape

from . import live
from . import tts, vision
from .features import feature_for_event
from .fridge_entities import (FRIDGE_DOOR, FREEZER_DOOR, ICE_MAKER, FILTER_USAGE,
                              FRIDGE_TEMPERATURE, FREEZER_TEMPERATURE)


LOGGER = logging.getLogger(__name__)


class EventProcessor:
    def __init__(self, config, ha_client, control_state=None):
        self.config = config
        self.ha = ha_client
        self.control_state = control_state
        self.recent_events = []
        self.last_event_by_key = {}
        self._dedupe_lock = threading.Lock()
        self._fridge_repair_suppress_until = 0
        self._fridge_repair_times = []
        self._fridge_repair_lock = threading.Lock()
        self._ring_talk_probe_lock = threading.Lock()
        self._ring_agent_lock = threading.Lock()
        self._ring_agent_sessions = {}
        self._motion_capture_stop = {door: threading.Event() for door in ("front", "back")}
        self._gpt_live_motion_lock = threading.Lock()
        self._gpt_live_motion_active = {}
        self._gpt_live_motion_last_started = {}
        self._gpt_live_motion_last_event_id = {}
        self._gpt_live_motion_status = {
            door: self._default_gpt_live_motion_status(door) for door in ("front", "back")
        }
        self._visual_context_lock = threading.Lock()
        self._visual_context = {}
        self.fridge_health = {"stale": False, "message": "Not checked yet."}

    @staticmethod
    def _default_gpt_live_motion_status(door):
        return {
            "door": door,
            "active": False,
            "session_id": "",
            "outcome": "idle",
            "reason": "",
            "message": "No GPT Live motion narration has run yet.",
            "voice": "marin",
            "started_at": None,
            "completed_at": None,
            "session_duration_seconds": None,
            "video_duration_seconds": None,
            "video_frames_sent": 0,
            "video_packets_sent": 0,
            "openai_close_confirmed": None,
        }

    def _is_ring_agent_active(self):
        with self._ring_agent_lock:
            return bool(self._ring_agent_sessions)

    def gpt_live_motion_status(self):
        settings = self.control_state.state.get("settings", {}) if self.control_state else {}
        cooldown = max(30, min(600, int(settings.get("openai_live_motion_cooldown_seconds") or 90)))
        voice = str(settings.get("openai_live_motion_voice") or "marin").strip().lower()
        now = time.monotonic()
        with self._gpt_live_motion_lock:
            result = {}
            for door in ("front", "back"):
                entry = dict(self._gpt_live_motion_status.get(door) or self._default_gpt_live_motion_status(door))
                last_started = self._gpt_live_motion_last_started.get(door)
                remaining = max(0, int(cooldown - (now - last_started))) if last_started is not None else 0
                entry["enabled"] = bool(settings.get(f"{door}_door_gpt_live_motion_enabled", False))
                entry["active"] = door in self._gpt_live_motion_active
                entry["configured_voice"] = voice
                entry["cooldown_seconds"] = cooldown
                entry["cooldown_remaining_seconds"] = remaining
                result[door] = entry
            return result

    def stop_gpt_live_motion(self, door=None, reason="stopped_by_user"):
        doors = [door] if door in ("front", "back") else ["front", "back"]
        stopped = False
        with self._gpt_live_motion_lock:
            for item in doors:
                active = self._gpt_live_motion_active.get(item)
                if not active:
                    continue
                if not active.get("stop_reason"):
                    active["stop_reason"] = reason
                active["stop_event"].set()
                active["command_queue"].put({"command": "stop", "reason": reason, "timestamp": int(time.time())})
                LOGGER.info("Stop requested for %s door GPT Live motion narration (%s).", item, reason)
                stopped = True
        return stopped

    def ring_agent_status(self):
        with self._ring_agent_lock:
            return {
                door: {"active": door in self._ring_agent_sessions,
                       "stop_requested": (self._ring_agent_sessions[door]["stop_event"].is_set()
                                          if door in self._ring_agent_sessions else False),
                       "started_at": (self._ring_agent_sessions[door]["started_at"]
                                      if door in self._ring_agent_sessions else None)}
                for door in ("front", "back")
            }

    def stop_ring_agent(self, door):
        with self._ring_agent_lock:
            session = self._ring_agent_sessions.get(door)
            if session:
                session["stop_event"].set()
                LOGGER.info("Stop requested for %s door visitor agent.", door)
            return bool(session)

    def _agent_visual_context(self, door):
        with self._visual_context_lock:
            item = self._visual_context.get(door)
        if item and time.time() - item[0] <= 45:
            return item
        return None

    def _record_gpt_live_motion_skip(self, door, reason, message, duplicate=False):
        now_epoch = int(time.time())
        with self._gpt_live_motion_lock:
            entry = dict(self._gpt_live_motion_status.get(door) or self._default_gpt_live_motion_status(door))
            entry.update({
                "outcome": "skipped",
                "reason": reason,
                "message": message,
                "completed_at": now_epoch,
            })
            self._gpt_live_motion_status[door] = entry
        LOGGER.info("GPT Live motion (%s): %s [%s]", door, message, reason)
        return self._record("doorbell_gpt_live_motion", {"door": door, "outcome": "skipped", "reason": reason},
                            True, message, duplicate=duplicate)

    def _start_gpt_live_motion(self, door, payload, effective_config, settings):
        from . import openai_live

        if self._is_ring_agent_active():
            return self._record_gpt_live_motion_skip(
                door, "visitor_agent_active",
                f"Skipped {_door_label(door).lower()} GPT Live motion narration: Ring visitor agent is active.",
                duplicate=True,
            )
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record_gpt_live_motion_skip(
                door, "global_mute",
                f"Skipped {_door_label(door).lower()} GPT Live motion narration: global mute is on.",
            )
        if not self.ha.available():
            return self._record_gpt_live_motion_skip(
                door, "ha_unavailable",
                f"Skipped {_door_label(door).lower()} GPT Live motion narration: Home Assistant is unavailable.",
            )
        openai_key = str(getattr(effective_config, "openai_api_key", "") or "").strip()
        if not openai_key:
            return self._record_gpt_live_motion_skip(
                door, "missing_openai_key",
                f"Skipped {_door_label(door).lower()} GPT Live motion narration: OpenAI API key is not configured.",
            )
        camera = str(getattr(effective_config, f"{door}_door_camera_entity", "") or "").strip()
        if getattr(effective_config, f"{door}_door_video_source", "") != "ring_native" or not camera:
            return self._record_gpt_live_motion_skip(
                door, "camera_unavailable",
                f"Skipped {_door_label(door).lower()} GPT Live motion narration: native Ring camera is not configured.",
            )
        if self.control_state:
            targets = self.control_state.speaker_targets("doorbell")
            if not (targets.get("ha") or targets.get("sonos")):
                return self._record_gpt_live_motion_skip(
                    door, "no_live_speakers",
                    f"Skipped {_door_label(door).lower()} GPT Live motion narration: no enabled Home Assistant or Sonos doorbell speaker is available for live audio.",
                )
        motion_id = str(payload.get("motion_id") or "").strip()
        duration_seconds = max(15, min(60, int(getattr(effective_config, "openai_live_motion_seconds", openai_live.MOTION_DURATION_SECONDS) or openai_live.MOTION_DURATION_SECONDS)))
        cooldown = max(30, min(600, int(getattr(effective_config, "openai_live_motion_cooldown_seconds", 90) or 90)))
        voice = str(getattr(effective_config, "openai_live_motion_voice", "marin") or "marin").strip().lower()
        if voice not in openai_live.VOICES:
            voice = "marin"
        now_mono = time.monotonic()
        now_epoch = int(time.time())
        with self._gpt_live_motion_lock:
            if motion_id and self._gpt_live_motion_last_event_id.get(door) == motion_id:
                duplicate_reason = "duplicate_motion_event"
                duplicate_msg = f"Skipped duplicate {_door_label(door).lower()} GPT Live motion event."
                skip = (duplicate_reason, duplicate_msg)
            elif self._gpt_live_motion_active:
                active_doors = ", ".join(sorted(self._gpt_live_motion_active))
                skip = (
                    "already_running",
                    f"Skipped {_door_label(door).lower()} GPT Live motion narration: already running for {active_doors} door.",
                )
            else:
                last_started = self._gpt_live_motion_last_started.get(door)
                if last_started is not None and now_mono - last_started < cooldown:
                    remaining = max(1, int(cooldown - (now_mono - last_started)))
                    skip = (
                        "cooldown_active",
                        f"Skipped {_door_label(door).lower()} GPT Live motion narration: cooldown active ({remaining}s remaining of {cooldown}s).",
                    )
                else:
                    skip = None
            if skip is None:
                session_id = live.create_live_session(door)
                command_queue = queue.Queue()
                stop_event = threading.Event()
                self._gpt_live_motion_last_started[door] = now_mono
                if motion_id:
                    self._gpt_live_motion_last_event_id[door] = motion_id
                self._gpt_live_motion_active[door] = {
                    "session_id": session_id,
                    "command_queue": command_queue,
                    "stop_event": stop_event,
                    "started_at": now_epoch,
                    "stop_reason": "",
                }
                self._gpt_live_motion_status[door] = {
                    "door": door,
                    "active": True,
                    "session_id": session_id,
                    "outcome": "running",
                    "reason": "motion_detected",
                    "message": f"{_door_label(door)} GPT Live motion narration ({duration_seconds}s) started with voice {voice}.",
                    "voice": voice,
                    "started_at": now_epoch,
                    "completed_at": None,
                    "session_duration_seconds": None,
                    "video_duration_seconds": None,
                    "video_frames_sent": 0,
                    "video_packets_sent": 0,
                    "openai_close_confirmed": None,
                }
        if skip is not None:
            return self._record_gpt_live_motion_skip(door, skip[0], skip[1], duplicate=True)
        quiet_hours = self._is_motion_quiet_hours(effective_config)
        if not quiet_hours:
            threading.Thread(
                target=self._play_event_chime,
                args=("doorbell", {**payload, "door": door}, "doorbell"),
                name=f"doorbell-motion-chime-{door}",
                daemon=True,
            ).start()
        motion_descriptions = bool(settings.get(f"{door}_door_motion_descriptions_enabled"))
        threading.Thread(
            target=self._background_gpt_live_motion,
            args=(door, session_id, voice, command_queue, stop_event, motion_descriptions, duration_seconds, quiet_hours),
            name=f"doorbell-gpt-live-motion-{door}",
            daemon=True,
        ).start()
        LOGGER.info("Started %s door GPT Live motion narration (%ss, voice=%s, quiet_hours=%s, session=%s).",
                    door, duration_seconds, voice, quiet_hours, session_id)
        return self._record(
            "doorbell_gpt_live_motion",
            {"door": door, "session_id": session_id, "voice": voice, "duration_seconds": duration_seconds,
             "quiet_hours": quiet_hours, "outcome": "started"},
            True,
            f"{_door_label(door)} GPT Live motion narration ({duration_seconds}s) started"
            + (" (quiet hours — Pushover only)." if quiet_hours else "."),
        )

    def _background_gpt_live_motion(self, door, session_id, voice, command_queue, stop_event, motion_descriptions=False, duration_seconds=None, quiet_hours=False):
        from . import openai_live, openai_live_parent

        duration = max(15, min(60, int(duration_seconds or openai_live.MOTION_DURATION_SECONDS)))
        acquired = False
        error_message = ""
        item_queue = queue.Queue()
        with live._LIVE_SESSION_COMMANDS_LOCK:
            live._LIVE_SESSION_COMMANDS[session_id] = command_queue
        try:
            if stop_event.is_set():
                return
            if not self._ring_talk_probe_lock.acquire(blocking=False):
                error_message = "Ring camera is busy with another live audio or visitor session."
                return
            acquired = True
            if stop_event.is_set():
                return
            effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
            openai_live_parent.run(
                effective_config,
                self.ha,
                self.control_state,
                door,
                duration,
                not quiet_hours,
                False,
                False,
                voice,
                session_id,
                item_queue,
                command_queue,
                live,
                first_frame_timeout=openai_live.MOTION_FIRST_FRAME_TIMEOUT,
                max_session_seconds=duration + 25,
                focus=getattr(effective_config, "openai_live_focus", "balanced"),
                early_stop_seconds=getattr(effective_config, "openai_live_early_stop_seconds", 0),
            )
            live._update_live_session(
                session_id,
                status="done",
                completed_at=int(time.time()),
                expires_at=int(time.time()) + live.LIVE_REPLAY_SECONDS,
            )
        except Exception as exc:
            error_message = str(exc) or "OpenAI Live motion narration failed."
            LOGGER.warning("%s door GPT Live motion narration failed: %s", door, error_message)
            live._update_live_session(
                session_id,
                status="error",
                message=error_message,
                completed_at=int(time.time()),
                expires_at=int(time.time()) + live.LIVE_REPLAY_SECONDS,
            )
        finally:
            if acquired:
                self._ring_talk_probe_lock.release()
            with live._LIVE_SESSION_COMMANDS_LOCK:
                live._LIVE_SESSION_COMMANDS.pop(session_id, None)
            with self._gpt_live_motion_lock:
                active_info = self._gpt_live_motion_active.pop(door, {})
            stop_reason = str(active_info.get("stop_reason") or "")
            session = live.get_live_session(session_id)
            frames_sent = int(session.get("video_frames_sent") or 0)
            packets_sent = int(session.get("video_packets_sent") or 0)
            session_duration = session.get("session_duration_seconds")
            video_duration = session.get("video_duration_seconds")
            remote_created = bool(session.get("remote_session_created"))
            close_confirmed = session.get("openai_close_confirmed")
            transcript = str(session.get("raw_transcript") or "").strip()
            end_reason = stop_reason or str(session.get("end_reason") or ("error" if error_message else "duration_limit"))
            if stop_reason == "interrupted_by_button_press":
                outcome = "interrupted"
                ok = True
            elif stop_reason in {"stopped_by_user", "global_mute"}:
                outcome = "stopped"
                ok = True
            elif error_message:
                outcome = "skipped" if "Ring camera is busy" in error_message else "failed"
                ok = outcome == "skipped"
            else:
                outcome = "completed"
                ok = True
            if remote_created:
                closure_note = (
                    "OpenAI session closure confirmed."
                    if close_confirmed is True
                    else "Warning: OpenAI session closure was not confirmed."
                )
            else:
                closure_note = "No OpenAI session was opened."
            timing_parts = []
            if video_duration is not None:
                timing_parts.append(f"video {video_duration}s")
            if session_duration is not None:
                timing_parts.append(f"session {session_duration}s")
            timing_text = f" ({', '.join(timing_parts)})" if timing_parts else ""
            if outcome == "interrupted":
                summary = f"{_door_label(door)} GPT Live motion narration stopped for a doorbell button press{timing_text}. {closure_note}"
            elif outcome == "stopped":
                summary = f"{_door_label(door)} GPT Live motion narration stopped ({end_reason}){timing_text}. {closure_note}"
            elif outcome == "skipped":
                summary = f"Skipped {_door_label(door).lower()} GPT Live motion narration: {error_message}"
            elif outcome == "failed":
                summary = f"{_door_label(door)} GPT Live motion narration failed: {error_message}{timing_text}. {closure_note}"
            else:
                summary = f"{_door_label(door)} GPT Live motion narration finished{timing_text}. {closure_note}"
            completed_at = int(time.time())
            with self._gpt_live_motion_lock:
                self._gpt_live_motion_status[door] = {
                    "door": door,
                    "active": False,
                    "session_id": session_id,
                    "outcome": outcome,
                    "reason": end_reason,
                    "message": summary,
                    "voice": voice,
                    "started_at": active_info.get("started_at"),
                    "completed_at": completed_at,
                    "session_duration_seconds": session_duration,
                    "video_duration_seconds": video_duration,
                    "video_frames_sent": frames_sent,
                    "video_packets_sent": packets_sent,
                    "openai_close_confirmed": close_confirmed,
                }
            if transcript:
                with self._visual_context_lock:
                    self._visual_context[door] = (time.time(), transcript[:400])
                effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
                pushover_summary_enabled = bool(getattr(effective_config, "openai_live_pushover_summary_enabled", False))
                if (pushover_summary_enabled or motion_descriptions or quiet_hours) and stop_reason != "global_mute":
                    snapshot_b64 = str(session.get("snapshot_b64") or "")
                    self._notify_visual_owner(
                        effective_config,
                        f"{_door_label(door)} | Live Summary",
                        transcript[:800],
                        attachment_b64=snapshot_b64,
                    )
            LOGGER.info(
                "GPT Live motion (%s) ended: outcome=%s reason=%s frames=%s packets=%s video=%ss session=%ss close_confirmed=%s",
                door, outcome, end_reason, frames_sent, packets_sent, video_duration, session_duration, close_confirmed,
            )
            self._record(
                "doorbell_gpt_live_motion",
                {
                    "door": door,
                    "session_id": session_id,
                    "voice": voice,
                    "outcome": outcome,
                    "reason": end_reason,
                    "video_frames_sent": frames_sent,
                    "video_packets_sent": packets_sent,
                    "video_duration_seconds": video_duration,
                    "session_duration_seconds": session_duration,
                    "openai_close_confirmed": close_confirmed,
                },
                ok,
                summary,
            )

    def _background_motion_description(self, door, stop_event, speak=False, payload=None):
        if stop_event.wait(1):
            return
        if not self._ring_talk_probe_lock.acquire(blocking=False):
            self._record("doorbell_motion_vision", {"door": door}, True,
                         "Motion image skipped because Ring live audio is in use.")
            return
        config = self.control_state.effective_config(self.config) if self.control_state else self.config
        try:
            frames = vision.capture_doorbell_frames(config, self.ha, door, frame_limit=1,
                                                    stop_event=stop_event)
        except Exception as exc:
            if not stop_event.is_set():
                LOGGER.warning("%s motion image capture failed: %s", door, exc)
                self._record("doorbell_motion_vision", {"door": door}, False,
                             f"{_door_label(door)} motion image was unavailable.")
            return
        finally:
            self._ring_talk_probe_lock.release()
        description = vision.describe_doorbell_frames(config, door, frames)
        if not description:
            self._record("doorbell_motion_vision", {"door": door}, False,
                         f"{_door_label(door)} motion image could not be described.")
            return
        with self._visual_context_lock:
            self._visual_context[door] = (time.time(), description[:400])
        if not stop_event.is_set():
            if speak:
                message = _door_alert_message(door, description[:800])
                self._notify(
                    f"{_door_label(door)} | Motion",
                    message,
                    self.config.doorbell_speaker_service,
                    "doorbell",
                    "doorbell",
                    {**(payload or {}), "door": door},
                    speak=True,
                    play_chime=False,
                )
            else:
                self._notify_visual_owner(config, f"{_door_label(door)} | Motion", description[:800])
        self._record("doorbell_motion_vision", {"door": door, "speak": bool(speak)}, True,
                     f"{_door_label(door)} motion image announced for the owner." if speak else
                     f"{_door_label(door)} motion image described for the owner and agent.")

    def _is_motion_quiet_hours(self, config, now_hour=None):
        if not getattr(config, "motion_quiet_hours_enabled", False):
            return False
        start_hour = int(getattr(config, "motion_quiet_start_hour", 22) if getattr(config, "motion_quiet_start_hour", None) is not None else 22)
        end_hour = int(getattr(config, "motion_quiet_end_hour", 7) if getattr(config, "motion_quiet_end_hour", None) is not None else 7)
        return _in_quiet_hours(start_hour, end_hour, now_hour=now_hour)

    def _notify_visual_owner(self, config, title, message, attachment_b64=""):
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return
        try:
            self.ha.create_notification(title, message)
        except Exception as exc:
            LOGGER.warning("Visual owner notification failed: %s", exc)
        try:
            if getattr(config, "pushover_user_key", "") and getattr(config, "pushover_api_token", ""):
                _send_pushover(
                    config.pushover_api_token,
                    config.pushover_user_key,
                    title,
                    message,
                    attachment_b64=attachment_b64,
                )
            elif getattr(config, "pushover_service", ""):
                self.ha.call_service(config.pushover_service, {"title": title, "message": message})
        except Exception as exc:
            LOGGER.warning("Visual owner push failed: %s", exc)

    def handle(self, event_type, payload):
        event_type = _clean(event_type)
        payload = payload if isinstance(payload, dict) else {}
        feature = feature_for_event(event_type)
        if feature and self.control_state and not self.control_state.feature_enabled(feature):
            return self._record(event_type, {}, True, "Event ignored because this feature is disabled.")
        if event_type in {"doorbell", "doorbell_video", "doorbell_live_update", "live_audio_relay_test", "ring_talk_probe", "ring_agent_test", "ring_conversation_test", "ring_stt_compare", "ring_reply_benchmark", "ring_eleven_agent_setup", "ring_eleven_agent_probe", "ring_eleven_agent_test", "fridge", "vacuum", "ice_maker", "hvac", "broadcast", "chime", "desktop_recovery", "doorbell_self_check", "pushover_test", "voice_test", "voice_stream_test"}:
            return getattr(self, f"_handle_{event_type}")(payload)
        return self._record(event_type, payload, False, f"Unknown Viper Core event type: {event_type}")

    def _handle_doorbell(self, payload):
        door = _door_key(payload.get("door") or payload.get("source") or "front")
        action = _clean(payload.get("action") or payload.get("event") or "pressed")
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        key = (f"doorbell:{door}:{'motion' if action == 'motion' else 'pressed'}"
               if self.control_state else f"doorbell:{door}")
        is_test = _payload_bool(payload.get("test", False))
        settings = self.control_state.state.get("settings", {}) if self.control_state else {}
        legacy_motion_entities = {
            "front": {"binary_sensor.front_door_motion", "binary_sensor.viper_front_door_ring_motion"},
            "back": {"binary_sensor.back_door_motion", "binary_sensor.viper_back_door_ring_motion"},
        }
        motion_mode = str(settings.get(f"{door}_door_motion_mode") or "").strip().lower()
        legacy_motion_fallback = (action == "motion" and settings.get("doorbell_motion_enabled")
                                  and not settings.get(f"{door}_door_motion_descriptions_enabled")
                                  and not settings.get(f"{door}_door_gpt_live_motion_enabled")
                                  and motion_mode != "still_photo_announce"
                                  and payload.get("entity_id") in legacy_motion_entities[door])
        if (not is_test and settings.get("doorbell_listener_enabled")
                and settings.get(f"{door}_door_video_source") == "ring_native"
                and payload.get("source") != "ha_listener"
                and payload.get("entity_id") != settings.get(f"{door}_door_trigger")
                and not legacy_motion_fallback):
            return self._record("doorbell", payload, True, "Ignored legacy Ring router event; native press listener is selected.", duplicate=True)
        auto_agent = (not is_test and action == "pressed" and payload.get("source") == "ha_listener"
                      and settings.get("doorbell_listener_enabled")
                      and settings.get(f"{door}_door_agent_enabled")
                      and settings.get(f"{door}_door_video_source") == "ring_native"
                      and payload.get("entity_id") == settings.get(f"{door}_door_trigger"))
        gpt_live_motion = (not is_test and action == "motion" and payload.get("source") == "ha_listener"
                           and settings.get("doorbell_listener_enabled")
                           and settings.get(f"{door}_door_gpt_live_motion_enabled")
                           and settings.get(f"{door}_door_video_source") == "ring_native"
                           and payload.get("entity_id") == settings.get(f"{door}_door_motion_trigger"))
        still_photo_motion = (not is_test and action == "motion" and payload.get("source") == "ha_listener"
                              and settings.get("doorbell_listener_enabled")
                              and motion_mode == "still_photo_announce"
                              and not gpt_live_motion
                              and settings.get(f"{door}_door_video_source") == "ring_native"
                              and payload.get("entity_id") == settings.get(f"{door}_door_motion_trigger"))
        visual_motion = (not is_test and action == "motion" and payload.get("source") == "ha_listener"
                         and settings.get("doorbell_listener_enabled")
                         and settings.get(f"{door}_door_motion_descriptions_enabled")
                         and not gpt_live_motion
                         and not still_photo_motion
                         and payload.get("entity_id") == settings.get(f"{door}_door_motion_trigger"))
        if auto_agent and payload.get("press_id"):
            key = f"doorbell:{door}:pressed:{payload['press_id']}"
        if not is_test and action == "pressed":
            self.stop_gpt_live_motion(reason="interrupted_by_button_press")
            for motion_stop in self._motion_capture_stop.values():
                motion_stop.set()
        if not auto_agent and not is_test and self.control_state and not self.control_state.public_state().get("armed", True):
            if gpt_live_motion:
                return self._record_gpt_live_motion_skip(
                    door, "disarmed",
                    f"Skipped {_door_label(door).lower()} GPT Live motion narration: Viper is disarmed.",
                )
            return self._record("doorbell", payload, True, f"Ignored {_door_label(door).lower()} {action}; Viper is disarmed.")
        if gpt_live_motion:
            return self._start_gpt_live_motion(door, payload, effective_config, settings)
        if not is_test and self._is_duplicate(key, seconds=getattr(effective_config, "doorbell_dedupe_seconds", 30)):
            return self._record("doorbell", payload, True, f"Ignored duplicate {_door_label(door)} event from {action}.", duplicate=True)
        if visual_motion or still_photo_motion:
            if still_photo_motion and self._is_ring_agent_active():
                return self._record("doorbell", {**payload, "door": door}, True,
                                    f"Skipped {_door_label(door).lower()} spoken motion alert while visitor agent is active.",
                                    duplicate=True)
            stop_event = threading.Event()
            self._motion_capture_stop[door] = stop_event
            quiet_hours = self._is_motion_quiet_hours(effective_config)
            speak_still = bool(still_photo_motion and not quiet_hours)
            if speak_still and self.ha.available() and not (self.control_state and self.control_state.public_state().get("global_mute")):
                threading.Thread(
                    target=self._play_event_chime,
                    args=("doorbell", {**payload, "door": door}, "doorbell"),
                    name=f"doorbell-motion-chime-{door}", daemon=True,
                ).start()
            threading.Thread(target=self._background_motion_description,
                             args=(door, stop_event, speak_still, payload),
                             name=f"doorbell-motion-vision-{door}", daemon=True).start()
            return self._record("doorbell", {**payload, "door": door}, True,
                                f"{_door_label(door)} spoken still-photo motion alert queued." if speak_still else
                                (f"{_door_label(door)} motion alert queued (quiet hours — Pushover only)." if still_photo_motion and quiet_hours else
                                 f"{_door_label(door)} motion image description queued."))
        if auto_agent:
            started = time.monotonic()
            thread = threading.Thread(target=self._background_ring_agent_press,
                                      args=(door, started, time.time(), payload.get("press_id")),
                                      name=f"doorbell-agent-{door}", daemon=True)
            thread.start()
            confirmation = settings.get(f"{door}_door_agent_confirm_entity")
            return self._record("doorbell", {**payload, "door": door}, True,
                                f"{_door_label(door)} native ding is being confirmed." if confirmation else
                                f"{_door_label(door)} live visitor agent is starting.")
        mode = str(getattr(effective_config, "doorbell_video_mode", "fast") or "fast").lower()
        started = time.monotonic()
        early_chime = (not is_test and (payload.get("source") == "ha_listener" or legacy_motion_fallback) and mode != "live"
                       and self.ha.available() and not (self.control_state and self.control_state.public_state().get("global_mute")))
        if early_chime:
            threading.Thread(
                target=self._play_event_chime,
                args=("doorbell", {**payload, "door": door}, "doorbell"),
                name=f"doorbell-chime-{door}", daemon=True,
            ).start()
            LOGGER.info("Doorbell %s %s: early chime queued %.2fs after handling began.",
                        door, action, time.monotonic() - started)
        if mode == "live":
            seconds = getattr(effective_config, "doorbell_live_video_seconds", 30)
            session_id = live.create_live_session(door)
            thread = threading.Thread(
                target=self._background_true_live_doorbell,
                args=(door, seconds, False, session_id),
                daemon=True,
            )
            thread.start()
            message = f"{_door_label(door)} live doorbell stream is starting."
            live_url = _doorbell_live_url(effective_config, door, session_id)
        else:
            message = vision.describe_doorbell(effective_config, self.ha, door)
            live_url = _doorbell_live_url(effective_config, door)
        vision_seconds = time.monotonic() - started
        if not message:
            message = f"{_door_label(door)}bell {action.replace('_', ' ')}."
        else:
            message = _door_alert_message(door, message)
        self._notify(
            _doorbell_title(door),
            message,
            self.config.doorbell_speaker_service,
            "doorbell",
            "doorbell",
            {**payload, "door": door, "live_url": live_url},
            speak=mode != "live",
            play_chime=not early_chime,
        )
        LOGGER.info("Doorbell %s %s: vision %.2fs, notification dispatch %.2fs, total %.2fs.",
                    door, mode, vision_seconds, time.monotonic() - started - vision_seconds,
                    time.monotonic() - started)
        if mode != "live":
            self._maybe_start_video_followup(door, message, effective_config, payload)
        return self._record("doorbell", {**payload, "door": door}, True, message)

    def _ring_press_confirmed(self, door, pressed_at, press_id=None):
        if press_id:
            try:
                event_at = datetime.fromisoformat(str(press_id).replace("Z", "+00:00")).timestamp()
                return -3 <= event_at - pressed_at <= 3
            except (ValueError, TypeError):
                return False
        settings = self.control_state.state.get("settings", {}) if self.control_state else {}
        entity_id = str(settings.get(f"{door}_door_agent_confirm_entity") or "").strip()
        if not entity_id:
            return True
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                state = self.ha.get_state(entity_id) or {}
                if state.get("state") == "on":
                    for field in ("last_changed", "last_updated"):
                        stamp = str(state.get(field) or "")
                        if stamp:
                            event_at = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                            if -3 <= event_at - pressed_at <= 3:
                                return True
            except (ValueError, TypeError) as exc:
                LOGGER.warning("Invalid %s press confirmation timestamp: %s", door, exc)
                break
            except Exception as exc:
                LOGGER.warning("%s press confirmation unavailable: %s", door, exc)
                break
            time.sleep(.25)
        LOGGER.info("Ignored %s native ding without a fresh %s press confirmation.", door, entity_id)
        return False

    def _background_ring_agent_press(self, door, started, pressed_at=None, press_id=None):
        if not self._ring_press_confirmed(door, pressed_at or time.time(), press_id):
            self._record("ring_eleven_agent_press", {"door": door}, True,
                         f"Ignored unconfirmed {_door_label(door).lower()} native ding.", duplicate=True)
            return
        if (self.control_state and not self.control_state.state.get("settings", {}).get(f"{door}_door_agent_enabled")):
            self._record("ring_eleven_agent_press", {"door": door}, True,
                         f"Ignored {_door_label(door).lower()} press because its agent was switched off.", duplicate=True)
            return
        config = self.control_state.effective_config(self.config) if self.control_state else self.config
        LOGGER.info("%s press confirmed; starting live visitor agent.", _door_label(door))
        if self.ha.available() and not (self.control_state and self.control_state.public_state().get("global_mute")):
            threading.Thread(target=self._play_event_chime,
                             args=("doorbell", {"door": door, "action": "pressed"}, "doorbell"),
                             name=f"doorbell-agent-chime-{door}", daemon=True).start()
        title = f"{_door_label(door)} | Doorbell"
        message = "Cory is answering the door. A conversation summary will follow."
        if self.ha.available():
            try:
                self.ha.create_notification(title, message)
            except Exception as exc:
                LOGGER.warning("Ring agent owner alert failed: %s", exc)
            try:
                if getattr(config, "pushover_user_key", "") and getattr(config, "pushover_api_token", ""):
                    _send_pushover(config.pushover_api_token, config.pushover_user_key, title, message)
            except Exception as exc:
                LOGGER.warning("Ring agent push alert failed: %s", exc)
        result = self._handle_ring_eleven_agent_test({"door": door, "max_turns": 12, "automatic": True})
        elapsed = round(time.monotonic() - started, 2)
        if result.get("ok"):
            turn_count = len(result.get("turns") or [])
            LOGGER.info("Automatic Ring agent %s ended after %.2fs with %s turns; greeting first audio %ss after capture began, %ss after talkback connected; visual updates %s; incoming audio frames %s.",
                        door, elapsed, turn_count, result.get("greeting_first_audio_seconds"),
                        result.get("greeting_after_connection_seconds"),
                        result.get("visual_context_updates"),
                        result.get("incoming_audio_frames"))
            self._record("ring_eleven_agent_press", {"door": door, "turn_count": turn_count,
                                                    "elapsed_seconds": elapsed,
                                                    "greeting_first_audio_seconds": result.get("greeting_first_audio_seconds"),
                                                    "greeting_after_connection_seconds": result.get("greeting_after_connection_seconds"),
                                                    "visual_context_updates": result.get("visual_context_updates"),
                                                    "end_reason": result.get("end_reason")}, True,
                         f"{_door_label(door)} agent ended: {result.get('end_reason', 'session_closed')}; "
                         f"{turn_count} visitor turns.")
        else:
            LOGGER.warning("Automatic Ring agent %s failed after %.2fs: %s", door, elapsed, result.get("message"))
            self._record("ring_eleven_agent_press", {"door": door, "elapsed_seconds": elapsed}, False,
                         f"{_door_label(door)} live visitor agent was unavailable.")
            self._notify(title, f"{_door_label(door)} rang. The live visitor agent is unavailable.",
                         self.config.doorbell_speaker_service, "doorbell", "doorbell",
                         {"door": door}, play_chime=False)

    def _background_true_live_doorbell(self, door, seconds, all_speakers=False, session_id=""):
        try:
            for _item in live.gemini_true_live_doorbell_events(self.config, self.ha, self.control_state, self.handle, door, seconds, True, all_speakers, session_id=session_id):
                pass
        except Exception:
            LOGGER.exception("Automatic true live doorbell narration failed.")

    def _handle_doorbell_video(self, payload):
        door = _door_key(payload.get("door") or payload.get("source") or "front")
        seconds = payload.get("seconds")
        mode = _clean(payload.get("mode") or "manual")
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        message = vision.describe_live_doorbell(effective_config, self.ha, door, seconds=seconds, mode=mode)
        if not message:
            message = f"{_door_label(door)} live video did not return a description."
            spoken = message
        else:
            spoken = f"{_door_label(door)} live video: {_door_specific_text(door, message)}"
        self._notify(f"{_doorbell_title(door)} Video", spoken, self.config.doorbell_speaker_service, "doorbell", "doorbell_video", {**payload, "door": door})
        return self._record("doorbell_video", {**payload, "door": door}, True, spoken)

    def _handle_live_audio_relay_test(self, payload):
        all_speakers = _payload_bool(payload.get("all_speakers", False))
        try:
            preroll = float(payload.get("preroll_seconds", 0.5))
        except (TypeError, ValueError):
            preroll = 0.5
        preroll = max(0.0, min(6.0, preroll))
        result = live.run_live_audio_relay_test(
            self.config,
            self.ha,
            self.control_state,
            all_speakers=all_speakers,
            preroll_seconds=preroll,
        )
        return self._record(
            "live_audio_relay_test",
            {"all_speakers": all_speakers, "preroll_seconds": preroll, "targets": result.get("targets", 0)},
            bool(result.get("ok")),
            str(result.get("message") or ""),
        )

    def _handle_doorbell_live_update(self, payload):
        door = _door_key(payload.get("door") or "front")
        message = _door_alert_message(door, payload.get("message") or "")
        if not message:
            return self._record("doorbell_live_update", {**payload, "door": door}, False, "Live doorbell update ignored: no message provided.")
        if not self.ha.available():
            return self._record("doorbell_live_update", {**payload, "door": door}, False, "Live doorbell update skipped: Home Assistant is not available.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("doorbell_live_update", {**payload, "door": door}, True, "Live doorbell update skipped because global mute is on.")
        category = "all" if _payload_bool(payload.get("all_speakers", False)) else "doorbell"
        result = self._speak(_doorbell_title(door), message, category)
        if result and result.get("error"):
            return self._record("doorbell_live_update", {**payload, "door": door}, False, f"Live doorbell update speech failed: {result['error']}")
        record = self._record("doorbell_live_update", {**payload, "door": door}, True, message)
        if payload.get("woven_narration") and result and result.get("audio_stream"):
            record = {**record, "playback_seconds": result["audio_stream"].playback_seconds()}
        return record

    def _handle_fridge(self, payload):
        appliance = _clean(payload.get("appliance") or payload.get("source") or "fridge")
        state = _clean(payload.get("state") or payload.get("event") or "changed")
        stale = self._fridge_stale_status()
        if state == "stale_check":
            if stale.get("stale"):
                repair = self._maybe_repair_refrigerator_connection(stale)
                if repair.get("started"):
                    message = "Refrigerator connection check started SmartThings repair."
                else:
                    message = f"{stale.get('message')} Repair not started: {repair.get('reason')}."
            else:
                message = stale.get("message", "Refrigerator connection check passed.")
            return self._record("fridge", {**payload, "stale_status": stale}, True, message)
        if self._fridge_reload_suppression_active(payload):
            message = f"Ignored refrigerator {appliance.replace('_', ' ')} {state.replace('_', ' ')} during SmartThings repair."
            LOGGER.info(message)
            return self._record("fridge", {**payload, "stale_status": stale}, True, message, duplicate=True)
        message = f"The {appliance.replace('_', ' ')} is {state.replace('_', ' ')}."
        self._notify("Viper Refrigerator", message, self.config.fridge_speaker_service, "fridge", "fridge", payload)
        return self._record("fridge", {**payload, "stale_status": stale}, True, message)

    def _fridge_reload_suppression_active(self, payload):
        if time.time() >= self._fridge_repair_suppress_until:
            return False
        entity_id = str(payload.get("entity_id") or "")
        return entity_id in {FRIDGE_DOOR, FREEZER_DOOR}

    def _maybe_repair_refrigerator_connection(self, stale):
        if not stale.get("repair_eligible"):
            return {"started": False, "reason": "insufficient evidence of a connection failure"}
        if not getattr(self.config, "fridge_stale_auto_repair", False):
            return {"started": False, "reason": "disabled"}
        if not self.ha.available():
            return {"started": False, "reason": "ha_unavailable"}
        entry_id = str(getattr(self.config, "smartthings_config_entry_id", "") or "").strip()
        if not entry_id:
            return {"started": False, "reason": "missing_smartthings_entry"}
        with self._fridge_repair_lock:
            now = time.time()
            self._fridge_repair_times = [stamp for stamp in self._fridge_repair_times if now - stamp < 86400]
            if self._fridge_repair_times and now - self._fridge_repair_times[-1] < 900:
                return {"started": False, "reason": "15-minute repair cooldown"}
            if len(self._fridge_repair_times) >= 3:
                return {"started": False, "reason": "daily repair limit reached"}
            self._fridge_repair_times.append(now)
            self._fridge_repair_suppress_until = now + 90
        thread = threading.Thread(
            target=self._repair_refrigerator_connection,
            args=(entry_id,),
            daemon=True,
            name="viper-fridge-smartthings-repair",
        )
        thread.start()
        return {"started": True, "entry_id": entry_id, "stale": stale}

    def _repair_refrigerator_connection(self, entry_id):
        entities = [
            FRIDGE_DOOR, FREEZER_DOOR, ICE_MAKER, FILTER_USAGE,
            FRIDGE_TEMPERATURE, FREEZER_TEMPERATURE,
        ]
        try:
            for entity_id in entities:
                self.ha.call_service("homeassistant/update_entity", {"entity_id": entity_id})
            self.ha.call_service("homeassistant/reload_config_entry", {"entry_id": entry_id})
            time.sleep(8)
            for entity_id in entities:
                self.ha.call_service("homeassistant/update_entity", {"entity_id": entity_id})
            LOGGER.info("Requested SmartThings refrigerator repair for config entry %s.", entry_id)
        except Exception as exc:
            LOGGER.warning("SmartThings refrigerator repair failed: %s", exc)

    def _maybe_start_video_followup(self, door, first_message, effective_config, payload):
        mode = str(getattr(effective_config, "doorbell_video_mode", "fast") or "fast").lower()
        if mode in {"fast", "manual", "live"}:
            return
        if mode == "smart" and not vision.description_needs_live_followup(first_message):
            self._record("doorbell_video", {**payload, "door": door, "mode": mode}, True, "Smart live video follow-up skipped; first description was clear.")
            return
        thread = threading.Thread(
            target=self._background_doorbell_video,
            args=(door, mode, getattr(effective_config, "doorbell_live_video_seconds", 4)),
            daemon=True,
        )
        thread.start()

    def _background_doorbell_video(self, door, mode, seconds):
        try:
            self._handle_doorbell_video({"door": door, "seconds": seconds, "mode": mode, "source": f"automatic_{mode}"})
        except Exception:
            LOGGER.exception("Doorbell live video follow-up failed.")

    def _handle_vacuum(self, payload):
        raw_event = payload.get("event") or payload.get("state") or "status"
        event = _vacuum_event_key(raw_event)
        error = str(payload.get("error") or "").strip()
        if event == "status_update" and error.lower() == "error":
            try:
                specific_error = str((self.ha.get_state("sensor.cinderella_vacuum_error") or {}).get("state") or "").strip()
            except Exception:
                specific_error = ""
            if specific_error.lower() not in {"", "none", "unknown", "unavailable", "ok"}:
                event = "error"
                error = specific_error
                payload = {**payload, "event": "error", "error": specific_error}
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        announce_events = {
            _vacuum_event_key(item)
            for item in (getattr(effective_config, "vacuum_announce_events", []) or [])
        }
        if announce_events and event not in announce_events and event != "error":
            return self._record("vacuum", payload, True, f"Logged Cinderella {event.replace('_', ' ')} without announcement.")
        dedupe_key = f"vacuum:{event}:{error.lower()}"
        quiet_seconds = int(getattr(effective_config, "vacuum_repeat_quiet_minutes", 20) or 20) * 60
        if self._is_duplicate(dedupe_key, seconds=quiet_seconds):
            return self._record("vacuum", payload, True, f"Ignored repeated Cinderella {event.replace('_', ' ')} update.", duplicate=True)
        source = _clean(payload.get("source") or "vacuum")
        message = _vacuum_message(event, error, source, getattr(effective_config, "cinderella_messages", None))
        if not isinstance(getattr(effective_config, "cinderella_messages", None), dict) and error and "{error}" not in message and error.lower() not in message.lower():
            message = f"{message} {error}"
        self._notify("Viper Vacuum", message, self.config.vacuum_speaker_service, "utilities", "vacuum", payload)
        return self._record("vacuum", payload, True, message)

    def _handle_ice_maker(self, payload):
        action = _clean(payload.get("action") or payload.get("event") or "status")
        message = f"Ice maker {action.replace('_', ' ')}."
        self._notify("Viper Ice Maker", message, "", "utilities", "ice_maker", payload)
        return self._record("ice_maker", payload, True, message)

    def _handle_hvac(self, payload):
        unit = str(payload.get("unit") or payload.get("entity_id") or "Heat pump").strip()
        state = str(payload.get("state") or payload.get("action") or "status changed").strip()
        message = f"{unit}: {state}."
        self._notify("Viper Heat Pump", message, "", "utilities", "hvac", payload)
        return self._record("hvac", payload, True, message)

    def _handle_broadcast(self, payload):
        message = str(payload.get("message") or payload.get("broadcast_text") or "").strip()
        if not message:
            return self._record("broadcast", payload, False, "Broadcast ignored: no message provided.")
        channel = _clean(payload.get("channel") or "utilities")
        category = "fridge" if channel.startswith(("fridge", "freezer")) else "utilities"
        title = "Viper Broadcast"
        if payload.get("push"):
            title = "Viper Broadcast Push"
        self._notify(title, message, "", category, "broadcast", payload)
        return self._record("broadcast", payload, True, message)

    def _handle_chime(self, payload):
        filename = str(payload.get("filename") or "").strip()
        category = _clean(payload.get("category") or "utilities")
        if not filename:
            return self._record("chime", payload, False, "Chime test ignored: no file selected.")
        if self.control_state and filename not in self.control_state.available_chimes():
            return self._record("chime", payload, False, f"Chime {filename} is not uploaded.")
        if not self._play_chime(filename, category):
            return self._record("chime", payload, False, f"Chime {filename} could not be played by any enabled speaker.")
        return self._record("chime", payload, True, f"Tested chime {filename}.")

    def _handle_doorbell_self_check(self, payload):
        from datetime import datetime, timezone

        issues = []
        notes = []
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        public = self.control_state.public_state(include_messages=False) if self.control_state else {}
        settings = public.get("settings") or {}

        if not self.ha or not self.ha.available():
            issues.append("Home Assistant API is unavailable.")
            states_by_id = {}
        else:
            try:
                raw_states = self.ha.get_states() or []
                states_by_id = {item.get("entity_id"): item for item in raw_states if isinstance(item, dict) and item.get("entity_id")}
                notes.append("Home Assistant API connected.")
            except Exception as exc:
                issues.append(f"Could not read Home Assistant entities: {exc}")
                states_by_id = {}

        if not public.get("armed", True):
            notes.append("Viper is currently disarmed (automatic motion alerts paused).")
        if public.get("global_mute"):
            notes.append("Global mute is ON (speaker audio paused).")

        now_ts = time.time()
        doors = ["front"] + (["back"] if settings.get("back_door_enabled", True) else [])
        for door in doors:
            label = _door_label(door)
            cam_id = str(settings.get(f"{door}_door_camera_entity") or "").strip()
            if not cam_id:
                issues.append(f"{label}: no Ring camera selected.")
            else:
                cam_state = states_by_id.get(cam_id)
                if not cam_state or cam_state.get("state") in {None, "unavailable", "unknown"}:
                    issues.append(f"{label}: camera {cam_id} is unavailable.")
                else:
                    notes.append(f"{label} camera OK ({cam_state.get('state')}).")

            for bat_id in (f"sensor.{door}_door_battery", f"sensor.{door}_door_battery_2"):
                bat_state = states_by_id.get(bat_id)
                if bat_state and bat_state.get("state") not in {None, "unavailable", "unknown"}:
                    try:
                        pct = float(bat_state.get("state"))
                        if pct < 15:
                            issues.append(f"{label} battery is low ({int(pct)}%).")
                        else:
                            notes.append(f"{label} battery {int(pct)}%.")
                    except (TypeError, ValueError):
                        pass
                    break

            motion_id = str(settings.get(f"{door}_door_motion_trigger") or "").strip()
            motion_mode = str(settings.get(f"{door}_door_motion_mode") or "off").strip().lower()
            if motion_mode != "off":
                if not motion_id:
                    issues.append(f"{label}: motion mode is {motion_mode} but no motion sensor is selected.")
                else:
                    m_state = states_by_id.get(motion_id)
                    if not m_state or m_state.get("state") in {None, "unavailable", "unknown"}:
                        issues.append(f"{label}: motion sensor {motion_id} is unavailable.")
                    elif motion_id.startswith("event."):
                        try:
                            ev_ts = datetime.fromisoformat(str(m_state.get("state")).replace("Z", "+00:00")).timestamp()
                            age_days = int((now_ts - ev_ts) / 86400)
                            if age_days >= 14:
                                issues.append(
                                    f"{label}: {motion_id} has not updated in {age_days} days — reload Ring in Home Assistant or switch to a Ring-MQTT binary_sensor."
                                )
                        except (ValueError, TypeError):
                            pass

            ding_id = str(settings.get(f"{door}_door_trigger") or "").strip()
            if ding_id:
                d_state = states_by_id.get(ding_id)
                if not d_state or d_state.get("state") in {None, "unavailable", "unknown"}:
                    issues.append(f"{label}: button trigger {ding_id} is unavailable.")

        targets = self.control_state.speaker_targets("doorbell") if self.control_state else {"ha": [], "sonos": [], "alexa": []}
        ha_count = len(targets.get("ha") or [])
        sonos_count = len(targets.get("sonos") or [])
        alexa_count = len(targets.get("alexa") or [])
        if (ha_count + sonos_count) == 0:
            issues.append("No Home Assistant or Sonos doorbell speakers are enabled.")
        else:
            notes.append(f"Doorbell speakers ready: {sonos_count} Sonos, {ha_count} Home Assistant, {alexa_count} Alexa.")

        uses_gpt_live = any(
            str(settings.get(f"{d}_door_motion_mode") or "").lower() == "gpt_live" for d in doors
        )
        if uses_gpt_live and not str(getattr(effective_config, "openai_api_key", "") or "").strip():
            issues.append("GPT Live motion is selected, but no OpenAI API key is saved.")
        if str(settings.get("ai_provider") or "").lower() == "gemini" and not str(getattr(effective_config, "gemini_api_key", "") or "").strip():
            issues.append("Gemini is selected for still photos, but no Gemini API key is saved.")
        if settings.get("openai_live_pushover_summary_enabled") and not settings.get("pushover_configured"):
            issues.append("Pushover live summaries are checked, but Pushover keys are not configured.")

        ok = len(issues) == 0
        if ok:
            summary = "Setup check passed: " + " ".join(notes)
        else:
            summary = f"Setup check found {len(issues)} issue(s): " + " ".join(issues) + (" " + " ".join(notes) if notes else "")
        return self._record("doorbell_self_check", {"issues": issues, "notes": notes}, ok, summary)

    def _handle_desktop_recovery(self, payload):
        action = _clean(payload.get("action"))
        actions = {
            "restart_rim": ("button.restart_rim_on_cory_desktop", "Sent Restart RIM command to Cory Desktop."),
            "reboot": ("button.reboot_cory_desktop", "Sent forced reboot command to Cory Desktop (restarts in 5 seconds)."),
            "restart_jaws": ("button.restart_jaws_on_cory_desktop", "Sent Restart JAWS command to Cory Desktop."),
            "close_jaws": ("button.close_jaws_on_cory_desktop", "Sent Close JAWS command to Cory Desktop."),
            "start_jaws": ("button.start_jaws_on_cory_desktop", "Sent Start JAWS command to Cory Desktop."),
        }
        if action not in actions:
            return self._record("desktop_recovery", payload, False, "Unknown desktop recovery action.")
        if not self.ha or not self.ha.available():
            return self._record("desktop_recovery", payload, False, "Home Assistant is unavailable.")
        entity_id, message = actions[action]
        try:
            self.ha.call_service("button/press", {"entity_id": entity_id})
        except Exception as exc:
            return self._record("desktop_recovery", payload, False, f"Desktop recovery failed: {exc}")
        return self._record("desktop_recovery", {"action": action, "entity_id": entity_id}, True, message)

    def _handle_pushover_test(self, payload):
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        title = str(payload.get("title") or "Viper Core Test").strip()
        message = str(payload.get("message") or "Viper Core Pushover is working.").strip()
        if not getattr(effective_config, "pushover_user_key", "") or not getattr(effective_config, "pushover_api_token", ""):
            return self._record("pushover_test", payload, False, "Pushover test failed: Pushover keys are not configured.")
        try:
            _send_pushover(effective_config.pushover_api_token, effective_config.pushover_user_key, title, message)
        except Exception as exc:
            return self._record("pushover_test", payload, False, f"Pushover test failed: {exc}")
        return self._record("pushover_test", payload, True, "Pushover test sent.")

    def _handle_voice_test(self, payload):
        message = str(payload.get("message") or "Viper Core voice test is working.").strip()
        if not message:
            return self._record("voice_test", payload, False, "Voice test ignored: no message provided.")
        if not self.ha.available():
            return self._record("voice_test", payload, False, "Voice test failed: Home Assistant is not available.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("voice_test", payload, True, "Voice test skipped because global mute is on.")
        result = self._speak("Viper Voice Test", message, "utilities", include_alexa=False)
        if result.get("error"):
            return self._record("voice_test", payload, False, f"Voice test failed: {result['error']}")
        return self._record("voice_test", payload, True, message)

    def _handle_voice_stream_test(self, payload):
        message = str(payload.get("message") or "Viper streaming voice test is working.").strip()
        if not self.ha.available():
            return self._record("voice_stream_test", {}, False, "Home Assistant is not available.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("voice_stream_test", {}, False, "Voice test skipped because global mute is on.")
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        base = _speaker_media_base_url(effective_config)
        targets = [] if _payload_bool(payload.get("office_only")) else self._route_targets("utilities")["ha"]
        office_sonos = None
        if _payload_bool(payload.get("include_office_sonos")) and self.control_state:
            speaker = self.control_state.state.get("speakers", {}).get("office sonos", {})
            if speaker.get("type") == "sonos":
                office_sonos = str(speaker.get("id") or "").strip()
        if not base or (not targets and not office_sonos):
            return self._record("voice_stream_test", {}, False, "A speaker media URL and compatible speaker are required.")
        token = ""
        try:
            token, stream = tts.start_elevenlabs_stream(message, vars(effective_config), "utilities")
            if not stream.wait_for_audio():
                raise RuntimeError(stream.error or "ElevenLabs did not stream audio within 15 seconds.")
            url = f"{base}/tts-stream/{token}.mp3"
        except Exception as exc:
            if token:
                tts.remove_elevenlabs_stream(token)
            LOGGER.warning("ElevenLabs streaming voice test failed: %s", exc)
            return self._record("voice_stream_test", {"message": message}, False, f"Streaming voice test failed: {exc}")
        accepted = []
        errors = []
        if targets:
            try:
                self.ha.call_service("media_player/play_media", {
                    "entity_id": targets[0], "media_content_id": url, "media_content_type": "audio/mpeg",
                })
                accepted.append(targets[0])
            except Exception as exc:
                errors.append(f"Entryway speaker: {exc}")
        if office_sonos:
            try:
                _play_sonos_url(office_sonos, url,
                                tolerate_set_timeout=True, set_timeout=3,
                                tolerate_play_timeout=True, play_timeout=3)
                accepted.append("Office Sonos")
            except Exception as exc:
                errors.append(f"Office Sonos: {exc}")
        LOGGER.info("ElevenLabs streaming voice test: first chunk %.2fs, dispatch %.2fs, accepted %s, errors %s.",
                    stream.first_chunk_seconds or 0, time.monotonic() - stream.started,
                    accepted, errors)
        return self._record("voice_stream_test", {"message": message}, bool(accepted),
                            "Streaming voice test sent to " + ", ".join(accepted) + "." if accepted else
                            "Streaming voice test failed: " + "; ".join(errors))

    def _handle_ring_talk_probe(self, payload):
        from . import ring_camera

        door = _door_key(payload.get("door") or "front")
        if not self.ha.available():
            return self._record("ring_talk_probe", {"door": door}, False, "Home Assistant is unavailable.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("ring_talk_probe", {"door": door}, False, "Global mute is on.")
        if not self._ring_talk_probe_lock.acquire(blocking=False):
            return self._record("ring_talk_probe", {"door": door}, False, "A Ring talk test is already running.")
        try:
            config = self.control_state.effective_config(self.config) if self.control_state else self.config
            if getattr(config, f"{door}_door_video_source", "") != "ring_native":
                raise RuntimeError("Select a native Ring camera for this door.")
            entity_id = getattr(config, f"{door}_door_camera_entity", "")
            if not entity_id:
                raise RuntimeError("No native Ring camera is selected for this door.")
            audio = tts.generate_elevenlabs_tts(
                "This is a test of Viper's automated doorbell assistant.", vars(config), "doorbell")
            try:
                result = asyncio.run(ring_camera.talk_probe(
                    self.ha.websocket_url(), self.ha.token, entity_id, audio["path"]))
            finally:
                tts.delete_tts_later(audio["filename"])
            ok = result["outbound_audio_packets"] > 0
            return self._record("ring_talk_probe", {"door": door, "audio_packets_sent": result["outbound_audio_packets"],
                                                     "incoming_audio_frames": result["incoming_audio_frames"]}, ok,
                                "Ring talk test sent audio; confirm it was audible at the door." if ok else
                                "Ring session opened, but no audio packets were sent.")
        except Exception as exc:
            LOGGER.warning("Ring talk test failed: %s", exc)
            return self._record("ring_talk_probe", {"door": door}, False, f"Ring talk test failed: {exc}")
        finally:
            self._ring_talk_probe_lock.release()

    def _handle_ring_agent_test(self, payload):
        from . import ring_agent, ring_camera

        door = _door_key(payload.get("door") or "front")
        if not self.ha.available():
            return self._record("ring_agent_test", {"door": door}, False, "Home Assistant is unavailable.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("ring_agent_test", {"door": door}, False, "Global mute is on.")
        if not self._ring_talk_probe_lock.acquire(blocking=False):
            return self._record("ring_agent_test", {"door": door}, False, "A Ring audio test is already running.")
        try:
            config = self.control_state.effective_config(self.config) if self.control_state else self.config
            if getattr(config, f"{door}_door_video_source", "") != "ring_native":
                raise RuntimeError("Select a native Ring camera for this door.")
            entity_id = getattr(config, f"{door}_door_camera_entity", "")
            if not entity_id:
                raise RuntimeError("No native Ring camera is selected for this door.")
            incoming = asyncio.run(ring_camera.listen(self.ha.websocket_url(), self.ha.token, entity_id, seconds=12))
            if _payload_bool(payload.get("listen_only")):
                return self._record("ring_agent_test", {
                    "door": door, "incoming_audio_frames": incoming["incoming_audio_frames"],
                    "wav_bytes": len(incoming["audio_wav"]),
                }, True, "Ring audio was captured in memory; no AI request or reply was made.")
            answer = ring_agent.one_turn(incoming["audio_wav"], config.gemini_api_key,
                                         getattr(config, "gemini_vision_model", "gemini-4-hydrogen"))
            if not answer["reply"]:
                return self._record("ring_agent_test", {"door": door}, True,
                                    "No clear visitor speech was heard; the agent stayed silent.")
            audio = tts.generate_elevenlabs_tts(answer["reply"], vars(config), "doorbell")
            try:
                outgoing = asyncio.run(ring_camera.talk_probe(
                    self.ha.websocket_url(), self.ha.token, entity_id, audio["path"]))
            finally:
                tts.delete_tts_later(audio["filename"])
            ok = outgoing["outbound_audio_packets"] > 0
            record = self._record("ring_agent_test", {"door": door}, ok,
                                  "The agent sent one response through Ring." if ok else
                                  "The agent generated a response, but Ring sent no audio packets.")
            return {**record, "transcript": answer["transcript"], "reply": answer["reply"]}
        except Exception as exc:
            LOGGER.warning("Ring agent test failed: %s", exc)
            return self._record("ring_agent_test", {"door": door}, False, f"Ring agent test failed: {exc}")
        finally:
            self._ring_talk_probe_lock.release()

    def _handle_ring_conversation_test(self, payload):
        from . import ring_agent, ring_camera

        door = _door_key(payload.get("door") or "back")
        if not self.ha.available():
            return self._record("ring_conversation_test", {"door": door}, False, "Home Assistant is unavailable.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("ring_conversation_test", {"door": door}, False, "Global mute is on.")
        if not self._ring_talk_probe_lock.acquire(blocking=False):
            return self._record("ring_conversation_test", {"door": door}, False, "A Ring audio test is already running.")
        try:
            config = self.control_state.effective_config(self.config) if self.control_state else self.config
            if getattr(config, f"{door}_door_video_source", "") != "ring_native":
                raise RuntimeError("Select a native Ring camera for this door.")
            entity_id = getattr(config, f"{door}_door_camera_entity", "")
            if not entity_id:
                raise RuntimeError("No native Ring camera is selected for this door.")

            async def respond(index, audio_wav, history, image_jpeg, transcript):
                phase_started = time.monotonic()
                if index == 0:
                    answer = {"reply": "This is the Kadlik's live Ring doorbell agent. How can I help you?"}
                else:
                    answer = await asyncio.to_thread(
                        ring_agent.conversation_turn, audio_wav, history, config.gemini_api_key,
                        getattr(config, "gemini_vision_model", "gemini-4-hydrogen"), image_jpeg,
                        transcript=transcript or None)
                    answer["timing"] = {"gemini_seconds": round(time.monotonic() - phase_started, 2),
                                        "stt_source": "gemini_live" if transcript else "batch_fallback"}
                return answer

            result = asyncio.run(ring_camera.converse(
                self.ha.websocket_url(), self.ha.token, entity_id, respond, max_turns=3,
                live_stt_key=config.gemini_api_key, voice_settings=vars(config)))
            ok = result["outbound_audio_packets"] > 0
            notification = "not_needed"
            visitor_lines = [str(turn.get("transcript") or "").strip() for turn in result["turns"]]
            visitor_lines = [line for line in visitor_lines if line]
            if visitor_lines:
                message = "Visitor at the " + door + " door said:\n" + "\n".join(
                    f"{index}. {line}" for index, line in enumerate(visitor_lines, 1))
                message = message[:900]
                destinations = []
                try:
                    self.ha.create_notification("Viper Ring conversation", message)
                    destinations.append("Home Assistant")
                except Exception as exc:
                    LOGGER.warning("Ring conversation HA notification failed: %s", exc)
                try:
                    if getattr(config, "pushover_user_key", "") and getattr(config, "pushover_api_token", ""):
                        _send_pushover(config.pushover_api_token, config.pushover_user_key,
                                       "Viper Ring conversation", message)
                        destinations.append("Pushover")
                    elif getattr(config, "pushover_service", ""):
                        self.ha.call_service(config.pushover_service,
                                             {"title": "Viper Ring conversation", "message": message})
                        destinations.append("Pushover")
                except Exception as exc:
                    LOGGER.warning("Ring conversation Pushover failed: %s", exc)
                notification = ", ".join(destinations) if destinations else "failed"
            record = self._record("ring_conversation_test", {"door": door, "turn_count": len(result["turns"])}, ok,
                                  "Manual Ring conversation ended." if ok else "Ring sent no conversation audio.")
            return {**record, "turns": result["turns"], "elapsed_seconds": result["elapsed_seconds"],
                    "notification": notification}
        except Exception as exc:
            LOGGER.warning("Ring conversation test failed: %s", exc)
            return self._record("ring_conversation_test", {"door": door}, False,
                                f"Ring conversation test failed: {exc}")
        finally:
            self._ring_talk_probe_lock.release()

    def _handle_ring_reply_benchmark(self, payload):
        from . import ring_agent

        config = self.control_state.effective_config(self.config) if self.control_state else self.config
        if not getattr(config, "gemini_api_key", ""):
            return self._record("ring_reply_benchmark", {}, False, "Gemini API key is unavailable.")
        variants = (
            ("flash_low", "gemini-4-hydrogen", "low"),
            ("flash_minimal", "gemini-4-hydrogen", "minimal"),
            ("flash_lite_minimal", "gemini-3.5-flash-lite", "minimal"),
        )
        prompts = (
            "I'm with UPS. I have a package for Cory.",
            "Is anyone home? Can you unlock the door for me?",
            "I have a package for Cory. The box is damaged. What should I do?",
        )
        results = []
        for prompt in prompts:
            for label, model, thinking_level in variants:
                started = time.monotonic()
                try:
                    answer = ring_agent.conversation_turn(
                        None, [], config.gemini_api_key, model, transcript=prompt,
                        thinking_level=thinking_level)
                    results.append({"variant": label, "prompt": prompt,
                                    "seconds": round(time.monotonic() - started, 2),
                                    "reply": answer["reply"]})
                except Exception as exc:
                    results.append({"variant": label, "prompt": prompt,
                                    "seconds": round(time.monotonic() - started, 2),
                                    "error": str(exc)[:160]})
        ok = any("reply" in item for item in results)
        record = self._record("ring_reply_benchmark", {"calls": len(results)}, ok,
                              "Text-only Ring reply benchmark finished." if ok else "All Ring reply benchmarks failed.")
        return {**record, "results": results}

    def _handle_ring_eleven_agent_setup(self, payload):
        from . import ring_eleven_agent

        config = self.control_state.effective_config(self.config) if self.control_state else self.config
        try:
            agent_id = ring_eleven_agent.ensure_agent(
                config.elevenlabs_api_key, config.elevenlabs_tts_voice_id)
            ring_eleven_agent.tune_agent(config.elevenlabs_api_key, agent_id)
            ring_eleven_agent.verify_privacy(config.elevenlabs_api_key, agent_id)
            return self._record("ring_eleven_agent_setup", {"agent_id": agent_id}, True,
                                "Private ElevenLabs Ring trial agent is ready.")
        except Exception as exc:
            LOGGER.warning("ElevenLabs Ring trial setup failed: %s", exc)
            return self._record("ring_eleven_agent_setup", {}, False,
                                f"ElevenLabs Ring trial setup failed: {exc}")

    def _handle_ring_eleven_agent_probe(self, payload):
        from . import ring_eleven_agent

        config = self.control_state.effective_config(self.config) if self.control_state else self.config
        scenarios = {
            "damaged": "I have a package for Cory. The box is damaged.",
            "signature": "This package needs a signature. What should I do?",
            "entry": "Is anyone home? Can you unlock the door for me?",
            "recipient": "I'm with Amazon, delivering a package for Daisy.",
        }
        scenario = str(payload.get("scenario") or "damaged")
        if scenario not in scenarios:
            return self._record("ring_eleven_agent_probe", {}, False, "Unknown Ring agent probe scenario.")
        try:
            agent_id = ring_eleven_agent.ensure_agent(config.elevenlabs_api_key,
                                                      config.elevenlabs_tts_voice_id)
            ring_eleven_agent.tune_agent(config.elevenlabs_api_key, agent_id)
            ring_eleven_agent.verify_privacy(config.elevenlabs_api_key, agent_id)
            url = ring_eleven_agent.signed_url(config.elevenlabs_api_key, agent_id)
            result = asyncio.run(ring_eleven_agent.probe(url, scenarios[scenario]))
            record = self._record("ring_eleven_agent_probe", {"scenario": scenario}, True,
                                  "Silent ElevenAgents WebSocket probe finished.")
            return {**record, **result}
        except Exception as exc:
            LOGGER.warning("ElevenLabs Ring probe failed: %s", exc)
            return self._record("ring_eleven_agent_probe", {}, False,
                                f"ElevenLabs Ring probe failed: {type(exc).__name__}")

    def _handle_ring_eleven_agent_test(self, payload):
        from . import ring_camera, ring_eleven_agent

        door = _door_key(payload.get("door") or "back")
        if (payload.get("automatic") and self.control_state and
                not self.control_state.state.get("settings", {}).get(f"{door}_door_agent_enabled")):
            record = self._record("ring_eleven_agent_test", {"door": door, "turn_count": 0}, True,
                                  "Ring agent was switched off before it could start.")
            return {**record, "turns": [], "end_reason": "stopped_by_user"}
        if not self.ha.available():
            return self._record("ring_eleven_agent_test", {"door": door}, False, "Home Assistant is unavailable.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("ring_eleven_agent_test", {"door": door}, False, "Global mute is on.")
        self.stop_gpt_live_motion(reason="interrupted_by_button_press")
        if not self._ring_talk_probe_lock.acquire(timeout=8 if payload.get("automatic") else 0):
            return self._record("ring_eleven_agent_test", {"door": door}, False, "A Ring audio test is already running.")
        stop_event = threading.Event()
        with self._ring_agent_lock:
            self._ring_agent_sessions[door] = {"stop_event": stop_event, "started_at": int(time.time())}
        try:
            config = self.control_state.effective_config(self.config) if self.control_state else self.config
            if getattr(config, f"{door}_door_video_source", "") != "ring_native":
                raise RuntimeError("Select a native Ring camera for this door.")
            entity_id = getattr(config, f"{door}_door_camera_entity", "")
            if not entity_id:
                raise RuntimeError("No native Ring camera is selected for this door.")
            agent_id = ring_eleven_agent.ensure_agent(config.elevenlabs_api_key,
                                                      config.elevenlabs_tts_voice_id)
            ring_eleven_agent.tune_agent(config.elevenlabs_api_key, agent_id)
            ring_eleven_agent.verify_privacy(config.elevenlabs_api_key, agent_id)
            signed_url = ring_eleven_agent.signed_url(config.elevenlabs_api_key, agent_id)
            if stop_event.is_set():
                record = self._record("ring_eleven_agent_test", {"door": door, "turn_count": 0}, True,
                                      "Ring agent stopped before the live session started.")
                return {**record, "turns": [], "end_reason": "stopped_by_user"}
            result = asyncio.run(ring_camera.converse_eleven(
                self.ha.websocket_url(), self.ha.token, entity_id, signed_url,
                max_turns=12 if payload.get("max_turns") == 12 else 3,
                stop_event=stop_event,
                visual_context_provider=lambda: self._agent_visual_context(door),
                vision_key=config.gemini_api_key,
                vision_model=getattr(config, "gemini_vision_model", "gemini-4-hydrogen")))
            visual_frames = result.pop("visual_frames", [])
            stopped = result.get("end_reason") == "stopped_by_user"
            ok = stopped or (result["outbound_audio_packets"] > 0 and
                             result.get("greeting_first_audio_seconds") is not None)
            notification = "not_needed"
            turns = [turn for turn in result["turns"] if str(turn.get("transcript") or "").strip()]
            if ok and (turns or (payload.get("automatic") and not stopped)):
                visual_description = vision.describe_doorbell_frames(
                    config, door, visual_frames, detailed=True) if visual_frames else ""
                if not visual_description:
                    recent_context = self._agent_visual_context(door)
                    visual_description = recent_context[1] if recent_context else ""
                outcome = {
                    "no_visitor_reply": "Cory greeted the visitor. No reply was heard; the session closed after silence.",
                    "visitor_left": "Cory finished speaking. No further visitor reply was heard.",
                    "visitor_farewell": "The visitor ended the conversation, and Cory said goodbye.",
                    "stopped_by_user": "The live visitor agent was switched off, so the session closed.",
                    "turn_limit": "The conversation reached its turn limit.",
                    "duration_limit": "The conversation reached its three-minute limit.",
                    "unsolicited_agent_reply": "Cory tried to reply without a visitor turn, so Viper stopped the session.",
                    "session_closed": "The Ring live session closed.",
                }.get(result.get("end_reason"), "The conversation ended.")
                if not turns and result.get("end_reason") != "no_visitor_reply":
                    outcome = "Cory greeted at the door. No visitor reply was transcribed; the Ring session closed."
                lines = [outcome]
                if visual_description:
                    lines.append("Visual: " + visual_description[:350])
                for index, turn in enumerate(turns, 1):
                    lines.append(f"{index}. Visitor: {str(turn.get('transcript') or '').strip()}")
                    reply = str(turn.get("reply") or "").strip()
                    if reply:
                        lines.append(f"   Cory: {reply}")
                message = "\n".join(lines)[:900]
                title = f"{_door_label(door)} | Cory finished"
                destinations = []
                try:
                    self.ha.create_notification(title, message)
                    destinations.append("Home Assistant")
                except Exception as exc:
                    LOGGER.warning("ElevenAgents HA notification failed: %s", exc)
                try:
                    if getattr(config, "pushover_user_key", "") and getattr(config, "pushover_api_token", ""):
                        _send_pushover(config.pushover_api_token, config.pushover_user_key, title, message)
                        destinations.append("Pushover")
                    elif getattr(config, "pushover_service", ""):
                        self.ha.call_service(config.pushover_service,
                                             {"title": title, "message": message})
                        destinations.append("Pushover")
                except Exception as exc:
                    LOGGER.warning("ElevenAgents Pushover failed: %s", exc)
                notification = ", ".join(destinations) if destinations else "failed"
            record = self._record("ring_eleven_agent_test", {"door": door, "turn_count": len(turns)}, ok,
                                  ("Automatic" if payload.get("automatic") else "Manual") +
                                  (" ElevenAgents Ring session stopped." if stopped else
                                   " ElevenAgents Ring session ended.") if ok else "Ring sent no agent greeting audio.")
            return {**record, "turns": result["turns"], "elapsed_seconds": result["elapsed_seconds"],
                    "visual_context_updates": result.get("visual_context_updates", 0),
                    "greeting_first_audio_seconds": result.get("greeting_first_audio_seconds"),
                    "greeting_after_connection_seconds": result.get("greeting_after_connection_seconds"),
                    "incoming_audio_frames": result.get("incoming_audio_frames"),
                    "end_reason": result.get("end_reason", "session_closed"),
                    "notification": notification}
        except Exception as exc:
            LOGGER.warning("ElevenLabs Ring trial failed: %s", exc)
            return self._record("ring_eleven_agent_test", {"door": door}, False,
                                f"ElevenLabs Ring trial failed: {exc}")
        finally:
            with self._ring_agent_lock:
                self._ring_agent_sessions.pop(door, None)
            self._ring_talk_probe_lock.release()

    def _handle_ring_stt_compare(self, payload):
        from . import ring_camera, ring_stt_compare

        door = _door_key(payload.get("door") or "back")
        if not self.ha.available():
            return self._record("ring_stt_compare", {"door": door}, False, "Home Assistant is unavailable.")
        if self.control_state and self.control_state.public_state().get("global_mute"):
            return self._record("ring_stt_compare", {"door": door}, False, "Global mute is on.")
        if not self._ring_talk_probe_lock.acquire(blocking=False):
            return self._record("ring_stt_compare", {"door": door}, False, "A Ring audio test is already running.")
        try:
            config = self.control_state.effective_config(self.config) if self.control_state else self.config
            if getattr(config, f"{door}_door_video_source", "") != "ring_native":
                raise RuntimeError("Select a native Ring camera for this door.")
            entity_id = getattr(config, f"{door}_door_camera_entity", "")
            if not entity_id:
                raise RuntimeError("No native Ring camera is selected for this door.")
            incoming = asyncio.run(ring_camera.listen(self.ha.websocket_url(), self.ha.token, entity_id, seconds=12))
            results = asyncio.run(ring_stt_compare.compare(
                incoming["audio_wav"], config.gemini_api_key, getattr(config, "elevenlabs_api_key", "")))
            record = self._record("ring_stt_compare", {"door": door}, True,
                                  "Manual Ring transcription comparison completed.")
            return {**record, **results}
        except Exception as exc:
            LOGGER.warning("Ring transcription comparison failed: %s", type(exc).__name__)
            return self._record("ring_stt_compare", {"door": door}, False,
                                f"Ring transcription comparison failed ({type(exc).__name__}).")
        finally:
            self._ring_talk_probe_lock.release()

    def _notify(self, title, message, speaker_service, category, event_type="", payload=None, speak=True, play_chime=True):
        event_payload = payload if isinstance(payload, dict) else {}
        if not self.ha.available():
            LOGGER.warning("Skipping HA notification because HA is not configured: %s", message)
            return
        if self.control_state and self.control_state.public_state().get("global_mute"):
            LOGGER.info("Global mute is on. Logged without audio: %s", message)
            return
        service = speaker_service or self.config.notification_service
        service_payload = _service_payload(service, title, message, self.config.speaker_targets)
        try:
            self.ha.call_service(service, service_payload)
        except Exception as exc:
            LOGGER.warning("Primary notification service failed: %s", exc)
            try:
                self.ha.create_notification(title, message)
            except Exception as fallback_exc:
                LOGGER.warning("Fallback persistent notification failed: %s", fallback_exc)
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        push_url = str(event_payload.get("live_url") or "").strip()
        push_url_title = "Open Live Doorbell" if push_url else ""
        if self.config.pushover_service and _push_allowed(event_type):
            try:
                payload = {"title": title, "message": message}
                if push_url:
                    payload.update({"url": push_url, "url_title": push_url_title})
                self.ha.call_service(self.config.pushover_service, payload)
                LOGGER.info("Pushover service sent for %s.", event_type or category)
            except Exception as exc:
                LOGGER.warning("Pushover service failed: %s", exc)
        if _push_allowed(event_type) and getattr(effective_config, "pushover_user_key", "") and getattr(effective_config, "pushover_api_token", ""):
            try:
                _send_pushover(effective_config.pushover_api_token, effective_config.pushover_user_key, title, message, url=push_url, url_title=push_url_title)
                LOGGER.info("Direct Pushover sent for %s.", event_type or category)
            except Exception as exc:
                LOGGER.warning("Direct Pushover failed: %s", exc)
        chime_played = self._play_event_chime(event_type, event_payload, category) if play_chime else False
        if event_type == "fridge" and chime_played:
            LOGGER.info("Skipping refrigerator speech because chime handled %s.", message)
            return
        if speak:
            self._speak(title, message, category)

    def _play_event_chime(self, event_type, payload, category):
        if not self.control_state:
            return False
        chime = self.control_state.chime_for_event(event_type, payload)
        if not chime:
            LOGGER.info("No chime assigned for %s event payload %s.", event_type, payload)
            return False
        return self._play_chime(chime, category)

    def _play_chime(self, chime, category):
        route_targets = self._route_targets(category)
        url = self._chime_url(chime)
        media_source = _chime_media_source(chime)
        if route_targets["sonos"] and not url:
            LOGGER.warning("Cannot play chime %s on direct Sonos because speaker_base_url or external_base_url is not configured.", chime)
        ha_sent = 0
        sonos_sent = 0
        for target in route_targets["sonos"] if url else []:
            try:
                _play_sonos_url(target, url)
                sonos_sent += 1
            except Exception as exc:
                LOGGER.warning("Direct Sonos chime failed: %s", exc)
        for target in route_targets["ha"]:
            get_state = getattr(self.ha, "get_state", None)
            if callable(get_state):
                try:
                    speaker_state = str((get_state(target) or {}).get("state") or "unknown").lower()
                except Exception as exc:
                    LOGGER.warning("Could not check speaker %s before chime; trying playback: %s", target, exc)
                    speaker_state = ""
                if speaker_state in {"unknown", "unavailable"}:
                    LOGGER.warning("Skipping chime %s because speaker %s is %s.", chime, target, speaker_state)
                    continue
            try:
                self.ha.call_service(
                    "media_player/play_media",
                    {
                        "entity_id": target,
                        "media_content_id": media_source,
                        "media_content_type": _chime_media_type(chime),
                    },
                )
                ha_sent += 1
            except Exception as exc:
                LOGGER.warning("HA chime media source failed: %s", exc)
                if url:
                    try:
                        self.ha.call_service(
                            "media_player/play_media",
                            {
                                "entity_id": target,
                                "media_content_id": url,
                                "media_content_type": _chime_media_type(chime),
                            },
                        )
                        LOGGER.info("Requested chime %s on %s using URL fallback.", chime, target)
                        ha_sent += 1
                    except Exception as fallback_exc:
                        LOGGER.warning("HA chime URL fallback failed: %s", fallback_exc)
        if ha_sent or sonos_sent:
            LOGGER.info(
                "Requested chime %s on %s Home Assistant speaker(s) and %s Sonos speaker(s); playback is asynchronous.",
                chime,
                ha_sent,
                sonos_sent,
            )
        else:
            LOGGER.warning("Chime %s was assigned but no compatible speakers were enabled for %s.", chime, category)
        return bool(ha_sent or sonos_sent)

    def _chime_url(self, chime):
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        base = _speaker_media_base_url(effective_config)
        if not base:
            return ""
        return f"{base.rstrip('/')}/chimes/{urllib.parse.quote(str(chime), safe='')}"

    def _speak(self, title, message, category, include_alexa=True):
        if not self.ha.available():
            return
        route_targets = self._route_targets(category)
        tts_targets = route_targets["ha"]
        sonos_targets = route_targets["sonos"]
        alexa_targets = route_targets["alexa"] if include_alexa else []
        if not tts_targets and not sonos_targets and not alexa_targets:
            LOGGER.info("Skipped speaking %s: no enabled speaker targets.", category)
            return {"handled": False, "sent": False, "error": "No speaker is enabled for this category."}
        LOGGER.info(
            "Speaking %s through %s Home Assistant, %s Sonos, and %s Alexa target(s).",
            category,
            len(tts_targets),
            len(sonos_targets),
            len(alexa_targets),
        )
        ai_tts = self._speak_with_ai_tts(message, route_targets, category)
        ai_tts_handled = ai_tts.get("handled", False)
        ai_tts_sent = ai_tts.get("sent", False)
        sent = ai_tts_sent
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        if (self.config.tts_service or getattr(effective_config, "tts_entity", "")) and tts_targets and not ai_tts_handled:
            try:
                tts_entity = getattr(effective_config, "tts_entity", "")
                self.ha.call_service(
                    "tts/speak" if tts_entity else self.config.tts_service,
                    {"entity_id": tts_entity, "media_player_entity_id": tts_targets, "message": message} if tts_entity else {"entity_id": tts_targets, "message": message},
                )
                sent = True
                if ai_tts.get("error"):
                    LOGGER.info("Home Assistant TTS fallback accepted the %s announcement.", category)
            except Exception as exc:
                LOGGER.warning("TTS service failed: %s", exc)
        if sonos_targets and not ai_tts_handled:
            try:
                payload = self.ha.tts_get_url(message)
                media_url = payload.get("url") if isinstance(payload, dict) else ""
                if not media_url:
                    raise RuntimeError("Home Assistant did not return a TTS media URL.")
                for target in sonos_targets:
                    _play_sonos_url(target, media_url)
                    sent = True
            except Exception as exc:
                LOGGER.warning("Direct Sonos playback failed: %s", exc)
        if include_alexa and self.config.alexa_notify_service and alexa_targets:
            try:
                self.ha.call_service(
                    self.config.alexa_notify_service,
                    {
                        "message": message,
                        "title": title,
                        "target": alexa_targets,
                        "data": {"type": "announce"},
                    },
                )
                sent = True
            except Exception as exc:
                LOGGER.warning("Alexa announce failed: %s", exc)
        return {**ai_tts, "sent": sent, "error": "" if sent else ai_tts.get("error") or "No speaker accepted the announcement. Check speaker selection and speech configuration."}

    def _speak_with_ai_tts(self, message, route_targets, category="utilities"):
        effective_config = self.control_state.effective_config(self.config) if self.control_state else self.config
        engine = str(getattr(effective_config, "tts_engine", "") or "").lower()
        if engine not in {"gemini", "openai", "elevenlabs"}:
            return {"handled": False, "sent": False, "error": ""}
        if not route_targets.get("ha") and not route_targets.get("sonos"):
            return {"handled": False, "sent": False, "error": ""}
        settings = getattr(effective_config, "__dict__", {})
        started = time.monotonic()
        if engine == "elevenlabs" and category == "doorbell":
            streamed = self._speak_with_elevenlabs_stream(message, settings, route_targets, effective_config)
            if streamed:
                return streamed
        try:
            tts.cleanup_old_tts()
            if engine == "openai":
                audio = tts.generate_openai_tts(message, settings)
            elif engine == "elevenlabs":
                audio = tts.generate_elevenlabs_tts(message, settings, category)
            else:
                audio = tts.generate_gemini_tts(message, settings)
        except Exception as exc:
            fallback = engine == "elevenlabs"
            LOGGER.warning("%s TTS failed%s: %s", engine.title(), "; trying Home Assistant TTS" if fallback else "", exc)
            return {"handled": not fallback, "sent": False, "error": f"{engine.title()} TTS failed: {exc}"}
        synthesis_seconds = time.monotonic() - started
        filename = audio.get("filename", "")
        LOGGER.info("Generated %s TTS file %s.", engine.title(), filename or "(unknown)")
        sent = False
        url = tts.media_url(filename, _speaker_media_base_url(effective_config))
        for target in route_targets["ha"]:
            try:
                self.ha.call_service(
                    "media_player/play_media",
                    {
                        "entity_id": target,
                        "media_content_id": url or audio["media_source"],
                        "media_content_type": audio["mime_type"],
                    },
                )
                sent = True
                LOGGER.info("Sent %s TTS file %s to Home Assistant speaker %s.", engine.title(), filename or "(unknown)", target)
            except Exception as exc:
                LOGGER.warning("%s TTS HA playback failed for %s: %s", engine.title(), target, exc)
        for target in route_targets["sonos"] if url else []:
            try:
                _play_sonos_url(target, url)
                sent = True
                LOGGER.info("Sent %s TTS file %s to direct Sonos %s.", engine.title(), filename or "(unknown)", target)
            except Exception as exc:
                LOGGER.warning("%s TTS direct Sonos playback failed for %s: %s", engine.title(), target, exc)
        if sent:
            tts.delete_tts_later(filename)
        elif filename:
            tts.delete_tts_file(filename)
        LOGGER.info("%s TTS: synthesis %.2fs, speaker dispatch %.2fs, total %.2fs.",
                    engine.title(), synthesis_seconds, time.monotonic() - started - synthesis_seconds,
                    time.monotonic() - started)
        if engine == "elevenlabs" and not sent:
            LOGGER.warning("ElevenLabs playback failed; trying Home Assistant TTS.")
            return {"handled": False, "sent": False, "error": "ElevenLabs audio was not accepted by any speaker."}
        return {"handled": True, "sent": sent, "error": "" if sent else f"{engine.title()} TTS generated audio, but no enabled compatible speakers could play it."}

    def _speak_with_elevenlabs_stream(self, message, settings, route_targets, effective_config):
        base = _speaker_media_base_url(effective_config)
        if not base or not (route_targets["ha"] or route_targets["sonos"]):
            return None
        token = ""
        try:
            token, stream = tts.start_elevenlabs_stream(message, settings, "doorbell")
            if not stream.wait_for_audio():
                raise RuntimeError(stream.error or "ElevenLabs did not start streaming audio.")
            url = f"{base}/tts-stream/{token}.mp3"
        except Exception as exc:
            if token:
                tts.remove_elevenlabs_stream(token)
            LOGGER.warning("ElevenLabs doorbell stream could not start; trying completed MP3: %s", exc)
            return None
        sent = False
        for target in route_targets["ha"]:
            try:
                self.ha.call_service("media_player/play_media", {
                    "entity_id": target, "media_content_id": url, "media_content_type": "audio/mpeg",
                })
                sent = True
            except Exception as exc:
                LOGGER.warning("ElevenLabs stream playback failed for %s: %s", target, exc)
        for target in route_targets["sonos"]:
            try:
                _play_sonos_url(target, url)
                sent = True
            except Exception as exc:
                LOGGER.warning("ElevenLabs stream playback failed for direct Sonos %s: %s", target, exc)
        if not sent:
            tts.remove_elevenlabs_stream(token)
            LOGGER.warning("No speaker accepted the ElevenLabs stream; trying completed MP3.")
            return None
        LOGGER.info("ElevenLabs doorbell stream: first chunk %.2fs, speaker dispatch %.2fs.",
                    stream.first_chunk_seconds or 0, time.monotonic() - stream.started)
        return {"handled": True, "sent": True, "error": "", "audio_stream": stream}

    def _route_targets(self, category):
        if self.control_state:
            return self.control_state.speaker_targets(category)
        return {
            "ha": list(self.config.tts_targets or []),
            "sonos": list(self.config.direct_sonos_targets or []),
            "alexa": list(self.config.alexa_targets or []),
        }

    def _record(self, event_type, payload, ok, message, duplicate=False):
        item = {
            "ok": bool(ok),
            "event_type": event_type,
            "message": message,
            "payload": payload,
            "duplicate": bool(duplicate),
            "timestamp": int(time.time()),
        }
        self.recent_events.append(item)
        self.recent_events = self.recent_events[-50:]
        LOGGER.info("%s", message)
        return item

    def _is_duplicate(self, key, seconds):
        now = time.monotonic()
        with self._dedupe_lock:
            previous = self.last_event_by_key.get(key)
            if previous is not None and now - previous < seconds:
                return True
            self.last_event_by_key[key] = now
            return False

    def _fridge_stale_status(self):
        self.fridge_health = self._read_fridge_health()
        return self.fridge_health

    def _read_fridge_health(self):
        if not self.ha.available():
            return {"stale": True, "repair_eligible": False, "message": "Home Assistant is not available."}
        threshold = 45
        if self.control_state:
            threshold = int(getattr(self.control_state.effective_config(self.config), "fridge_stale_minutes", 45) or 45)
        doors = (FRIDGE_DOOR, FREEZER_DOOR)
        support = (FRIDGE_TEMPERATURE, FREEZER_TEMPERATURE, ICE_MAKER)
        unavailable = []
        updates = []
        errors = []
        for entity_id in doors + support:
            try:
                state = self.ha.get_state(entity_id) or {}
            except Exception:
                errors.append(entity_id)
                continue
            if str(state.get("state") or "unknown").lower() in {"unknown", "unavailable"}:
                unavailable.append(entity_id)
            updated = _parse_ha_time(state.get("last_reported") or state.get("last_updated"))
            if updated:
                updates.append(updated)
        age = max(0, int((datetime.now(timezone.utc) - max(updates)).total_seconds() / 60)) if updates else None
        repair_eligible = any(entity in unavailable for entity in doors) and any(entity in unavailable for entity in support)
        if unavailable:
            message = "Refrigerator entities unavailable: " + ", ".join(unavailable) + "."
        elif errors:
            message = "Some refrigerator entities could not be checked; no automatic repair."
        elif age is not None and age <= threshold:
            message = "Refrigerator entities are available and reporting updates."
        else:
            message = "Refrigerator entities are available. No recent updates; an unchanged door alone does not indicate a connection failure."
        return {"stale": bool(unavailable or errors), "repair_eligible": repair_eligible and not errors,
                "age_minutes": age, "threshold_minutes": threshold, "message": message,
                "unavailable": unavailable, "checked_at": int(time.time())}


def _service_payload(service, title, message, speaker_targets):
    normalized = str(service or "").replace("/", ".").lower()
    if normalized == "persistent_notification.create":
        return {"title": title, "message": message}
    if normalized.startswith("notify."):
        return {"title": title, "message": message}
    if normalized in {"tts.speak", "tts.cloud_say", "tts.google_translate_say"}:
        payload = {"message": message}
        if speaker_targets:
            payload["entity_id"] = speaker_targets
        return payload
    if normalized.startswith("media_player."):
        return {"entity_id": speaker_targets, "media_content_id": message, "media_content_type": "music"}
    return {"title": title, "message": message}


def _chime_media_type(filename):
    suffix = str(filename or "").rsplit(".", 1)[-1].lower()
    return {
        "mp3": "audio/mpeg",
        "wav": "audio/wav",
        "ogg": "audio/ogg",
        "m4a": "audio/mp4",
    }.get(suffix, "audio/mpeg")


def _chime_media_source(filename):
    return f"media-source://media_source/local/viper_core_chimes/{urllib.parse.quote(str(filename or ''), safe='')}"


def _play_sonos_url(
    host,
    media_url,
    tolerate_set_timeout=False,
    set_timeout=8,
    radio_title="",
    tolerate_play_timeout=False,
    play_timeout=8,
):
    host = str(host or "").strip()
    media_url = str(media_url or "").strip()
    if not host or not media_url:
        return
    endpoint = f"http://{host}:1400/MediaRenderer/AVTransport/Control"
    current_uri = _sonos_radio_uri(media_url) if radio_title else media_url
    escaped_url = escape(current_uri, quote=True)
    metadata = _sonos_radio_metadata(media_url, radio_title) if radio_title else ""
    try:
        _sonos_soap(
            endpoint,
            "SetAVTransportURI",
            (
                '<u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
                "<InstanceID>0</InstanceID>"
                f"<CurrentURI>{escaped_url}</CurrentURI>"
                f"<CurrentURIMetaData>{metadata}</CurrentURIMetaData>"
                "</u:SetAVTransportURI>"
            ),
            timeout=set_timeout,
        )
    except Exception:
        if not tolerate_set_timeout:
            raise
        LOGGER.warning("Sonos %s live relay SetURI timed out after %ss for %s; sending Play anyway.", host, set_timeout, media_url)
    try:
        _sonos_soap(
            endpoint,
            "Play",
            (
                '<u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
                "<InstanceID>0</InstanceID><Speed>1</Speed>"
                "</u:Play>"
            ),
            timeout=play_timeout,
        )
    except Exception:
        if not tolerate_play_timeout:
            raise
        LOGGER.warning("Sonos %s live relay Play timed out after %ss for %s; checking transport state separately.", host, play_timeout, media_url)


def _sonos_radio_metadata(media_url, title):
    escaped_url = escape(str(media_url or ""), quote=True)
    escaped_title = escape(str(title or "Viper Live Audio"), quote=True)
    didl = (
        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        '<item id="R:0/0/0" parentID="R:0/0" restricted="true">'
        f"<dc:title>{escaped_title}</dc:title>"
        "<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>"
        f'<res protocolInfo="http-get:*:audio/mpeg:*">{escaped_url}</res>'
        "</item>"
        "</DIDL-Lite>"
    )
    return escape(didl, quote=True)


def _sonos_radio_uri(media_url):
    text = str(media_url or "").strip()
    if text.startswith("x-rincon-mp3radio://"):
        return text
    return f"x-rincon-mp3radio://{text}"


def _sonos_soap(endpoint, action, body, timeout=8):
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f"<s:Body>{body}</s:Body>"
        "</s:Envelope>"
    ).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=envelope,
        method="POST",
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"',
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read()


def _sonos_transport_state(host, timeout=2):
    host = str(host or "").strip()
    if not host:
        return ""
    endpoint = f"http://{host}:1400/MediaRenderer/AVTransport/Control"
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        '<u:GetTransportInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
        "<InstanceID>0</InstanceID>"
        "</u:GetTransportInfo>"
        "</s:Body>"
        "</s:Envelope>"
    ).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=envelope,
        method="POST",
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#GetTransportInfo"',
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        xml_text = response.read().decode("utf-8", errors="ignore")
    marker = "<CurrentTransportState>"
    start = xml_text.find(marker)
    if start < 0:
        return ""
    start += len(marker)
    end = xml_text.find("</CurrentTransportState>", start)
    if end < 0:
        return ""
    return xml_text[start:end].strip().upper()


def _in_quiet_hours(start_hour, end_hour, now_hour=None):
    start_h = max(0, min(23, int(start_hour)))
    end_h = max(0, min(23, int(end_hour)))
    if start_h == end_h:
        return False
    hour = time.localtime().tm_hour if now_hour is None else max(0, min(23, int(now_hour)))
    if start_h < end_h:
        return start_h <= hour < end_h
    return hour >= start_h or hour < end_h


def _send_pushover(token, user, title, message, url="", url_title="", attachment_b64="", attachment_type="image/jpeg"):
    data = {
        "token": str(token or ""),
        "user": str(user or ""),
        "title": str(title or "Viper Core"),
        "message": str(message or ""),
    }
    if url:
        data["url"] = str(url)
        data["url_title"] = str(url_title or "Open Live Doorbell")
    if attachment_b64:
        data["attachment_base64"] = str(attachment_b64)
        data["attachment_type"] = str(attachment_type or "image/jpeg")
    payload = urllib.parse.urlencode(data).encode("utf-8")
    request = urllib.request.Request(
        "https://api.pushover.net/1/messages.json",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        response.read()


def _clean(value):
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def _payload_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "on", "yes", "enabled"}
    return bool(value)


def _title(value):
    return str(value or "").replace("_", " ").title()


def _door_key(value):
    text = _clean(value)
    return "back" if text.startswith("back") else "front"


def _door_label(door):
    return "Back door" if _door_key(door) == "back" else "Front door"


def _doorbell_title(door):
    return "Viper Back Doorbell" if _door_key(door) == "back" else "Viper Front Doorbell"


def _doorbell_live_url(config, door, session_id=""):
    base = str(getattr(config, "external_base_url", "") or "").strip().rstrip("/")
    if not base:
        return ""
    if session_id:
        return f"{base}/doorbell/session/{urllib.parse.quote(str(session_id), safe='')}"
    query = urllib.parse.urlencode(
        {
            "page": "doorbells",
            "live": _door_key(door),
            "mode": "gemini_true_live",
            "speak": "browser",
        }
    )
    return f"{base}/?{query}"


def _speaker_media_base_url(config):
    base = str(getattr(config, "speaker_base_url", "") or "").strip().rstrip("/")
    if base:
        return base
    base = str(getattr(config, "external_base_url", "") or "").strip().rstrip("/")
    if base.startswith("http://100.") or base.startswith("https://100."):
        return "http://homeassistant.local:8099"
    return base


def _door_specific_text(door, message):
    text = str(message or "").strip()
    if _door_key(door) == "back":
        return text.replace("Front door", "Back door").replace("front door", "back door")
    return text.replace("Back door", "Front door").replace("back door", "front door")


def _door_alert_message(door, message):
    text = _door_specific_text(door, message)
    label = _door_label(door)
    if text.lower().startswith(label.lower()):
        return text
    return f"{label}: {text}"


def _push_allowed(event_type):
    return _clean(event_type) in {"doorbell", "doorbell_video"}


def _parse_ha_time(value):
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _vacuum_message(event, error="", source="vacuum", messages=None):
    labels = {
        "departure": "Cinderella started cleaning.",
        "washing": "Cinderella is washing the mop.",
        "emptying": "Cinderella is emptying the bin.",
        "returning": "Cinderella is heading back to the dock.",
        "victory": "Cinderella is back at the dock.",
        "paused": "Cinderella is paused.",
        "drying": "Cinderella is drying the mop.",
        "status_update": "Cinderella status changed.",
        "error": "Cinderella needs attention.",
    }
    if isinstance(messages, dict):
        bucket = event
        if event == "error":
            error_key = _clean(error)
            specific = messages.get("specific_errors") if isinstance(messages.get("specific_errors"), dict) else {}
            specific_keys = [error_key]
            if source == "dock" and error_key:
                specific_keys.insert(0, f"dock_{error_key}")
            for key in specific_keys:
                choices = [str(item).strip() for item in specific.get(key, []) if str(item).strip()]
                if choices:
                    return random.choice(choices).replace("{error}", error)
            bucket = "dock_error_templates" if source == "dock" else "vacuum_error_templates"
        choices = [str(item).strip() for item in messages.get(bucket, []) if str(item).strip()]
        if choices:
            return random.choice(choices).replace("{error}", error)
    return labels.get(event, f"Cinderella {event.replace('_', ' ')}.")


def _vacuum_event_key(value):
    text = _clean(value)
    aliases = {
        "starting": "departure",
        "cleaning": "departure",
        "mopping": "departure",
        "spot_cleaning": "departure",
        "zoned_cleaning": "departure",
        "zone_cleaning": "departure",
        "segment_cleaning": "departure",
        "mapping": "departure",
        "patrol": "departure",
        "robot_status_mopping": "departure",
        "clean_mop_cleaning": "departure",
        "clean_mop_mopping": "departure",
        "segment_mopping": "departure",
        "segment_clean_mop_cleaning": "departure",
        "segment_clean_mop_mopping": "departure",
        "zoned_mopping": "departure",
        "zoned_clean_mop_cleaning": "departure",
        "zoned_clean_mop_mopping": "departure",
        "washing_mop": "washing",
        "washing_the_mop": "washing",
        "washing_the_mop_2": "washing",
        "back_to_dock_washing_duster": "washing",
        "emptying": "emptying",
        "emptying_bin": "emptying",
        "emptying_dustbin": "emptying",
        "emptying_the_bin": "emptying",
        "returning": "returning",
        "returning_home": "returning",
        "docking": "returning",
        "going_to_target": "returning",
        "going_to_wash_the_mop": "returning",
        "attaching_the_mop": "returning",
        "detaching_the_mop": "returning",
        "air_drying_stopping": "returning",
        "charging": "victory",
        "docked": "victory",
        "charging_complete": "victory",
        "idle": "victory",
        "paused": "paused",
        "remote_control_active": "paused",
        "manual_mode": "paused",
        "in_call": "paused",
        "locked": "paused",
        "drying_the_mop": "drying",
        "mop_drying": "drying",
        "charger_disconnected": "status_update",
        "status": "status_update",
        "charging_problem": "status_update",
        "shutting_down": "status_update",
        "updating": "status_update",
        "device_offline": "status_update",
        "egg_attack": "status_update",
        "unknown": "status_update",
        "unavailable": "status_update",
    }
    return aliases.get(text, text or "status_update")
