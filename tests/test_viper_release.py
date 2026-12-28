import unittest
import asyncio
import importlib
import json
import queue
import sys
import tempfile
import time
import zipfile
import re
from concurrent.futures import Future
from pathlib import Path
from html.parser import HTMLParser
from unittest import mock
from unittest.mock import patch
from PIL import Image

import viper_config as cfg
import viper_discovery as discovery
import viper_diagnostics as diagnostics
import viper_audio as audio
import viper_ha_package as ha_package
import viper_health
import viper_ha_recovery as ha_recovery
import viper_ha_listener as ha_listener
import viper_hvac as hvac
import viper_ha_client as ha_client
import viper_matter
import viper_runtime
import viper_system_health
import viper_vacuum as vacuum
import viper_ui_dashboard
import viper_ui_hvac as ui_hvac
import viper_ui_vacuum as ui_vacuum
import viper_vision as vision
import viper_ui_setup_wizard as setup_wizard
import viper_release_audit as release_audit
import accessibility_report
import main


class RemoteAccessibilityParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.buttons = []
        self.controls = []
        self.labels_for = set()
        self._button = None

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        parent_tags = [item[0] for item in self.stack]
        self.stack.append((tag, attrs_dict))
        if tag == "label" and attrs_dict.get("for"):
            self.labels_for.add(attrs_dict["for"])
        if tag == "button":
            self._button = {"attrs": attrs_dict, "text": "", "line": self.getpos()[0]}
        if tag in {"input", "select", "textarea"}:
            self.controls.append({
                "tag": tag,
                "attrs": attrs_dict,
                "line": self.getpos()[0],
                "inside_label": "label" in parent_tags,
            })

    def handle_endtag(self, tag):
        if tag == "button" and self._button is not None:
            self.buttons.append(self._button)
            self._button = None
        for idx in range(len(self.stack) - 1, -1, -1):
            if self.stack[idx][0] == tag:
                del self.stack[idx:]
                break

    def handle_data(self, data):
        if self._button is not None:
            self._button["text"] += data


def _rendered_text(text):
    return " ".join(str(text or "").split())


def _sample_states():
    return [
        {
            "entity_id": "vacuum.cinderella",
            "state": "docked",
            "attributes": {
                "friendly_name": "cinderella",
                "fan_speed": "max",
                "fan_speed_list": ["quiet", "balanced", "turbo", "max", "custom"],
            },
        },
        {
            "entity_id": "select.cinderella_mop_mode",
            "state": "standard",
            "attributes": {
                "friendly_name": "cinderella Mop mode",
                "options": ["off", "standard", "deep", "deep_plus"],
            },
        },
        {
            "entity_id": "select.cinderella_cleaning_mode",
            "state": "vacuum_and_mop",
            "attributes": {
                "friendly_name": "cinderella Cleaning mode",
                "options": ["vacuum_and_mop", "vacuum_only", "mop_only"],
            },
        },
        {
            "entity_id": "select.cinderella_mop_intensity",
            "state": "extreme",
            "attributes": {
                "friendly_name": "cinderella Mop intensity",
                "options": ["mild", "moderate", "intense", "extreme"],
            },
        },
        {
            "entity_id": "select.cinderella_dock_empty_mode",
            "state": "smart",
            "attributes": {
                "friendly_name": "cinderella Dock Empty mode",
                "options": ["off", "smart", "light", "balanced", "max"],
            },
        },
        {
            "entity_id": "number.cinderella_volume",
            "state": "90.0",
            "attributes": {
                "friendly_name": "cinderella Volume",
                "min": 0,
                "max": 100,
                "step": 1,
            },
        },
        {
            "entity_id": "switch.cinderella_dock_child_lock",
            "state": "off",
            "attributes": {"friendly_name": "cinderella Dock Child lock"},
        },
        {
            "entity_id": "button.cinderella_full_cleaning",
            "state": "unknown",
            "attributes": {"friendly_name": "cinderella Full Cleaning"},
        },
        {
            "entity_id": "sensor.cinderella_battery",
            "state": "100",
            "attributes": {"friendly_name": "cinderella Battery"},
        },
        {
            "entity_id": "binary_sensor.cinderella_charging",
            "state": "on",
            "attributes": {"friendly_name": "cinderella Charging"},
        },
    ]


def _sample_maps_response():
    return {
        "changed_states": [],
        "service_response": {
            "vacuum.cinderella": {
                "maps": [
                    {
                        "flag": 0,
                        "name": "",
                        "rooms": {
                            "1": "Living room",
                            "2": "Bathroom",
                            "7": "Kitchen",
                        },
                    }
                ]
            }
        },
    }


class FakeDashboard:
    def __init__(self):
        self.config = cfg.validate_and_normalize_config(
            {
                "ha_ip": "192.168.1.10",
                "ha_port": "8123",
                "ha_token": "test-token",
                "gemini_api_key": "test-key",
                "prompts": {"Standard": "Analyze this frame."},
                "active_prompt": "Standard",
                "speakers": {},
                "vacuum_rooms": {},
            }
        )
        self.saved = False
        self.service_calls = []
        self.last_video_analysis = {}
        self.last_video_followup_decision = {}
        self.video_analysis_requests = []

    def save_config(self):
        self.saved = True
        self.config = cfg.validate_and_normalize_config(self.config)

    def _call_ha_service_data(self, domain_service, data, **kwargs):
        self.service_calls.append((domain_service, data))
        return True

    def _call_ha_service_response(self, domain_service, data):
        self.service_calls.append((domain_service, data))
        return {"ok": True, "data": _sample_maps_response()}

    def _parse_roborock_rooms(self, data, entity_id):
        return main.ViperDashboard._parse_roborock_rooms(self, data, entity_id)

    def _sanitize_vacuum_rooms(self, rooms):
        return main.ViperDashboard._sanitize_vacuum_rooms(self, rooms)

    def _save_vacuum_rooms(self, entity_id, rooms):
        return main.ViperDashboard._save_vacuum_rooms(self, entity_id, rooms)

    def _run_manual_doorbell_video_analysis(self, side, seconds=None, source="test"):
        self.video_analysis_requests.append((side, seconds, source))


class ViperReleaseTests(unittest.TestCase):
    class ImmediateThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}

        def start(self):
            if self.target:
                self.target(*self.args, **self.kwargs)

    def test_service_unavailable_fast_pass_is_weak_and_detected(self):
        text = "The AI service is currently unavailable."
        self.assertTrue(vision._description_is_weak(text))
        self.assertTrue(vision._description_is_service_unavailable(text))
        self.assertFalse(vision._description_is_service_unavailable("A delivery driver is at the front door."))

    def test_hvac_all_status_summarizes_current_state_for_every_heat_pump(self):
        summaries = [
            {
                "name": "Office",
                "state": "cool",
                "source_state": "cool",
                "available": True,
                "target_temperature": 68.0,
                "fan_mode": "auto",
                "swing_mode": "vertical",
                "last_command": "set_temperature",
                "last_requested_mode": "cool",
                "last_requested_temperature": 68.0,
                "last_command_time": "2026-06-25T10:00:00+00:00",
            },
            {
                "name": "Kitchen",
                "state": "off",
                "source_state": "off",
                "available": True,
                "target_temperature": 75,
                "fan_mode": "auto",
                "swing_mode": "off",
            },
        ]

        text = hvac.format_all_status(summaries)

        self.assertIn("Heat pump status: 2 of 2 online. 1 off.", text)
        self.assertIn("Office: Cool, target 68, fan auto, swing vertical, raw Cool, online. Wi-Fi Unknown.", text)
        self.assertIn("Kitchen: Off, target 75, fan auto, swing off, raw Off, online. Wi-Fi Unknown.", text)
        self.assertIn("Recent HVAC commands:", text)
        self.assertIn("Office: set temperature to Cool at 68 degrees.", text)
        self.assertNotIn("set_temperature", text)

    def test_hvac_status_uses_plain_wifi_signal_labels(self):
        unit = hvac.HEAT_PUMPS[0]
        states = {
            unit["proxy"]: {"state": "cool", "attributes": {"temperature": 70}},
            unit["source"]: {"state": "cool", "attributes": {"fan_mode": "auto", "swing_mode": "off"}},
            unit["wifi_signal"]: {"state": "-58", "attributes": {}},
            unit["wifi_quality"]: {"state": "Excellent", "attributes": {}},
            unit["online"]: {"state": "on", "attributes": {}},
        }

        summary = hvac.summarize_unit(unit, states)
        text = hvac.format_unit_status(summary)

        self.assertEqual(summary["wifi_signal_label"], "excellent")
        self.assertEqual(summary["wifi_quality_label"], "Excellent")
        self.assertIn("Wi-Fi: Excellent.", text)
        self.assertNotIn("-58", text)
        self.assertEqual(hvac.wifi_quality_label("", "-70"), "Good")
        self.assertEqual(hvac.wifi_quality_label("unknown", "-80"), "Poor")

    def test_hvac_offline_pushover_sends_once_per_outage(self):
        fake = type("FakeHvacUi", (ui_hvac.HvacTabMixin,), {})()
        fake.hvac_offline_alerted = set()
        sent = []
        fake._safe_submit = lambda func, *args: sent.append(args)
        previous = {"office": {"available": True, "name": "Office"}}
        current = {"office": {"available": False, "name": "Office", "wifi_quality_label": "Poor"}}

        with patch.object(viper_runtime, "record_event") as record_event:
            fake._notify_hvac_offline_transitions(previous, current)
            fake._notify_hvac_offline_transitions(previous, current)
            fake._notify_hvac_offline_transitions(current, {"office": {"available": True, "name": "Office"}})
            fake._notify_hvac_offline_transitions({"office": {"available": True, "name": "Office"}}, current)

        self.assertEqual(len(sent), 2)
        self.assertIn("Office heat pump went offline", sent[0][1])
        self.assertIn("Poor", sent[0][1])
        self.assertEqual(record_event.call_count, 2)

    def test_hvac_bulk_result_summary_reports_partial_failures(self):
        message = hvac.summarize_service_results(
            [
                {"name": "Office", "ok": True},
                {"name": "Kitchen", "ok": False, "message": "bad mode"},
                {"name": "Living Room", "ok": True},
            ],
            "All heat pumps set to Cool at 68.",
        )

        self.assertIn("2 of 3 heat pump commands succeeded", message)
        self.assertIn("Kitchen", message)

    def test_startup_avoids_eager_device_scans_and_gemini_imports(self):
        hvac_text = Path("viper_ui_hvac.py").read_text(encoding="utf-8")
        fridge_text = Path("viper_ui_fridge.py").read_text(encoding="utf-8")
        vacuum_text = Path("viper_ui_vacuum.py").read_text(encoding="utf-8")
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        audio_text = Path("viper_audio.py").read_text(encoding="utf-8")
        vision_text = Path("viper_vision.py").read_text(encoding="utf-8")

        self.assertNotIn("wx.CallAfter(self.refresh_hvac_status)", hvac_text)
        self.assertIn("wx.CallLater(3500, self.refresh_hvac_status)", main_text)
        self.assertIn('self.hvac_last_states = getattr(self, "hvac_last_states", {})', hvac_text)
        self.assertIn("Viper also refreshes this once shortly after startup", hvac_text)
        self.assertNotIn("wx.CallAfter(self.refresh_ice_maker_status)", fridge_text)
        self.assertNotIn("wx.CallAfter(self.refresh_refrigerator_controls_status)", fridge_text)
        self.assertNotIn("wx.CallAfter(self.on_refresh_vacuum, None)", vacuum_text)
        self.assertNotIn("threading.Thread(target=monitor_plumbing, daemon=True).start()", main_text)
        self.assertNotIn("from google import genai\nfrom google.genai import types", audio_text)
        self.assertNotIn("from google import genai\nfrom google.genai import types", vision_text)
        self.assertNotIn("import edge_tts", "\n".join(audio_text.splitlines()[:40]))
        self.assertNotIn("from gtts import gTTS", "\n".join(audio_text.splitlines()[:40]))
        self.assertNotIn("import soco", "\n".join(audio_text.splitlines()[:40]))
        self.assertNotIn("import soco", "\n".join(main_text.splitlines()[:40]))
        self.assertNotIn("import win32com.client", "\n".join(audio_text.splitlines()[:40]))
        self.assertNotIn("import viper_ring_discovery as ring_discovery", main_text)
        self.assertNotIn("from waitress import serve", "\n".join(main_text.splitlines()[:80]))
        self.assertIn("from waitress import serve", main_text.split("def run_flask_server", 1)[1])
        self.assertIn('self._setup_tab_once("dash", self.setup_dash_tab, self.tab_dash)', main_text)
        self.assertIn("wx.CallLater(1200, self._prewarm_lazy_tabs_in_background)", main_text)
        self.assertIn("def _prewarm_next_lazy_tab", main_text)
        self.assertNotIn("def setup_ai_tab", main_text)
        self.assertNotIn("self.tab_ai", main_text)
        startup_setup_block = main_text.split("def setup_notebook(self):", 1)[1].split("def setup_hidden_ai_voice_compat_controls", 1)[0]
        for eager_call in [
            "self.setup_doorbell_tab()",
            "self.setup_prompt_editor_tab()",
            "self.setup_setup_tab()",
            "self.setup_tts_config_tab()",
            "self.setup_devices_tab()",
            "self.setup_diagnostics_tab()",
            "self.setup_fridge_tab()",
            "self.setup_hvac_tab()",
            "self.setup_vacuum_tab()",
            "self.setup_speed_tab()",
            "self.setup_ha_status_tab()",
        ]:
            self.assertNotIn(eager_call, startup_setup_block)

    def test_video_analysis_defaults_are_bounded(self):
        settings = vision.normalize_video_analysis_settings(
            {"doorbell_video_analysis": {"mode": "smart", "manual_clip_seconds": 99, "max_manual_clip_seconds": 12}}
        )
        self.assertEqual(settings["mode"], "smart")
        self.assertEqual(settings["model"], vision.GEMINI_VISION_MODEL)
        self.assertEqual(settings["manual_clip_seconds"], 12)
        self.assertEqual(settings["smart_clip_seconds"], 3)
        self.assertEqual(settings["fps"], 2)

    def test_legacy_gemini_vision_models_migrate_to_current_default(self):
        for old_model in vision.LEGACY_GEMINI_VISION_MODELS:
            with self.subTest(old_model=old_model):
                settings = vision.normalize_video_analysis_settings(
                    {"doorbell_video_analysis": {"model": old_model}}
                )
                self.assertEqual(settings["model"], vision.GEMINI_VISION_MODEL)

    def test_gemini_vision_default_matches_config_default(self):
        defaults = cfg.get_default_config()
        self.assertEqual(vision.GEMINI_VISION_MODEL, "gemini-3.5-flash")
        self.assertEqual(defaults["doorbell_video_analysis"]["model"], vision.GEMINI_VISION_MODEL)
        self.assertEqual(vision.VIDEO_ANALYSIS_MODEL, vision.GEMINI_VISION_MODEL)

    def test_background_refinement_captures_extra_stills_without_blocking_fast_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            frames = []
            for index in range(2):
                frame = tmp_path / f"frame_{index}.jpg"
                Image.new("RGB", (320, 180), color=(80 + index, 80, 80)).save(frame, format="JPEG")
                frames.append(str(frame))

            with patch.object(vision.time, "sleep") as sleep, patch.object(vision, "grab_frame", side_effect=frames) as grab:
                captured = vision.capture_background_refinement_frames(
                    "rtsp://camera",
                    tmp_path,
                    "refine_front_1",
                    min_bytes=14000,
                    count=2,
                )

            self.assertEqual(captured, frames)
            self.assertEqual(grab.call_count, 2)
            self.assertEqual(sleep.call_count, 2)
            self.assertTrue(all(call.kwargs["fast_mode"] for call in grab.call_args_list))

    def test_weak_still_refinement_uses_multi_frame_answer_when_strong(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            initial = tmp_path / "initial.jpg"
            later = tmp_path / "later.jpg"
            Image.new("RGB", (320, 180), color=(80, 80, 80)).save(initial, format="JPEG")
            Image.new("RGB", (320, 180), color=(90, 90, 90)).save(later, format="JPEG")

            with patch.object(vision, "capture_background_refinement_frames", return_value=[str(later)]), patch.object(
                vision,
                "get_gemini_multi_image_description",
                return_value="A delivery driver is walking away from the front porch with no package visible.",
            ) as multi:
                refined, frames = vision.refine_weak_doorbell_still_description(
                    "rtsp://camera",
                    tmp_path,
                    "refine_front_1",
                    min_bytes=14000,
                    location="front door",
                    first_description="The image is unclear.",
                    base_prompt="Describe the front door.",
                    initial_frame=str(initial),
                )

            self.assertIn("delivery driver", refined)
            self.assertEqual(frames, [str(initial), str(later)])
            self.assertEqual(multi.call_count, 1)

    def test_fast_mode_keeps_still_refinement_update_silent(self):
        class ImmediateExecutor:
            def submit(self, func, *args, **kwargs):
                func(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            frame = tmp_path / "fast_front_1_0002.jpg"
            Image.new("RGB", (320, 180), color=(80, 80, 80)).save(frame, format="JPEG")
            config = cfg.validate_and_normalize_config(
                {
                    "is_armed": True,
                    "doorbell_video_analysis": {"mode": "fast"},
                }
            )
            dashboard = FakeDashboard()
            dashboard.config = config
            dashboard.notifications = []
            dashboard.notify = lambda message, priority=0, interrupt=False: dashboard.notifications.append(message)
            spoken = []
            pushes = []
            vision.last_trigger["front"] = 0

            with patch.object(vision.cfg, "DATA_DIR", tmp_path), \
                 patch.object(vision.audio, "sonos_instant_chime"), \
                 patch.object(vision.audio, "play_notification", side_effect=lambda *args, **kwargs: spoken.append(args)), \
                 patch.object(vision, "grab_frame", return_value=str(frame)), \
                 patch.object(vision, "get_gemini_description", return_value="The image is unclear."), \
                 patch.object(vision, "refine_weak_doorbell_still_description", return_value=("The porch is empty and no packages are present.", [str(frame)])), \
                 patch.object(vision, "_send_pushover", side_effect=lambda location, description, image_bytes: pushes.append((location, description)) or True):
                vision.process_doorbell(
                    "front door",
                    "rtsp://camera/front",
                    "front",
                    dashboard,
                    ImmediateExecutor(),
                    trace_id="test-fast-silent-refinement",
                    received_ts=vision.time.time(),
                )

        self.assertIn(("doorbell", "The image is unclear."), spoken)
        self.assertFalse(any(args[1].startswith("Update:") for args in spoken))
        self.assertEqual(pushes[-1][1], "The porch is empty and no packages are present.")

    def test_doorbell_cooldown_suppresses_motion_duplicate_after_ding(self):
        class ImmediateExecutor:
            def submit(self, func, *args, **kwargs):
                func(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            frame = tmp_path / "fast_front_1_0002.jpg"
            Image.new("RGB", (320, 180), color=(80, 80, 80)).save(frame, format="JPEG")
            dashboard = FakeDashboard()
            dashboard.config = cfg.validate_and_normalize_config({"is_armed": True})
            dashboard.notify = lambda *args, **kwargs: None
            spoken = []
            vision.last_trigger["front"] = 0

            with patch.object(vision.cfg, "DATA_DIR", tmp_path), \
                 patch.object(vision.audio, "sonos_instant_chime"), \
                 patch.object(vision.audio, "play_notification", side_effect=lambda *args, **kwargs: spoken.append(args)), \
                 patch.object(vision, "grab_frame", return_value=str(frame)) as grab_frame, \
                 patch.object(vision, "get_gemini_description", return_value="A visitor is standing at the front door."), \
                 patch.object(vision, "_send_pushover", return_value=True):
                vision.process_doorbell(
                    "front door",
                    "rtsp://camera/front",
                    "front",
                    dashboard,
                    ImmediateExecutor(),
                    trace_id="test-ding-first",
                    received_ts=vision.time.time(),
                )
                vision.process_doorbell(
                    "front door",
                    "rtsp://camera/front",
                    "front",
                    dashboard,
                    ImmediateExecutor(),
                    trace_id="test-motion-duplicate",
                    received_ts=vision.time.time(),
                )

        self.assertEqual(grab_frame.call_count, 1)
        self.assertEqual(spoken, [("doorbell", "A visitor is standing at the front door.")])

    def test_rtsp_frame_sanity_rejects_green_artifact_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.jpg"
            img = Image.new("RGB", (640, 360), color=(60, 60, 60))
            for x in range(0, 180):
                for y in range(0, 180):
                    img.putpixel((x, y), (0, 255, 0))
            img.save(bad, format="JPEG")

            self.assertFalse(vision._frame_passes_sanity_check(bad))

    def test_rtsp_frame_sanity_rejects_smaller_green_bands(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "banded.jpg"
            img = Image.new("RGB", (640, 360), color=(80, 80, 80))
            for x in range(0, 640):
                for y in range(0, 16):
                    img.putpixel((x, y), (0, 255, 0))
            img.save(bad, format="JPEG")

            self.assertFalse(vision._frame_passes_sanity_check(bad))

    def test_rtsp_frame_sanity_allows_normal_backyard_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.jpg"
            img = Image.new("RGB", (640, 360), color=(120, 125, 120))
            for x in range(0, 640):
                for y in range(210, 360):
                    img.putpixel((x, y), (55, 120, 45))
            img.save(good, format="JPEG")

            self.assertTrue(vision._frame_passes_sanity_check(good))

    def test_fast_first_frame_requires_stronger_margin(self):
        frame = Path("fast_back_123_0001.jpg")

        self.assertFalse(vision._fast_frame_ready_for_first_pass(frame, 14040, 14000))
        self.assertTrue(vision._fast_frame_ready_for_first_pass(frame, 19000, 14000))

    def test_fast_later_frame_can_pass_with_smaller_margin(self):
        frame = Path("fast_back_123_0002.jpg")

        self.assertFalse(vision._fast_frame_ready_for_first_pass(frame, 15000, 14000))
        self.assertTrue(vision._fast_frame_ready_for_first_pass(frame, 15500, 14000))

    def test_single_frame_fallback_rejects_green_artifact_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "fallback.jpg"
            img = Image.new("RGB", (640, 360), color=(60, 60, 60))
            for x in range(0, 180):
                for y in range(0, 180):
                    img.putpixel((x, y), (0, 255, 0))
            img.save(bad, format="JPEG")

            class Result:
                returncode = 0

            with patch.object(vision.subprocess, "run", return_value=Result()):
                result = vision._capture_single_frame_fallback("rtsp://example/live", bad, timeout=1)

            self.assertIsNone(result)

    def test_green_artifact_ai_description_is_weak_for_refinement(self):
        text = "A person stands on the porch, but the feed is heavily distorted by large green and grey bands of digital corruption."
        self.assertTrue(vision._description_is_weak(text))

    def test_vacuum_actions_hide_pause_and_stop_when_not_running(self):
        docked = main.vacuum_basic_actions_for_state("docked")
        docked_services = {action["service"] for action in docked}
        self.assertIn("vacuum/start", docked_services)
        self.assertNotIn("vacuum/pause", docked_services)
        self.assertNotIn("vacuum/stop", docked_services)

        running = main.vacuum_basic_actions_for_state("cleaning")
        running_services = {action["service"] for action in running}
        self.assertIn("vacuum/pause", running_services)
        self.assertIn("vacuum/stop", running_services)
        self.assertNotIn("vacuum/start", running_services)

    def test_vacuum_cleaning_mode_maps_to_roborock_select(self):
        calls = main.vacuum_cleaning_mode_service_calls(
            "vacuum.cinderella",
            _sample_states(),
            "mop_only",
        )
        self.assertIn(
            ("select/select_option", {"entity_id": "select.cinderella_cleaning_mode", "option": "mop_only"}),
            calls,
        )

    def test_vacuum_cleaning_mode_handles_current_roborock_mop_controls(self):
        states = [
            {
                "entity_id": "vacuum.cinderella",
                "state": "docked",
                "attributes": {
                    "friendly_name": "cinderella",
                    "fan_speed": "max_plus",
                    "fan_speed_list": ["quiet", "balanced", "turbo", "max", "max_plus", "off_raise_main_brush", "smart_mode", "custom"],
                },
            },
            {
                "entity_id": "select.cinderella_mop_mode",
                "state": "standard",
                "attributes": {
                    "friendly_name": "cinderella Mop mode",
                    "options": ["standard", "deep", "deep_plus", "fast", "smart_mode", "custom"],
                },
            },
            {
                "entity_id": "select.cinderella_mop_intensity",
                "state": "off",
                "attributes": {
                    "friendly_name": "cinderella Mop intensity",
                    "options": ["off", "slight", "low", "medium", "moderate", "high", "extreme"],
                },
            },
        ]

        mop_calls = main.vacuum_cleaning_mode_service_calls("vacuum.cinderella", states, "mop_only", "max_plus")
        self.assertIn(
            ("select/select_option", {"entity_id": "select.cinderella_mop_intensity", "option": "moderate"}),
            mop_calls,
        )
        self.assertIn(
            ("vacuum/set_fan_speed", {"entity_id": "vacuum.cinderella", "fan_speed": "off_raise_main_brush"}),
            mop_calls,
        )
        self.assertNotIn(
            ("select/select_option", {"entity_id": "select.cinderella_mop_mode", "option": "deep"}),
            mop_calls,
        )

        states[2]["state"] = "moderate"
        vacuum_calls = main.vacuum_cleaning_mode_service_calls("vacuum.cinderella", states, "vacuum_only", "max_plus")
        self.assertIn(
            ("select/select_option", {"entity_id": "select.cinderella_mop_intensity", "option": "off"}),
            vacuum_calls,
        )
        self.assertNotIn(
            ("select/select_option", {"entity_id": "select.cinderella_mop_mode", "option": "standard"}),
            vacuum_calls,
        )

        states[2]["state"] = "off"
        vacuum_mop_calls = main.vacuum_cleaning_mode_service_calls("vacuum.cinderella", states, "vacuum_mop", "off_raise_main_brush")
        self.assertIn(
            ("select/select_option", {"entity_id": "select.cinderella_mop_intensity", "option": "moderate"}),
            vacuum_mop_calls,
        )
        self.assertIn(
            ("vacuum/set_fan_speed", {"entity_id": "vacuum.cinderella", "fan_speed": "balanced"}),
            vacuum_mop_calls,
        )

    def test_config_normalizes_vacuum_cleaning_mode(self):
        self.assertEqual(cfg.validate_and_normalize_config({"vacuum_cleaning_mode": "mop_only"})["vacuum_cleaning_mode"], "mop_only")
        self.assertEqual(cfg.validate_and_normalize_config({"vacuum_cleaning_mode": "bad"})["vacuum_cleaning_mode"], "vacuum_mop")
        self.assertEqual(cfg.validate_and_normalize_config({"vacuum_room_repeat_count": 9})["vacuum_room_repeat_count"], 3)
        self.assertEqual(cfg.validate_and_normalize_config({"vacuum_room_repeat_count": 0})["vacuum_room_repeat_count"], 1)
        normalized = cfg.validate_and_normalize_config({"vacuum_custom_suction_value": 120, "vacuum_custom_suction_percent": 83})
        self.assertNotIn("vacuum_custom_suction_value", normalized)
        self.assertNotIn("vacuum_custom_suction_percent", normalized)

    def test_config_defaults_smartthings_recovery_to_balanced_watchdog(self):
        normalized = cfg.validate_and_normalize_config({})
        self.assertEqual(normalized["ha_smartthings_stale_minutes"], 75)
        self.assertEqual(normalized["ha_smartthings_reload_cooldown_minutes"], 90)
        self.assertEqual(normalized["ha_smartthings_max_reloads_per_day"], 8)
        self.assertEqual(viper_health.DEFAULT_SMARTTHINGS_STALE_SECONDS, 75 * 60)
        self.assertEqual(viper_health.DEFAULT_SMARTTHINGS_RELOAD_COOLDOWN_SECONDS, 90 * 60)

    def test_vacuum_ui_module_exports_cleaning_mode_helpers(self):
        self.assertIs(ui_vacuum._normalize_vacuum_cleaning_mode, vacuum.normalize_vacuum_cleaning_mode)
        self.assertIs(ui_vacuum.vacuum_cleaning_mode_service_calls, vacuum.vacuum_cleaning_mode_service_calls)

    def test_doorbell_photo_description_can_be_custom_per_door(self):
        config = cfg.validate_and_normalize_config(
            {
                "ai_description_styles": {
                    "front_photo": "custom",
                    "back_photo": "fast_security",
                },
                "ai_custom_descriptions": {"front_photo": "front custom prompt"},
            }
        )

        self.assertEqual(cfg.get_doorbell_photo_prompt(config, "front"), "front custom prompt")
        self.assertIn("fast security summary", cfg.get_doorbell_photo_prompt(config, "back").lower())

    def test_doorbell_video_description_supports_jobs_and_placeholders(self):
        config = cfg.validate_and_normalize_config(
            {
                "ai_description_styles": {
                    "manual_video": "custom",
                    "smart_video": "custom",
                    "detailed_video": "balanced",
                },
                "ai_custom_descriptions": {
                    "manual_video": "Manual {side} {location}.",
                    "smart_video": "Smart after {first_description} at {location}.",
                },
            }
        )

        self.assertEqual(cfg.get_doorbell_video_prompt(config, "manual", side="front", location="front door"), "Manual front front door.")
        self.assertEqual(
            cfg.get_doorbell_video_prompt(config, "smart", first_description="unclear", location="back door"),
            "Smart after unclear at back door.",
        )
        self.assertIn("doorbell video", cfg.get_doorbell_video_prompt(config, "detailed").lower())

    def test_legacy_prompt_profiles_migrate_to_custom_description_jobs(self):
        config = cfg.validate_and_normalize_config(
            {
                "active_prompt": "Standard",
                "prompts": {
                    "Standard": cfg.get_default_config()["prompts"]["Standard"],
                    "Porch Detail": "custom front legacy text",
                },
                "doorbell_prompt_profiles": {"front": "Porch Detail", "back": "Standard"},
            }
        )

        self.assertEqual(config["ai_description_styles"]["front_photo"], "custom")
        self.assertEqual(config["ai_custom_descriptions"]["front_photo"], "custom front legacy text")
        self.assertEqual(config["ai_description_styles"]["back_photo"], cfg.DEFAULT_AI_DESCRIPTION_STYLES["back_photo"])

    def test_cut_off_video_response_is_detected(self):
        self.assertTrue(vision._looks_like_cut_off_video_response("The video shows a"))
        self.assertTrue(vision._looks_like_cut_off_video_response("At night, your front"))
        self.assertFalse(vision._looks_like_cut_off_video_response("The front porch is quiet, with no person visible."))

    def test_low_detail_video_response_is_detected(self):
        self.assertTrue(vision._looks_like_low_detail_video_response("A person walks by."))
        self.assertTrue(vision._looks_like_low_detail_video_response("Motion detected."))
        self.assertFalse(vision._looks_like_low_detail_video_response("No extra detail from the video."))
        self.assertFalse(
            vision._looks_like_low_detail_video_response(
                "A person is standing near the front door on the right side of the porch. "
                "They move toward the walkway while carrying a small package, and no vehicle is visible."
            )
        )

    def test_video_analysis_retries_short_complete_answer(self):
        class FakeResponse:
            def __init__(self, text):
                self.text = text
                self.candidates = []
                self.usage_metadata = None

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
            f.write(b"fake video bytes")
            video_path = f.name
        try:
            calls = [
                FakeResponse("A person walks by."),
                FakeResponse(
                    "A person appears near the front door and moves from the porch toward the walkway. "
                    "No package or vehicle is visible, and there is no obvious safety concern in the clip."
                ),
            ]
            with patch.object(vision, "_generate_video_description", side_effect=calls) as generate:
                result = vision.analyze_video_clip(video_path, "Describe the video.", model_name="test-model", fps=2)

            self.assertIn("front door", result)
            self.assertEqual(generate.call_count, 2)
            self.assertGreaterEqual(generate.call_args_list[-1].kwargs["max_output_tokens"], 640)
        finally:
            Path(video_path).unlink(missing_ok=True)

    def test_smart_video_followup_is_strict(self):
        decision = vision.should_run_automatic_video_followup(
            "smart",
            "A delivery driver is standing at the porch with a package.",
            "front",
            {"doorbell_video_analysis": {"smart_cooldown_seconds": 15}},
        )
        self.assertFalse(decision)
        self.assertEqual(decision.reason, "strong_still_description")
        vision._video_followup_last["front"] = 0
        decision = vision.should_run_automatic_video_followup(
            "smart",
            "The image is unclear and hard to tell.",
            "front",
            {"doorbell_video_analysis": {"smart_cooldown_seconds": 15}},
        )
        self.assertTrue(decision)
        self.assertEqual(decision.reason, "weak_description")

    def test_video_followup_decision_modes_are_explainable(self):
        clear = "A delivery driver is standing at the porch with a package."
        self.assertEqual(
            vision.should_run_automatic_video_followup("fast", clear, "front").reason,
            "fast_mode",
        )
        self.assertEqual(
            vision.should_run_automatic_video_followup("manual", clear, "front").reason,
            "manual_mode",
        )
        detailed = vision.should_run_automatic_video_followup("detailed", clear, "front")
        self.assertTrue(detailed)
        self.assertEqual(detailed.reason, "detailed_mode")

    def test_smart_video_followup_requires_uncertainty_or_visibility_issue(self):
        config = {"doorbell_video_analysis": {"smart_cooldown_seconds": 15}}
        vision._video_followup_last["front"] = 0
        decision = vision.should_run_automatic_video_followup(
            "smart",
            "No one is visible on the porch and nothing important is happening.",
            "front",
            config,
        )
        self.assertFalse(decision)
        self.assertEqual(decision.reason, "strong_still_description")

        vision._video_followup_last["front"] = 0
        decision = vision.should_run_automatic_video_followup(
            "smart",
            "There is motion near the porch, but it is unclear what is moving.",
            "front",
            config,
        )
        self.assertTrue(decision)
        self.assertEqual(decision.reason, "motion_uncertain")
        self.assertIn("motion", decision.markers)
        self.assertIn("unclear", decision.markers)

        vision._video_followup_last["front"] = 0
        decision = vision.should_run_automatic_video_followup(
            "smart",
            "A person appears to be near the door, but it is hard to tell what they are carrying.",
            "front",
            config,
        )
        self.assertTrue(decision)
        self.assertEqual(decision.reason, "security_relevant_uncertain")

    def test_smart_video_followup_cooldown_reports_reason(self):
        config = {"doorbell_video_analysis": {"smart_cooldown_seconds": 15}}
        vision._video_followup_last["back"] = 0
        first = vision.should_run_automatic_video_followup(
            "smart",
            "The image is unclear and hard to tell.",
            "back",
            config,
        )
        self.assertTrue(first)
        second = vision.should_run_automatic_video_followup(
            "smart",
            "The image is unclear and hard to tell.",
            "back",
            config,
        )
        self.assertFalse(second)
        self.assertEqual(second.reason, "cooldown")

    def setUp(self):
        self.previous_dash_app = main.dash_app
        self.client = main.app.test_client()
        main.app.config.update(TESTING=True)

    def tearDown(self):
        main.dash_app = self.previous_dash_app

    def test_first_run_auto_opens_modern_setup_wizard(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.first_run = True
        fake.clean_first_run_test = False
        fake.config = {}
        self.assertTrue(main.ViperDashboard.should_auto_open_setup_wizard(fake))

    def test_existing_env_credentials_do_not_force_setup_wizard(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.first_run = False
        fake.clean_first_run_test = False
        fake.config = {}
        with patch.object(cfg, "get_ha_settings", return_value={"ha_token": "ha-token"}), patch.object(
            cfg, "get_api_settings", return_value={"gemini_api_key": "gemini-key"}
        ):
            self.assertFalse(main.ViperDashboard.should_auto_open_setup_wizard(fake))

    def test_missing_credentials_open_setup_wizard_after_first_run(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.first_run = False
        fake.clean_first_run_test = False
        fake.config = {}
        with patch.object(cfg, "get_ha_settings", return_value={"ha_token": ""}), patch.object(
            cfg, "get_api_settings", return_value={"gemini_api_key": "gemini-key"}
        ):
            self.assertTrue(main.ViperDashboard.should_auto_open_setup_wizard(fake))

    def test_home_assistant_setup_prefills_env_on_real_first_run(self):
        class FakeDialog:
            captured = {}

            def __init__(self, parent, *, use_env_prefill=True):
                FakeDialog.captured["use_env_prefill"] = use_env_prefill

            def Show(self):
                FakeDialog.captured["shown"] = True

            def force_initial_focus(self):
                FakeDialog.captured["focused"] = True

            def Destroy(self):
                return None

        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.first_run = True
        fake.clean_first_run_test = False
        fake.config = {}
        fake._ha_setup_dialog = None
        fake._setup_wizard_dialog = None
        fake._ha_server_assistant_dialog = None
        fake.restore_main_window_focus = lambda: None
        fake._close_setup_surfaces = lambda keep=None: None
        fake._is_live_window = lambda window: False
        fake._log_setup_focus_snapshot = lambda context: None
        with patch.object(main, "HomeAssistantSetupDialog", FakeDialog):
            with patch.object(main.wx, "CallAfter"), patch.object(main.wx, "CallLater"):
                main.ViperDashboard.show_home_assistant_setup(fake)
        self.assertTrue(FakeDialog.captured["use_env_prefill"])
        self.assertTrue(FakeDialog.captured["shown"])

    def test_config_normalizes_saved_vacuum_rooms(self):
        normalized = cfg.validate_and_normalize_config(
            {
                "vacuum_rooms": {
                    "vacuum.cinderella": [
                        {"name": "Kitchen", "map": "Current map", "segment": "7"},
                        {"name": "Bad room", "segment": "not-a-number"},
                        "not a room",
                    ]
                }
            }
        )

        rooms = normalized["vacuum_rooms"]["vacuum.cinderella"]
        self.assertEqual(rooms, [{"label": "Kitchen (7)", "name": "Kitchen", "map": "Current map", "segment": 7}])

    def test_ice_maker_status_uses_switch_helper_and_counter_entities(self):
        fake = FakeDashboard()
        fake.config["ice_maker_switch_entity"] = "switch.refrigerator_cubed_ice"
        fake.config["ice_maker_keep_on_entity"] = "input_boolean.keep_ice_maker_on"
        fake.config["ice_maker_auto_refill_entity"] = "input_boolean.ice_maker_auto_refill_running"
        fake.config["ice_maker_counter_entity"] = "counter.ice_usage_counter"

        states = {
            "switch.refrigerator_cubed_ice": {"state": "on"},
            "input_boolean.keep_ice_maker_on": {"state": "on"},
            "input_boolean.ice_maker_auto_refill_running": {"state": "off"},
            "counter.ice_usage_counter": {"state": "4"},
        }

        def fake_state(entity_id, timeout=5):
            return {"ok": True, "exists": True, "entity_id": entity_id, "entity": states[entity_id]}

        fake._get_ha_entity_state = fake_state
        fake._configured_ice_maker_entities = lambda: main.ViperDashboard._configured_ice_maker_entities(fake)
        fake._format_ice_maker_status = lambda summary, counter_text, entities: main.ViperDashboard._format_ice_maker_status(
            fake,
            summary,
            counter_text,
            entities,
        )
        status = main.ViperDashboard.get_ice_maker_status(fake)

        self.assertTrue(status["is_on"])
        self.assertEqual(status["button_label"], "Turn Ice Maker Off")
        self.assertEqual(status["counter_text"], "4")
        self.assertIn("Ice usage counter: 4", status["message"])

    def test_ice_maker_on_resets_counter_and_verifies_switch_state(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({})
        fake.service_calls = []
        fake._call_ha_service_data = lambda domain_service, data, **kwargs: fake.service_calls.append((domain_service, data)) or True
        fake.config["ice_maker_switch_entity"] = "switch.refrigerator_cubed_ice"
        fake.config["ice_maker_keep_on_entity"] = "input_boolean.keep_ice_maker_on"
        fake.config["ice_maker_auto_refill_entity"] = "input_boolean.ice_maker_auto_refill_running"
        fake.config["ice_maker_counter_entity"] = "counter.ice_usage_counter"
        fake.notify = lambda *args, **kwargs: None
        fake._safe_submit = lambda func, *args, **kwargs: None
        fake.refresh_ice_maker_status = lambda *args, **kwargs: None
        fake._get_ha_entity_state = lambda entity_id, timeout=5: {
            "ok": True,
            "exists": True,
            "entity_id": entity_id,
            "entity": {"state": "on"},
        }

        with patch.object(main.wx, "CallLater"), patch("viper_ui_fridge.time.sleep"):
            message = main.ViperDashboard.on_ice_maker_on(fake, None)

        self.assertIn("Counter reset", message)
        self.assertEqual(
            fake.service_calls,
            [
                ("input_boolean/turn_off", {"entity_id": "input_boolean.ice_maker_auto_refill_running"}),
                ("input_boolean/turn_on", {"entity_id": "input_boolean.keep_ice_maker_on"}),
                ("switch/turn_on", {"entity_id": "switch.refrigerator_cubed_ice"}),
                ("counter/reset", {"entity_id": "counter.ice_usage_counter"}),
            ],
        )

    def test_ice_maker_off_retries_when_switch_state_does_not_change(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({})
        fake.service_calls = []
        fake._call_ha_service_data = lambda domain_service, data, **kwargs: fake.service_calls.append((domain_service, data)) or True
        fake.config["ice_maker_switch_entity"] = "switch.refrigerator_cubed_ice"
        fake.config["ice_maker_keep_on_entity"] = "input_boolean.keep_ice_maker_on"
        fake.config["ice_maker_auto_refill_entity"] = "input_boolean.ice_maker_auto_refill_running"
        fake.config["ice_maker_counter_entity"] = "counter.ice_usage_counter"
        fake.notify = lambda *args, **kwargs: None
        fake._safe_submit = lambda func, *args, **kwargs: None
        fake.refresh_ice_maker_status = lambda *args, **kwargs: None
        seen_states = iter(["on", "off"])

        def fake_state(entity_id, timeout=5):
            return {
                "ok": True,
                "exists": True,
                "entity_id": entity_id,
                "entity": {"state": next(seen_states)},
            }

        fake._get_ha_entity_state = fake_state

        with patch.object(main.wx, "CallLater"), patch("viper_ui_fridge.time.sleep"):
            message = main.ViperDashboard.on_ice_maker_off(fake, None)

        self.assertIn("Counter reset", message)
        self.assertEqual(
            fake.service_calls,
            [
                ("switch/turn_off", {"entity_id": "switch.refrigerator_cubed_ice"}),
                ("switch/turn_off", {"entity_id": "switch.refrigerator_cubed_ice"}),
                ("input_boolean/turn_off", {"entity_id": "input_boolean.keep_ice_maker_on"}),
                ("input_boolean/turn_off", {"entity_id": "input_boolean.ice_maker_auto_refill_running"}),
                ("counter/reset", {"entity_id": "counter.ice_usage_counter"}),
            ],
        )

    def test_generated_ice_maker_package_retries_fill_completion_switch_off(self):
        package_text = ha_package.generate_viper_ha_package(
            {
                "ice_maker_switch_entity": "switch.refrigerator_cubed_ice",
                "ice_maker_keep_on_entity": "input_boolean.keep_ice_maker_on",
                "ice_maker_auto_refill_entity": "input_boolean.ice_maker_auto_refill_running",
                "ice_usage_counter_entity": "counter.ice_usage_counter",
            }
        )
        fill_section = package_text.split("- id: viper_ice_maker_fill_and_reset", 1)[1]
        empty_section = package_text.split("- id: viper_ice_maker_turn_on_when_empty", 1)[1].split("- id: viper_ice_maker_fill_and_reset", 1)[0]

        self.assertIn("entity_id: input_boolean.ice_maker_auto_refill_running", empty_section)
        self.assertNotIn("entity_id: input_boolean.keep_ice_maker_on", fill_section.split("actions:", 1)[0])
        self.assertIn("entity_id: input_boolean.ice_maker_auto_refill_running", fill_section)
        self.assertGreaterEqual(fill_section.count("action: switch.turn_off"), 2)
        self.assertIn("- delay: '00:00:05'", fill_section)
        self.assertIn("action: counter.reset", fill_section)
        auto_off_section = package_text.split("- id: viper_ice_maker_auto_off", 1)[1].split("- id: viper_ice_maker_turn_on_when_empty", 1)[0]
        self.assertLess(auto_off_section.index("wait_template:"), auto_off_section.index("action: counter.increment"))
        self.assertIn("continue_on_timeout: false", auto_off_section)

    def test_generated_viper_core_package_routes_events_to_addon(self):
        package_text = ha_package.generate_viper_core_ha_package(
            {
                "front_doorbell_mqtt_topic": "ring/front/ding",
                "back_doorbell_mqtt_topic": "ring/back/ding",
                "fridge_door_entity": "binary_sensor.refrigerator_fridge_door",
                "freezer_door_entity": "binary_sensor.refrigerator_freezer_door",
                "filter_sensor_entity": "sensor.refrigerator_water_filter_usage",
                "ice_maker_switch_entity": "switch.refrigerator_cubed_ice",
                "ice_maker_keep_on_entity": "input_boolean.keep_ice_maker_on",
                "ice_maker_auto_refill_entity": "input_boolean.ice_maker_auto_refill_running",
                "ice_usage_counter_entity": "counter.ice_usage_counter",
                "heat_pump_online_entities": ["binary_sensor.office_heat_pump_online"],
            }
        )

        self.assertIn("url: \"http://local-viper-core:8099/event/doorbell\"", package_text)
        self.assertIn("url: \"http://local-viper-core:8099/event/fridge\"", package_text)
        self.assertIn("url: \"http://local-viper-core:8099/event/vacuum\"", package_text)
        self.assertIn("url: \"http://local-viper-core:8099/event/ice_maker\"", package_text)
        self.assertIn("url: \"http://local-viper-core:8099/event/hvac\"", package_text)
        self.assertIn("- id: viper_core_door_ai_monitor", package_text)
        self.assertIn("- id: viper_core_refrigerator_door_router", package_text)
        fridge_section = package_text.split("- id: viper_core_refrigerator_door_router", 1)[1].split("- id: viper_core_refrigerator_filter_notifications", 1)[0]
        self.assertIn("trigger.from_state.state in ['on', 'off']", fridge_section)
        self.assertIn("trigger.to_state.state != trigger.from_state.state", fridge_section)
        self.assertIn("- id: viper_core_refrigerator_filter_notifications", package_text)
        self.assertIn("- id: viper_core_ice_maker_fill_and_reset", package_text)
        self.assertIn("- id: viper_core_cinderella_event_router", package_text)
        self.assertIn("source: 'dock'", package_text)
        self.assertIn("source: 'vacuum'", package_text)
        self.assertIn("'segment_clean_mop_cleaning'", package_text)
        self.assertIn("'washing_the_mop_2'", package_text)
        self.assertIn("'going_to_target'", package_text)
        self.assertIn("- id: viper_core_heat_pump_availability_router", package_text)
        self.assertIn("- binary_sensor.office_heat_pump_online", package_text)
        self.assertIn("action: rest_command.viper_core_ice_maker", package_text)
        self.assertIn("action: auto_refill_finished_counter_reset", package_text)
        auto_off_section = package_text.split("- id: viper_core_ice_maker_auto_off", 1)[1].split("- id: viper_core_ice_maker_turn_on_when_empty", 1)[0]
        self.assertLess(auto_off_section.index("wait_template:"), auto_off_section.index("action: counter.increment"))
        self.assertIn("continue_on_timeout: false", auto_off_section)

    def test_package_bundle_writes_windows_and_viper_core_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = ha_package.write_package_bundle(
                {"front_doorbell_mqtt_topic": "ring/front/ding"},
                package_path=Path(tmp) / "windows.yaml",
                core_package_path=Path(tmp) / "core.yaml",
                notes_path=Path(tmp) / "install.txt",
            )

            self.assertTrue(bundle["package"].exists())
            self.assertTrue(bundle["core_package"].exists())
            self.assertTrue(bundle["instructions"].exists())
            self.assertIn("rest_command.ring_vision_front", bundle["package"].read_text(encoding="utf-8"))
            self.assertIn("rest_command.viper_core_doorbell", bundle["core_package"].read_text(encoding="utf-8"))
            notes = bundle["instructions"].read_text(encoding="utf-8")
            self.assertIn("windows.yaml", notes)
            self.assertIn("core.yaml", notes)

    def test_fridge_tab_and_remote_use_single_ice_maker_toggle(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8")
        fridge_text = (root / "viper_ui_fridge.py").read_text(encoding="utf-8")
        desktop_text = main_text + "\n" + fridge_text
        template = (root / "templates" / "remote.html").read_text(encoding="utf-8")

        self.assertIn("self.btn_ice_toggle = wx.Button", desktop_text)
        self.assertIn("self.ice_maker_status_txt = self._make_accessible_status_text", desktop_text)
        self.assertIn("def on_ice_maker_toggle", desktop_text)
        self.assertIn("ice_maker_counter_entity", desktop_text)
        self.assertNotIn("self.btn_ice_on =", desktop_text)
        self.assertNotIn("self.btn_ice_off =", desktop_text)
        self.assertNotIn("self.ice_maker_status_txt = wx.TextCtrl", desktop_text)
        self.assertIn("web_ice_maker_toggle", template)
        self.assertIn("ice_maker.get('counter_text'", template)
        self.assertNotIn("url_for('web_ice_maker_on')", template)
        self.assertNotIn("url_for('web_ice_maker_off')", template)

    def test_fridge_tab_exposes_refrigerator_ha_controls(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8") + "\n" + Path("viper_ui_fridge.py").read_text(encoding="utf-8")

        self.assertIn("self.refrigerator_status_txt = self._make_accessible_status_text", main_text)
        self.assertIn("number.refrigerator_fridge_temperature", main_text)
        self.assertIn("number.refrigerator_freezer_temperature", main_text)
        self.assertIn("switch.refrigerator_power_cool", main_text)
        self.assertIn("switch.refrigerator_power_freeze", main_text)
        self.assertIn("switch.refrigerator_sabbath_mode", main_text)
        self.assertIn("button.refrigerator_reset_water_filter", main_text)
        self.assertIn("sensor.refrigerator_water_filter_usage", main_text)
        self.assertIn("sensor.refrigerator_power", main_text)

    def test_refrigerator_control_status_summarizes_exposed_entities(self):
        fake = FakeDashboard()
        entities = main.ViperDashboard._refrigerator_control_entities(fake)
        states = {
            "binary_sensor.refrigerator_fridge_door": {"state": "off"},
            "binary_sensor.refrigerator_freezer_door": {"state": "off"},
            "binary_sensor.refrigerator_filter_status": {"state": "off"},
            "number.refrigerator_fridge_temperature": {"state": "37", "attributes": {"unit_of_measurement": "°F"}},
            "number.refrigerator_freezer_temperature": {"state": "0", "attributes": {"unit_of_measurement": "°F"}},
            "sensor.refrigerator_water_filter_usage": {"state": "22", "attributes": {"unit_of_measurement": "%"}},
            "sensor.refrigerator_fridge_temperature": {"state": "37", "attributes": {"unit_of_measurement": "°F"}},
            "sensor.refrigerator_freezer_temperature": {"state": "0", "attributes": {"unit_of_measurement": "°F"}},
            "sensor.refrigerator_power": {"state": "12", "attributes": {"unit_of_measurement": "W"}},
            "sensor.refrigerator_energy": {"state": "3004.875", "attributes": {"unit_of_measurement": "kWh"}},
            "switch.refrigerator_power_cool": {"state": "off"},
            "switch.refrigerator_power_freeze": {"state": "off"},
            "switch.refrigerator_sabbath_mode": {"state": "off"},
            "switch.refrigerator_cubed_ice": {"state": "on"},
            "button.refrigerator_reset_water_filter": {"state": "unknown"},
        }

        fake._refrigerator_control_entities = lambda: entities
        fake._ha_state_value = lambda state: main.ViperDashboard._ha_state_value(fake, state)
        fake._format_refrigerator_control_status = lambda status_states, status_entities: main.ViperDashboard._format_refrigerator_control_status(
            fake,
            status_states,
            status_entities,
        )
        fake._get_ha_entity_state = lambda entity_id, timeout=5: {
            "ok": True,
            "exists": True,
            "entity_id": entity_id,
            "entity": states[entity_id],
        }

        status = main.ViperDashboard.get_refrigerator_control_status(fake)

        self.assertTrue(status["ok"])
        self.assertIn("Fridge setpoint: 37 °F", status["message"])
        self.assertIn("Power Cool: off", status["message"])
        self.assertIn("Cubed ice: on", status["message"])

    def test_refrigerator_controls_call_expected_ha_services(self):
        class FakeSpin:
            def GetValue(self):
                return 38

        class FakeButton:
            def __init__(self, label):
                self.label = label

            def GetLabel(self):
                return self.label

        fake = FakeDashboard()
        calls = []
        fake.refrigerator_control_widgets = {
            "number.refrigerator_fridge_temperature": FakeSpin(),
        }
        fake.refrigerator_action_buttons = {
            "switch.refrigerator_power_cool": FakeButton("Turn off Power Cool"),
        }
        fake._run_refrigerator_service_async = lambda service, payload, success_message, **kwargs: calls.append((service, payload, kwargs))
        fake.notify = lambda *args, **kwargs: None

        main.ViperDashboard.on_refrigerator_set_number(fake, None, "number.refrigerator_fridge_temperature")
        main.ViperDashboard.on_refrigerator_switch(fake, None, "switch.refrigerator_power_cool")
        main.ViperDashboard.on_refrigerator_press_button(fake, None, "button.refrigerator_reset_water_filter")

        self.assertEqual(
            calls,
            [
                ("number/set_value", {"entity_id": "number.refrigerator_fridge_temperature", "value": 38}, {"timeout": 30}),
                ("switch/turn_off", {"entity_id": "switch.refrigerator_power_cool"}, {}),
                ("button/press", {"entity_id": "button.refrigerator_reset_water_filter"}, {}),
            ],
        )

    def test_short_statuses_use_accessible_static_text_not_read_only_edit_boxes(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        common_text = Path("viper_ui_common.py").read_text(encoding="utf-8")
        main_dashboard = (
            main_text.split("class ViperDashboard", 1)[1]
            + "\n"
            + Path("viper_ui_dashboard.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_device_tools.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_doorbell.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_fridge.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_vacuum.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_diagnostics.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_lifecycle.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_prompts.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_speakers.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_setup_status.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_setup_windows.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_tts.py").read_text(encoding="utf-8")
        )

        self.assertIn("class AccessibleStatusText(wx.StaticText):", common_text)
        self.assertIn("AccessibleStatusText = ui_common.AccessibleStatusText", main_text)
        expected_statuses = [
            "self.status_display = AccessibleStatusText",
            "self.video_analysis_status_txt = AccessibleStatusText",
            "self.doorbell_summary_txt = AccessibleStatusText",
            "self.prompt_status_txt = AccessibleStatusText",
            "self.setup_next_action_txt = AccessibleStatusText",
            "self.vacuum_status_txt = self._make_accessible_status_text",
            "self.vacuum_room_status_txt = self._make_accessible_status_text",
            "self.ice_maker_status_txt = self._make_accessible_status_text",
            "self.refrigerator_status_txt = self._make_accessible_status_text",
        ]
        missing = [snippet for snippet in expected_statuses if snippet not in main_dashboard]
        self.assertEqual(missing, [], f"Short statuses should be static text: {missing}")

        forbidden_short_status_edit_boxes = [
            "self.status_display = wx.TextCtrl",
            "self.video_analysis_status_txt = wx.TextCtrl",
            "self.doorbell_summary_txt = wx.TextCtrl",
            "self.prompt_status_txt = wx.TextCtrl",
            "self.setup_next_action_txt = wx.TextCtrl",
            "self.vacuum_status_txt = wx.TextCtrl",
            "self.vacuum_room_status_txt = wx.TextCtrl",
            "self.ice_maker_status_txt = wx.TextCtrl",
        ]
        offenders = [snippet for snippet in forbidden_short_status_edit_boxes if snippet in main_dashboard]
        self.assertEqual(offenders, [], f"Short statuses should not be read-only edit boxes: {offenders}")

    def test_runtime_settings_groups_product_areas_without_losing_legacy_keys(self):
        settings = cfg.get_runtime_settings(
            {
                "ha_ip": "192.168.4.50",
                "ha_token": "plain-test-token",
                "rtsp_front": "rtsp://ha/front",
                "rtsp_back": "rtsp://ha/back",
                "doorbell_triggers": {
                    "front": {"trigger_entity_id": "event.front_door_ding"},
                    "back": {"trigger_entity_id": "event.back_door_ding"},
                },
                "speakers": {
                    "Kitchen": {"id": "media_player.kitchen", "type": "ha", "enabled": True, "doorbell": True, "utilities": False},
                    "Office": {"id": "media_player.office", "type": "ha", "enabled": False},
                },
                "broadcast_channels": {"fridge_open": {"mode": "sound only", "chime": "ding.mp3"}},
                "vacuum_rooms": {"vacuum.cinderella": [{"name": "Kitchen", "segment": "7"}]},
            },
            include_env=False,
        )

        self.assertEqual(settings["home_assistant"]["ha_ip"], "192.168.4.50")
        self.assertEqual(settings["doorbell"]["configured_rtsp_front"], "rtsp://ha/front")
        self.assertEqual(settings["doorbell"]["front_trigger_entity_id"], "event.front_door_ding")
        self.assertEqual(settings["speakers"]["speaker_count"], 2)
        self.assertEqual(settings["speakers"]["enabled_count"], 1)
        self.assertEqual(settings["speakers"]["routes"]["doorbell"], ["Kitchen"])
        self.assertEqual(settings["speakers"]["routes"]["utilities"], [])
        self.assertEqual(settings["fridge"]["fridge_open"]["mode"], "chime")
        self.assertEqual(settings["vacuum"]["rooms"]["vacuum.cinderella"][0]["segment"], 7)

    def test_setup_checklist_requires_real_enabled_speaker_routes(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config(
            {
                "ha_ip": "192.168.4.49",
                "ha_token": "token",
                "rtsp_front": "rtsp://front",
                "rtsp_back": "rtsp://back",
                "doorbell_triggers": {
                    "front": {"trigger_entity_id": "binary_sensor.front"},
                    "back": {"trigger_entity_id": "binary_sensor.back"},
                },
                "speakers": {
                    "Kitchen": {
                        "id": "media_player.kitchen",
                        "type": "ha",
                        "enabled": False,
                        "doorbell": True,
                        "utilities": True,
                        "fridge": True,
                    }
                },
            }
        )
        fake.ha_listener = type("Listener", (), {"status": lambda self: {"connected": True}})()

        summary = main.ViperDashboard.build_setup_checklist_summary(fake)

        self.assertIn("Speaker routes: Needs setup", summary)
        self.assertIn("Enabled routes: doorbell 0, utilities 0, fridge/freezer 0", summary)
        self.assertIn("Press Choose Alert Speakers", summary)

    def test_audio_settings_exposes_effective_category_tts_and_chimes(self):
        settings = cfg.get_audio_settings(
            {
                "front_chime": "front.wav",
                "back_chime": "back.wav",
                "tts_defaults": {"engine": "edge", "edge_voice": "en-US-GuyNeural", "speed": "normal"},
                "tts_alerts": {
                    "doorbell": {"use_defaults": True, "engine": "gemini", "speed": "fast"},
                    "utilities": {"use_defaults": False, "engine": "google", "speed": "relaxed"},
                },
            },
            include_env=False,
        )

        self.assertEqual(settings["front_chime"], "front.wav")
        self.assertEqual(settings["back_chime"], "back.wav")
        self.assertEqual(settings["effective_tts_alerts"]["doorbell"]["engine"], "edge")
        self.assertEqual(settings["effective_tts_alerts"]["doorbell"]["speed"], "fast")
        self.assertEqual(settings["effective_tts_alerts"]["utilities"]["engine"], "google")

    def test_text_pushover_checks_http_status(self):
        response = mock.Mock(status_code=400)
        response.raise_for_status.side_effect = Exception("bad token")
        with patch.object(audio.cfg, "get_api_settings", return_value={
            "pushover_enabled": True,
            "pushover_user_key": "user",
            "pushover_api_token": "token",
        }):
            with patch.object(audio._PUSHOVER_SESSION, "post", return_value=response) as post:
                self.assertFalse(audio._send_text_pushover("Test", "Hello"))

        post.assert_called_once()
        response.raise_for_status.assert_called_once()

    def test_image_pushover_checks_http_status(self):
        response = mock.Mock(status_code=400)
        response.raise_for_status.side_effect = Exception("bad token")
        with patch.object(vision.cfg, "get_api_settings", return_value={
            "pushover_enabled": True,
            "pushover_user_key": "user",
            "pushover_api_token": "token",
        }):
            with patch.object(vision._pushover_session, "post", return_value=response) as post:
                self.assertFalse(vision._send_pushover("front door", "Hello", b"jpg"))

        post.assert_called_once()
        response.raise_for_status.assert_called_once()

    def test_audio_dispatch_skips_network_tts_when_no_routed_speakers(self):
        config = cfg.validate_and_normalize_config(
            {
                "tts_engine": "Gemini TTS",
                "speakers": {
                    "Kitchen": {
                        "id": "media_player.kitchen",
                        "type": "ha",
                        "enabled": False,
                        "doorbell": True,
                        "utilities": True,
                        "fridge": True,
                    }
                },
            }
        )

        with patch.object(audio.cfg, "load_config", return_value=config), patch.object(
            audio, "speak_hd_pc"
        ), patch.object(audio, "_generate_network_tts_file") as gen_tts:
            result = audio._execute_announce_all("Test speech", context={"channel": "utilities"})

        self.assertTrue(result["no_targets"])
        gen_tts.assert_not_called()

    def test_release_audit_fails_zero_speaker_routes(self):
        audit = release_audit.Audit(emit=False)
        config = cfg.validate_and_normalize_config(
            {
                "speakers": {
                    "Kitchen": {
                        "id": "media_player.kitchen",
                        "type": "ha",
                        "enabled": False,
                        "doorbell": True,
                        "utilities": True,
                        "fridge": True,
                    }
                }
            }
        )

        release_audit._check_speakers(audit, config)

        self.assertTrue(any("No network playback targets for doorbell" in item for item in audit.failures))
        self.assertTrue(any("all are disabled" in item for item in audit.failures))

    def test_release_audit_notes_disabled_speakers_without_warning_when_routes_work(self):
        audit = release_audit.Audit(emit=False)
        config = cfg.validate_and_normalize_config(
            {
                "speakers": {
                    "Kitchen": {
                        "id": "media_player.kitchen",
                        "type": "ha",
                        "enabled": True,
                        "doorbell": True,
                        "utilities": True,
                        "fridge": True,
                    },
                    "Office": {
                        "id": "media_player.office",
                        "type": "ha",
                        "enabled": False,
                        "doorbell": True,
                        "utilities": True,
                        "fridge": True,
                    },
                }
            }
        )

        release_audit._check_speakers(audit, config)

        self.assertFalse(audit.failures)
        self.assertFalse(audit.warnings)
        self.assertTrue(any("NOTE: Disabled saved speakers" in line for line in audit.lines))

    def test_release_audit_simulates_doorbell_routes(self):
        audit = release_audit.Audit(emit=False)
        config = cfg.validate_and_normalize_config(
            {
                "doorbell_triggers": {
                    "front": {
                        "enabled": True,
                        "source": "ha_state",
                        "trigger_entity_id": "binary_sensor.front_door_ding",
                        "active_states": ["on"],
                        "rtsp_url": "rtsp://camera/front",
                    }
                }
            }
        )

        release_audit._check_doorbells(audit, config, None)

        self.assertFalse(audit.failures)
        self.assertTrue(any("front synthetic state change routes" in line for line in audit.lines))

    def _doorbell_audio_test_config(self):
        return cfg.validate_and_normalize_config(
            {
                "enable_alexa": True,
                "speakers": {
                    "Door HA": {
                        "type": "ha",
                        "id": "media_player.door_ha",
                        "enabled": True,
                        "doorbell": True,
                        "utilities": False,
                        "fridge": False,
                    },
                    "Utility HA": {
                        "type": "ha",
                        "id": "media_player.utility_ha",
                        "enabled": True,
                        "doorbell": False,
                        "utilities": True,
                        "fridge": False,
                    },
                    "Door Sonos": {
                        "type": "sonos",
                        "id": "192.168.1.20",
                        "enabled": True,
                        "doorbell": True,
                        "utilities": False,
                        "fridge": False,
                    },
                    "Disabled Sonos": {
                        "type": "sonos",
                        "id": "192.168.1.21",
                        "enabled": False,
                        "doorbell": True,
                        "utilities": True,
                        "fridge": True,
                    },
                    "Door Alexa": {
                        "type": "alexa",
                        "id": "media_player.door_echo",
                        "enabled": True,
                        "doorbell": True,
                        "utilities": False,
                        "fridge": False,
                    },
                },
            }
        )

    def _global_mute_test_config(self):
        config = self._doorbell_audio_test_config()
        config["global_mute"] = True
        config["speakers"]["Manual HA"] = {
            "type": "ha",
            "id": "media_player.manual_ha",
            "enabled": True,
            "doorbell": True,
            "utilities": True,
            "fridge": True,
        }
        return config

    def test_global_mute_blocks_direct_audio_paths(self):
        config = self._global_mute_test_config()
        calls = []

        with patch.object(audio.cfg, "load_config", return_value=config), \
             patch.object(audio.threading, "Thread", self.ImmediateThread), \
             patch.object(audio, "prep_sonos_speakers", side_effect=lambda *args, **kwargs: calls.append(("prep_sonos", args, kwargs))), \
             patch.object(audio.soco, "SoCo", side_effect=lambda ip: calls.append(("soco", ip)) or f"sonos:{ip}"), \
             patch.object(audio, "_safe_sonos_play", side_effect=lambda *args: calls.append(("sonos", args))), \
             patch.object(audio, "_safe_ha_play", side_effect=lambda *args: calls.append(("ha", args))), \
             patch.object(audio, "_safe_alexa_play", side_effect=lambda *args: calls.append(("alexa", args))), \
             patch.object(audio, "_generate_network_tts_file", side_effect=lambda *args, **kwargs: calls.append(("tts", args, kwargs)) or "test.mp3"), \
             patch.object(audio, "_dispatch_to_sonos", side_effect=lambda *args, **kwargs: calls.append(("dispatch_sonos", args, kwargs))):
            audio.play_broadcast_chime("", "fridge_open")
            audio.test_specific_chime("", "front")
            audio.sonos_instant_chime("front door")
            audio.announce_specific_speaker("ha", "media_player.manual_ha", "Muted speaker test")
            audio.sonos_speak_verdict("Muted verdict")

        self.assertEqual(calls, [])

    def test_global_mute_blocks_notification_queue_and_dispatch(self):
        config = self._global_mute_test_config()
        calls = []

        with patch.object(audio.cfg, "load_config", return_value=config), \
             patch.object(audio, "announce_all", side_effect=lambda *args, **kwargs: calls.append(("announce_all", args, kwargs))), \
             patch.object(audio.threading, "Thread", self.ImmediateThread):
            audio.play_notification("manual", "Muted broadcast")

        self.assertEqual(calls, [])

        with patch.object(audio.cfg, "load_config", return_value=config), \
             patch.object(audio.network_speech_queue, "put", side_effect=lambda *args, **kwargs: calls.append(("queue_put", args, kwargs))), \
             patch.object(audio, "_execute_announce_all", side_effect=lambda *args, **kwargs: calls.append(("execute", args, kwargs))), \
             patch.object(audio.threading, "Thread", self.ImmediateThread):
            audio.announce_all("Muted direct", urgent=True, context={"channel": "doorbell"})

        self.assertEqual(calls, [])

        with patch.object(audio.cfg, "load_config", return_value=config), \
             patch.object(audio, "speak_hd_pc", side_effect=lambda *args: calls.append(("pc", args))), \
             patch.object(audio, "_generate_network_tts_file", side_effect=lambda *args, **kwargs: calls.append(("tts", args, kwargs))):
            result = audio._execute_announce_all("Muted dispatch", context={"channel": "utilities"})

        self.assertTrue(result["muted"])
        self.assertEqual(calls, [])

    def test_doorbell_test_chime_uses_same_speaker_routing_as_live_doorbell(self):
        calls = []
        config = self._doorbell_audio_test_config()

        with patch.object(audio.cfg, "load_config", return_value=config), \
             patch.object(audio, "prep_sonos_speakers", side_effect=lambda target_ips=None, **kwargs: [f"sonos:{ip}" for ip in (target_ips or [])]), \
             patch.object(audio.threading, "Thread", self.ImmediateThread), \
             patch.object(audio, "_safe_sonos_play", side_effect=lambda speaker, url, tag: calls.append(("sonos", speaker, tag))), \
             patch.object(audio, "_safe_ha_play", side_effect=lambda entity, url, headers: calls.append(("ha", entity))), \
             patch.object(audio, "_safe_alexa_play", side_effect=lambda entity, url, headers: calls.append(("alexa", entity))):
            audio.test_specific_chime("", "front")

        self.assertIn(("ha", "media_player.door_ha"), calls)
        self.assertNotIn(("ha", "media_player.utility_ha"), calls)
        self.assertIn(("sonos", "sonos:192.168.1.20", "SONOS CHIME"), calls)
        self.assertFalse(any(call[0] == "sonos" and "192.168.1.21" in call[1] for call in calls))
        self.assertIn(("alexa", "media_player.door_echo"), calls)

    def test_live_doorbell_chime_reaches_home_assistant_speakers_too(self):
        calls = []
        config = self._doorbell_audio_test_config()

        with patch.object(audio.cfg, "load_config", return_value=config), \
             patch.object(audio, "prep_sonos_speakers", side_effect=lambda target_ips=None, **kwargs: [f"sonos:{ip}" for ip in (target_ips or [])]), \
             patch.object(audio.threading, "Thread", self.ImmediateThread), \
             patch.object(audio, "_safe_sonos_play", side_effect=lambda speaker, url, tag: calls.append(("sonos", speaker, tag))), \
             patch.object(audio, "_safe_ha_play", side_effect=lambda entity, url, headers: calls.append(("ha", entity))), \
             patch.object(audio, "_safe_alexa_play", side_effect=lambda entity, url, headers: calls.append(("alexa", entity))):
            audio.sonos_instant_chime("front door")

        self.assertIn(("ha", "media_player.door_ha"), calls)
        self.assertNotIn(("ha", "media_player.utility_ha"), calls)
        self.assertIn(("sonos", "sonos:192.168.1.20", "SONOS INSTANT CHIME"), calls)
        self.assertFalse(any(call[0] == "sonos" and "192.168.1.21" in call[1] for call in calls))
        self.assertIn(("alexa", "media_player.door_echo"), calls)

    def test_doorbell_full_flow_test_runs_directly_after_ha_accepts_event(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config(
            {
                "ha_ip": "homeassistant",
                "ha_port": "8123",
                "ha_token": "token",
                "ha_listener_enabled": True,
                "doorbell_triggers": {
                    "front": {
                        "enabled": True,
                        "source": "ha_state",
                        "trigger_entity_id": "binary_sensor.viper_front_door_ring_motion",
                        "rtsp_url": "rtsp://camera/front",
                    },
                    "back": {
                        "enabled": True,
                        "source": "ha_state",
                        "trigger_entity_id": "binary_sensor.viper_back_door_ring_motion",
                        "rtsp_url": "rtsp://camera/back",
                    },
                },
            }
        )
        fake.notifications = []
        fake.notify = lambda message, priority=0: fake.notifications.append(message)
        fake.ha_listener = mock.Mock()
        fake.ha_listener.status.return_value = {"connected": False, "last_error": "websocket offline"}
        response = mock.Mock()

        with patch.object(main.wx, "CallAfter", lambda func, *args, **kwargs: func(*args, **kwargs)), \
             patch.object(main.requests, "post", return_value=response) as post, \
             patch.object(main, "_handle_doorbell", return_value=("ok", 200)) as handle_doorbell:
            main.ViperDashboard._run_doorbell_full_flow_test(fake, "back")

        post.assert_called_once()
        response.raise_for_status.assert_called_once()
        handle_doorbell.assert_called_once_with("back door", "rtsp://camera/back", "back")
        self.assertTrue(any("listener is not connected" in message for message in fake.notifications))
        self.assertTrue(any("Running the full doorbell flow now" in message for message in fake.notifications))

    def test_fridge_broadcast_chime_uses_fridge_routing_for_all_speaker_types(self):
        calls = []
        config = cfg.validate_and_normalize_config(
            {
                "enable_alexa": True,
                "speakers": {
                    "Fridge HA": {
                        "type": "ha",
                        "id": "media_player.fridge_ha",
                        "enabled": True,
                        "doorbell": False,
                        "utilities": False,
                        "fridge": True,
                    },
                    "Doorbell HA": {
                        "type": "ha",
                        "id": "media_player.doorbell_ha",
                        "enabled": True,
                        "doorbell": True,
                        "utilities": False,
                        "fridge": False,
                    },
                    "Fridge Sonos": {
                        "type": "sonos",
                        "id": "192.168.1.30",
                        "enabled": True,
                        "doorbell": False,
                        "utilities": False,
                        "fridge": True,
                    },
                    "Fridge Alexa": {
                        "type": "alexa",
                        "id": "media_player.fridge_echo",
                        "enabled": True,
                        "doorbell": False,
                        "utilities": False,
                        "fridge": True,
                    },
                },
            }
        )

        with patch.object(audio.cfg, "load_config", return_value=config), \
             patch.object(audio.soco, "SoCo", side_effect=lambda ip: f"sonos:{ip}"), \
             patch.object(audio.threading, "Thread", self.ImmediateThread), \
             patch.object(audio, "_safe_sonos_play", side_effect=lambda speaker, url, tag: calls.append(("sonos", speaker, tag))), \
             patch.object(audio, "_safe_ha_play", side_effect=lambda entity, url, headers: calls.append(("ha", entity))), \
             patch.object(audio, "_safe_alexa_play", side_effect=lambda entity, url, headers: calls.append(("alexa", entity))):
            audio.play_broadcast_chime("", "fridge_open")

        self.assertIn(("ha", "media_player.fridge_ha"), calls)
        self.assertNotIn(("ha", "media_player.doorbell_ha"), calls)
        self.assertIn(("sonos", "sonos:192.168.1.30", "SONOS BROADCAST CHIME"), calls)
        self.assertIn(("alexa", "media_player.fridge_echo"), calls)

    def test_roborock_map_response_parses_rooms(self):
        fake = FakeDashboard()

        rooms = fake._parse_roborock_rooms(_sample_maps_response(), "vacuum.cinderella")

        self.assertEqual([room["name"] for room in rooms], ["Bathroom", "Kitchen", "Living room"])
        self.assertEqual([room["segment"] for room in rooms], [2, 7, 1])
        self.assertEqual(rooms[1]["label"], "Kitchen (7)")

    def test_remote_page_renders_vacuum_controls_from_mocked_home_assistant(self):
        main.dash_app = FakeDashboard()
        main.dash_app.config["vacuum_rooms"]["vacuum.cinderella"] = [
            {"label": "Kitchen (7)", "name": "Kitchen", "map": "Current map", "segment": 7}
        ]

        with patch.object(main.discovery, "get_ha_states", return_value={"ok": True, "states": _sample_states(), "entity_count": 8}):
            response = self.client.get("/remote?vacuum_entity=vacuum.cinderella")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Vacuum Controls", body)
        self.assertIn("Set suction speed", body)
        self.assertNotIn("Experimental custom suction value", body)
        self.assertNotIn("/remote/vacuum/custom_suction", body)
        self.assertIn("cinderella Mop mode", body)
        self.assertIn("cinderella Mop intensity", body)
        self.assertIn("Room cleaning repeat count", body)
        self.assertIn("/remote/vacuum/room_repeat", body)
        self.assertIn("Apply room repeat count", body)
        self.assertNotIn("cinderella Dock Empty mode", body)
        self.assertIn("Turn on cinderella Dock Child lock", body)
        self.assertNotIn("Turn off cinderella Dock Child lock", body)
        self.assertIn("Kitchen", body)
        self.assertNotIn("cinderella Full Cleaning", body)

    def test_remote_page_renders_diagnostics_controls(self):
        main.dash_app = FakeDashboard()
        main.dash_app.build_setup_next_action_summary = lambda: "Core setup is ready."
        main.dash_app.build_setup_checklist_summary = lambda: "Setup Status\n\nOne next action: Run Test Everything."

        with patch.object(main.discovery, "get_ha_states", return_value={"ok": True, "states": _sample_states(), "entity_count": 8}):
            response = self.client.get("/remote")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Diagnostics", body)
        self.assertIn("Health status:", body)
        self.assertIn("Create Support Bundle", body)
        self.assertIn("Save HA Snapshot", body)
        self.assertIn("Setup Status", body)
        self.assertIn("Core setup is ready.", body)
        self.assertIn("Run Safe Setup Smoke Test", body)
        self.assertIn("Restore Optional Items", body)

    def test_remote_ha_snapshot_route_saves_snapshot(self):
        main.dash_app = FakeDashboard()
        main.dash_app.build_setup_next_action_summary = lambda: "Core setup is ready."
        main.dash_app.build_setup_checklist_summary = lambda: "Setup Status"

        import viper_remote_web

        with patch.object(viper_remote_web, "_save_current_ha_snapshot", return_value={
            "ok": True,
            "path": "C:/tmp/snapshot.json",
            "diff": {"added": ["a"], "removed": [], "changed": []},
        }):
            response = self.client.post("/remote/diagnostics/ha_snapshot", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("HA snapshot saved", response.get_data(as_text=True))

    def test_remote_setup_smoke_route_reports_pass_fix(self):
        main.dash_app = FakeDashboard()
        main.dash_app.build_setup_next_action_summary = lambda: "Core setup is ready."
        main.dash_app.build_setup_checklist_summary = lambda: "Setup Status"
        main.dash_app._collect_safe_smoke_results = lambda: [("Config file", True, "ok", "")]
        main.dash_app._format_safe_smoke_report = lambda results: "Smoke Test: PASS"

        response = self.client.post("/remote/setup/smoke", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(main.dash_app.last_remote_setup_smoke_report, "Smoke Test: PASS")
        self.assertIn("Smoke Test: PASS", response.get_data(as_text=True))

    def test_remote_restore_optional_setup_route_clears_skips(self):
        main.dash_app = FakeDashboard()
        main.dash_app.config["setup_skips"] = {"gemini": True, "pushover": False, "fridge": True, "vacuum": False}
        main.dash_app._setup_skip_state = lambda: main.ViperDashboard._setup_skip_state(main.dash_app)
        main.dash_app.record_setup_event = lambda *args, **kwargs: None
        main.dash_app.build_setup_next_action_summary = lambda: "Core setup is ready."
        main.dash_app.build_setup_checklist_summary = lambda: "Setup Status"

        with patch.object(cfg, "save_config") as save_config:
            response = self.client.post("/remote/setup/restore_optional", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        save_config.assert_called_once()
        self.assertFalse(any(main.dash_app.config["setup_skips"].values()))

    def test_desktop_diagnostics_tab_has_health_summary_controls(self):
        diagnostics_text = Path("viper_ui_diagnostics.py").read_text(encoding="utf-8")
        tab_start = diagnostics_text.index("def setup_diagnostics_tab")
        tab_end = diagnostics_text.index("def on_show_about", tab_start)
        tab_text = diagnostics_text[tab_start:tab_end]

        self.assertIn('label="Health Summary"', tab_text)
        self.assertIn("self.diagnostics_health_txt", tab_text)
        self.assertIn('label="Refresh Health Summary"', tab_text)
        self.assertIn("self.refresh_health_summary()", tab_text)
        self.assertIn('label="Home Assistant Watchdog"', tab_text)
        self.assertIn("self.ha_watchdog_txt", tab_text)
        self.assertIn('label="Refresh HA Watchdog"', tab_text)
        self.assertIn('label="Test HA Recovery Push"', tab_text)
        self.assertIn('label="Safe Smoke Test"', tab_text)
        self.assertIn('label="Run Safe Smoke Test"', tab_text)
        self.assertIn('label="Test Front Camera Frame"', tab_text)
        self.assertIn('label="Test Manual Broadcast"', tab_text)
        self.assertIn('label="Test Pushover"', tab_text)
        self.assertIn('label="Save HA Snapshot"', tab_text)
        self.assertNotIn('label="Test Fridge Chime"', tab_text)
        self.assertNotIn('label="Test Freezer Chime"', tab_text)
        self.assertNotIn('label="Simulate Fridge Event"', tab_text)
        self.assertNotIn('label="Simulate Vacuum Event"', tab_text)
        self.assertNotIn('label="Reload Refrigerator SmartThings"', tab_text)

    def test_safe_smoke_report_points_to_first_broken_item(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        results = [
            ("Config file", True, "ok", "save settings"),
            ("HA API", False, "timeout", "Check Home Assistant address, token, and whether HA Core is running."),
            ("Support bundle", True, "ok", "check folder"),
        ]

        text = main.ViperDashboard._format_safe_smoke_report(fake, results)

        self.assertIn("Smoke Test: NEEDS ATTENTION", text)
        self.assertIn("FIX: HA API. timeout. Next: Check Home Assistant address", text)
        self.assertIn("Most important next step:", text)

    def test_safe_smoke_report_pass_invites_optional_hardware_tests(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        results = [
            ("Config file", True, "ok", ""),
            ("HA API", True, "ok", ""),
        ]

        text = main.ViperDashboard._format_safe_smoke_report(fake, results)

        self.assertIn("Smoke Test: PASS", text)
        self.assertIn("Optional next step: use the camera/audio buttons below", text)

    def test_diagnostics_action_buttons_call_expected_routes(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8") + "\n" + Path("viper_ui_diagnostics.py").read_text(encoding="utf-8")

        self.assertIn("def on_run_safe_smoke_test", main_text)
        self.assertIn("def on_test_diagnostics_camera", main_text)
        self.assertIn("def on_test_diagnostics_manual_broadcast", main_text)
        self.assertIn("def on_test_diagnostics_pushover", main_text)
        self.assertIn("def on_test_ha_watchdog_push", main_text)
        self.assertIn("def on_save_diagnostics_ha_snapshot", main_text)
        self.assertIn('_dispatch_broadcast_message(message, channel="manual")', main_text)
        self.assertIn("audio._send_text_pushover", main_text)
        self.assertIn("viper_ha_recovery.send_recovery_test_push", main_text)
        self.assertIn("save_ha_integration_snapshot", main_text)
        self.assertNotIn("def on_test_diagnostics_chime", main_text)
        self.assertNotIn("def on_simulate_diagnostics_fridge_event", main_text)
        self.assertNotIn("def on_simulate_diagnostics_vacuum_event", main_text)

    def test_refrigerator_tab_owns_fridge_chimes_and_smartthings_reload(self):
        fridge_text = Path("viper_ui_fridge.py").read_text(encoding="utf-8")
        diagnostics_text = Path("viper_ui_diagnostics.py").read_text(encoding="utf-8")

        self.assertIn("def _on_test_fridge_chime", fridge_text)
        self.assertIn('label="Reload Refrigerator SmartThings"', fridge_text)
        self.assertIn("def on_reload_refrigerator_smartthings", fridge_text)
        self.assertIn("manual_smartthings_reload", fridge_text)
        self.assertNotIn("on_reload_diagnostics_fridge_smartthings", diagnostics_text)

    def test_diagnostics_pushover_button_sends_test_notification(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({
            "pushover_enabled": True,
            "pushover_user_key": "user",
            "pushover_api_token": "token",
        })
        fake.messages = []
        fake._finish_diagnostics_action = lambda message: fake.messages.append(message)

        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            with patch.object(main.audio, "_send_text_pushover", return_value=True) as send_push:
                main.ViperDashboard._run_diagnostics_pushover_test(fake)

        send_push.assert_called_once()
        self.assertEqual(fake.messages, ["Pushover test sent. Check your phone."])

    def test_filter_check_uses_runtime_ha_settings_and_recovers_address(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({"ha_ip": "homeassistant", "ha_port": "8123", "ha_token": "token"})
        fake.messages = []
        fake.notify = lambda message, priority=0, *args, **kwargs: fake.messages.append(message)
        fake.check_and_repair_home_assistant_address = lambda: fake.config.update({"ha_ip": "192.168.4.50"}) or {"ok": True, "changed": True}
        calls = []

        def fake_get_entity(entity_id, **kwargs):
            calls.append(kwargs.get("ha_ip"))
            if kwargs.get("ha_ip") == "homeassistant":
                return {"ok": False, "error": "unreachable", "message": "Home Assistant is unreachable.", "url": "http://homeassistant:8123/api/states/sensor.refrigerator_water_filter_usage"}
            return {
                "ok": True,
                "entity": {
                    "entity_id": entity_id,
                    "state": "10",
                    "attributes": {"friendly_name": "Water filter usage"},
                },
            }

        with patch.object(main.discovery, "get_entity", side_effect=fake_get_entity), \
             patch.object(main, "safe_submit", side_effect=lambda func, *args, **kwargs: None):
            main.ViperDashboard._run_filter(fake)

        self.assertEqual(calls, ["homeassistant", "192.168.4.50"])
        self.assertIn("Water filter usage: 10 percent.", fake.messages)

    def test_filter_check_reports_unresolved_ha_hostname_clearly(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({"ha_ip": "homeassistant", "ha_port": "8123", "ha_token": "token"})
        fake.messages = []
        fake.notify = lambda message, priority=0, *args, **kwargs: fake.messages.append(message)
        fake.check_and_repair_home_assistant_address = lambda: {"ok": False, "changed": False}

        with patch.object(main.discovery, "get_entity", return_value={
                "ok": False,
                "error": "unreachable",
                "message": "Home Assistant is unreachable.",
                "url": "http://homeassistant:8123/api/states/sensor.refrigerator_water_filter_usage",
             }), \
             patch.object(main.discovery, "resolve_host_to_ip", return_value=""):
            main.ViperDashboard._run_filter(fake)

        self.assertTrue(any("does not resolve from Windows" in message for message in fake.messages))

    def test_remote_page_renders_doorbell_video_controls(self):
        main.dash_app = FakeDashboard()
        main.dash_app.config["doorbell_video_analysis"]["mode"] = "smart"

        with patch.object(main.discovery, "get_ha_states", return_value={"ok": True, "states": _sample_states(), "entity_count": 8}):
            response = self.client.get("/remote")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Doorbell video analysis", body)
        self.assertIn("Smart mode: fast still image first", body)
        self.assertIn("Analyze Front Camera Video Now", body)
        self.assertIn("manual_clip_seconds", body)

    def test_main_window_has_ai_descriptions_tab_without_profile_language(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        prompt_source = Path("viper_ui_prompts.py").read_text(encoding="utf-8")
        prompt_tab_start = prompt_source.index("def setup_prompt_editor_tab")
        prompt_tab_end = prompt_source.index("def _ai_description_style_key", prompt_tab_start)
        prompt_tab_text = prompt_source[prompt_tab_start:prompt_tab_end]
        self.assertIn('self.notebook.AddPage(self.tab_prompts, "AI Descriptions")', main_text)
        self.assertIn("Front door alert", prompt_source)
        self.assertIn("Back door alert", prompt_source)
        self.assertIn("Manual outside video check", prompt_source)
        self.assertIn("Save AI Description Settings", prompt_tab_text)
        self.assertIn("Reset AI Descriptions To Recommended Settings", prompt_tab_text)
        self.assertNotIn("profile", prompt_tab_text.lower())
        self.assertNotIn("default prompt", prompt_tab_text.lower())
        self.assertNotIn("prompt profile to edit", prompt_tab_text.lower())
        self.assertNotIn("Video Prompt Assignment", main_text)
        self.assertNotIn("Video prompt profile to edit:", main_text)

    def test_remote_doorbell_video_settings_are_saved_and_clamped(self):
        main.dash_app = FakeDashboard()

        response = self.client.post(
            "/remote/doorbell/video_settings",
            data={"video_mode": "detailed", "manual_clip_seconds": "99"},
        )

        self.assertEqual(response.status_code, 302)
        settings = main.dash_app.config["doorbell_video_analysis"]
        self.assertTrue(main.dash_app.saved)
        self.assertEqual(settings["mode"], "detailed")
        self.assertEqual(settings["manual_clip_seconds"], settings["max_manual_clip_seconds"])

    def test_remote_manual_video_analysis_submits_background_request(self):
        main.dash_app = FakeDashboard()
        import viper_remote_web

        with patch.object(viper_remote_web, "safe_submit", side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs) or object()):
            response = self.client.post(
                "/remote/doorbell/video_analyze/back",
                data={"manual_clip_seconds": "4"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(main.dash_app.video_analysis_requests, [("back", 4, "remote web interface")])

    def test_desktop_video_status_summary_is_screen_reader_clear(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config(
            {"doorbell_video_analysis": {"mode": "fast", "manual_clip_seconds": 4}}
        )
        fake.last_video_analysis = {
            "front": {
                "description": "The video shows a",
                "source": "desktop app",
                "elapsed": 10.0,
                "incomplete": True,
            }
        }

        text = main.ViperDashboard._video_analysis_summary_text(fake)

        self.assertIn("Mode: Fast.", text)
        self.assertIn("Still image only", text)
        self.assertIn("Smart rules are inactive right now.", text)
        self.assertIn("Manual Analyze Camera Video Now buttons upload 4 seconds.", text)
        self.assertIn("Gemini returned an incomplete answer: The video shows a", text)
        self.assertNotIn("Current mode: Fast mode", text)
        self.assertNotIn("Smart mode parameters", text)

    def test_remote_diagnostics_endpoint_returns_json(self):
        main.dash_app = FakeDashboard()

        response = self.client.get("/remote/diagnostics?format=json")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["app"]["version"], "1.2.4")
        self.assertIn("ffmpeg", payload)

    def test_ring_mqtt_installer_helpers_find_addon_slugs(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        addons = [
            {"slug": "core_mosquitto", "name": "Mosquitto broker"},
            {"slug": "abcd_ring_mqtt", "name": "Ring-MQTT with Video Streaming"},
        ]
        self.assertEqual(
            main.HomeAssistantSetupDialog._find_addon_slug(
                fake,
                addons,
                exact_slugs=("core_mosquitto",),
                text_tokens=("mosquitto",),
            ),
            "core_mosquitto",
        )
        self.assertEqual(
            main.HomeAssistantSetupDialog._find_addon_slug(fake, addons, text_tokens=("ring", "mqtt")),
            "abcd_ring_mqtt",
        )
        ring_addons = [
            {"slug": "a0d7b954_mqtt-io", "name": "MQTT IO", "description": "Expose GPIO modules via MQTT"},
            {"slug": "core_matter_server", "name": "Matter Server", "description": "Pairing devices for Matter support"},
            {
                "slug": "ring_mqtt",
                "name": "Ring-MQTT with Video Streaming",
                "description": "Integrate Ring Devices into Home Assistant via MQTT and RTSP",
                "repository": "03cabcc9",
            },
        ]
        self.assertEqual(
            main.HomeAssistantSetupDialog._find_ring_mqtt_slug(fake, ring_addons),
            "03cabcc9_ring_mqtt",
        )
        self.assertEqual(
            main.HomeAssistantSetupDialog._find_ring_mqtt_slug(
                fake,
                [
                    {"slug": "a0d7b954_mqtt-io", "name": "MQTT IO", "description": "Expose GPIO modules via MQTT"},
                    {"slug": "core_matter_server", "name": "Matter Server", "description": "Pairing devices for Matter support"},
                ],
            ),
            "",
        )
        self.assertTrue(main.HomeAssistantSetupDialog._is_ring_mqtt_slug(fake, "ring_mqtt"))
        self.assertTrue(main.HomeAssistantSetupDialog._is_ring_mqtt_slug(fake, "03cabcc9_ring_mqtt"))
        self.assertFalse(main.HomeAssistantSetupDialog._is_ring_mqtt_slug(fake, "core_matter_server"))

    def test_ring_mqtt_already_installed_routes_to_login_slug(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        captured = []
        store_addons = [
            {"slug": "core_mosquitto", "name": "Mosquitto broker", "installed": True},
            {"slug": "03cabcc9_ring_mqtt", "name": "Ring-MQTT with Video Streaming", "repository": "03cabcc9", "installed": True},
        ]
        fake._get_installed_addons = lambda settings: store_addons
        fake._ensure_addon_started = lambda settings, slug: True
        configured = []
        fake._configure_ring_mqtt_rtsp_port_and_restart = lambda settings: configured.append(settings) or True

        def fake_hassio(settings, method, path, **kwargs):
            if path == "/store/addons":
                return {"data": {"addons": store_addons}}
            return {"data": {}}

        fake._hassio_request = fake_hassio
        fake._finish_install_ring_mqtt_requirements = lambda result: captured.append(result)
        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            main.HomeAssistantSetupDialog._run_install_ring_mqtt_requirements(
                fake,
                {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            )

        self.assertEqual(captured[0]["ring_slug"], "03cabcc9_ring_mqtt")
        self.assertIn("already installed. Opening Ring login now", captured[0]["message"])
        self.assertEqual(len(configured), 1)
        self.assertIn("Ring-MQTT RTSP port 8554: configured.", captured[0]["message"])

    def test_ring_mqtt_fresh_install_routes_to_login_slug(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        captured = []
        requests_seen = []
        store_addons = [
            {"slug": "core_mosquitto", "name": "Mosquitto broker", "installed": False},
            {"slug": "03cabcc9_ring_mqtt", "name": "Ring-MQTT with Video Streaming", "repository": "03cabcc9", "installed": False},
        ]
        fake._get_installed_addons = lambda settings: []
        fake._ensure_addon_started = lambda settings, slug: True
        configured = []
        fake._configure_ring_mqtt_rtsp_port_and_restart = lambda settings: configured.append(settings) or True

        def fake_hassio(settings, method, path, **kwargs):
            requests_seen.append((method, path))
            if path == "/store/addons":
                return {"data": {"addons": store_addons}}
            return {"data": {}}

        fake._hassio_request = fake_hassio
        fake._finish_install_ring_mqtt_requirements = lambda result: captured.append(result)
        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            main.HomeAssistantSetupDialog._run_install_ring_mqtt_requirements(
                fake,
                {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            )

        self.assertEqual(captured[0]["ring_slug"], "03cabcc9_ring_mqtt")
        self.assertIn(("POST", "/store/addons/03cabcc9_ring_mqtt/install"), requests_seen)
        self.assertEqual(len(configured), 1)

    def test_configure_ring_mqtt_rtsp_port_posts_network_mapping_and_restarts(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        calls = []

        def fake_hassio(settings, method, path, **kwargs):
            calls.append((method, path, kwargs.get("payload")))
            return {"data": {}}

        fake._hassio_request = fake_hassio
        fake._ensure_addon_started = lambda settings, slug: calls.append(("ENSURE", slug, None)) or True

        main.HomeAssistantSetupDialog._configure_ring_mqtt_rtsp_port_and_restart(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
        )

        self.assertIn(("POST", "/addons/03cabcc9_ring_mqtt/options", {"network": {"8554/tcp": 8554}}), calls)
        self.assertIn(("POST", "/addons/03cabcc9_ring_mqtt/restart", None), calls)
        self.assertIn(("ENSURE", "03cabcc9_ring_mqtt", None), calls)

    def test_ring_mqtt_port_configuration_failure_reports_manual_fallback(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        captured = []
        store_addons = [
            {"slug": "core_mosquitto", "name": "Mosquitto broker", "installed": True},
            {"slug": "03cabcc9_ring_mqtt", "name": "Ring-MQTT with Video Streaming", "repository": "03cabcc9", "installed": True},
        ]
        fake._get_installed_addons = lambda settings: store_addons
        fake._ensure_addon_started = lambda settings, slug: True
        fake._configure_ring_mqtt_rtsp_port_and_restart = lambda settings: (_ for _ in ()).throw(RuntimeError("not allowed"))

        def fake_hassio(settings, method, path, **kwargs):
            if path == "/store/addons":
                return {"data": {"addons": store_addons}}
            return {"data": {}}

        fake._hassio_request = fake_hassio
        fake._finish_install_ring_mqtt_requirements = lambda result: captured.append(result)
        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            main.HomeAssistantSetupDialog._run_install_ring_mqtt_requirements(
                fake,
                {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            )

        self.assertIn("could not be configured automatically", captured[0]["message"])
        self.assertIn("set network port 8554 for 8554/tcp", captured[0]["message"])

    def test_resolve_addon_login_url_uses_frontend_app_route_for_ingress(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        def fake_hassio(settings, method, path, **kwargs):
            if path == "/addons/abcd_ring_mqtt/info":
                return {"data": {"ingress": True, "ingress_url": "/api/hassio_ingress/oldtoken"}}
            return {"data": {}}

        fake._hassio_request = fake_hassio

        url = main.HomeAssistantSetupDialog._resolve_addon_login_url(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            "abcd_ring_mqtt",
        )

        self.assertEqual(url, "http://192.168.4.49:8123/app/abcd_ring_mqtt")

    def test_resolve_addon_login_url_uses_frontend_app_route_for_basic_ingress(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        def fake_hassio(settings, method, path, **kwargs):
            if path == "/addons/abcd_ring_mqtt/info":
                return {"data": {"ingress": True}}
            return {"data": {}}

        fake._hassio_request = fake_hassio

        url = main.HomeAssistantSetupDialog._resolve_addon_login_url(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            "abcd_ring_mqtt",
        )

        self.assertEqual(url, "http://192.168.4.49:8123/app/abcd_ring_mqtt")

    def test_create_ingress_session_uses_current_user_id_when_available(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        captured = []
        fake._ha_ws_command = lambda settings, command, **kwargs: {"id": "user123"} if command.get("type") == "auth/current_user" else {}

        def fake_hassio(settings, method, path, **kwargs):
            captured.append(kwargs.get("payload"))
            return {"data": {"session": "session123"}}

        fake._hassio_request = fake_hassio

        session = main.HomeAssistantSetupDialog._create_ingress_session(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
        )

        self.assertEqual(session, "session123")
        self.assertEqual(captured[0], {"user_id": "user123"})

    def test_resolve_addon_login_url_uses_frontend_app_route_with_ingress_entry(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        def fake_hassio(settings, method, path, **kwargs):
            if path == "/addons/abcd_ring_mqtt/info":
                return {"data": {"ingress": True, "ingress_entry": "/auth"}}
            return {"data": {}}

        fake._hassio_request = fake_hassio

        url = main.HomeAssistantSetupDialog._resolve_addon_login_url(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            "abcd_ring_mqtt",
        )

        self.assertEqual(url, "http://192.168.4.49:8123/app/abcd_ring_mqtt")

    def test_resolve_addon_login_url_ignores_direct_api_ingress_paths(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        def fake_hassio(settings, method, path, **kwargs):
            if path == "/addons/abcd_ring_mqtt/info":
                return {"data": {"ingress": True, "ingress_entry": "/api/hassio_ingress/oldtoken/login"}}
            return {"data": {}}

        fake._hassio_request = fake_hassio

        url = main.HomeAssistantSetupDialog._resolve_addon_login_url(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            "abcd_ring_mqtt",
        )

        self.assertEqual(url, "http://192.168.4.49:8123/app/abcd_ring_mqtt")
        self.assertNotIn("/api/hassio_ingress", url)

    def test_resolve_addon_login_url_refuses_repository_url(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        def fake_hassio(settings, method, path, **kwargs):
            if path == "/addons/03cabcc9_ring_mqtt/info":
                return {"data": {"url": "https://github.com/tsightler/ring-mqtt-ha-addon"}}
            if path == "/ingress/session":
                return {"data": {}}
            return {"data": {}}

        fake._hassio_request = fake_hassio

        url = main.HomeAssistantSetupDialog._resolve_addon_login_url(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            "ring_mqtt",
        )

        self.assertEqual(url, "http://192.168.4.49:8123/app/03cabcc9_ring_mqtt")
        self.assertNotIn("github.com", url)

    def test_resolve_addon_login_url_uses_webui(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        fake._hassio_request = lambda settings, method, path, **kwargs: {"data": {"webui": "[PROTO:ssl]://[HOST]:[PORT:55123]"}}

        url = main.HomeAssistantSetupDialog._resolve_addon_login_url(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            "some_other_addon",
        )

        self.assertEqual(url, "http://192.168.4.49:55123")

    def test_resolve_ring_mqtt_login_url_is_confirmed_full_slug_route(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        fake._hassio_request = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not query HA for Ring-MQTT login URL"))

        url = main.HomeAssistantSetupDialog._resolve_addon_login_url(
            fake,
            {"ha_ip": "192.168.4.50", "ha_port": "8123", "ha_token": "token"},
            "ring_mqtt",
        )

        self.assertEqual(url, "http://192.168.4.50:8123/app/03cabcc9_ring_mqtt")

    def test_ring_mqtt_log_scan_extracts_rtsp_streams(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        log_text = (
            '2026 ring-attr [Front Door] ring/abc123/camera/343ea489ad6c/info/state '
            '{"stream_Source":"rtsp://03cabcc9-ring-mqtt:8554/343ea489ad6c_live"}\n'
            '2026 ring-attr [Back door] ring/abc123/camera/343ea4745067/info/state '
            '{"stream_Source":"rtsp://03cabcc9-ring-mqtt:8554/343ea4745067_live"}'
        )

        class Response:
            status_code = 200
            text = log_text

        with patch.object(main.requests, "get", return_value=Response()) as get:
            result = main.HomeAssistantSetupDialog._run_find_ring_mqtt_log_streams(
                fake,
                {"ha_ip": "192.168.4.50", "ha_port": "8123", "ha_token": "token"},
                "192.168.4.50",
            )

        get.assert_called_once()
        self.assertEqual(len(result["streams"]), 2)
        self.assertEqual(result["streams"][0]["friendly_name"], "Front Door")
        self.assertEqual(result["streams"][0]["rtsp_url"], "rtsp://192.168.4.50:8554/343ea489ad6c_live")
        self.assertEqual(result["streams"][1]["rtsp_url"], "rtsp://192.168.4.50:8554/343ea4745067_live")

    def test_ring_mqtt_login_dialog_defaults_to_accessible_browser_guide(self):
        class ParentFrame(main.wx.Frame):
            def on_find_live_rtsp_streams(self, event):
                return None

        app = main.wx.App.Get() or main.wx.App(False)
        parent = ParentFrame(None)
        dlg = main.RingMqttLoginDialog(
            parent,
            "http://192.168.4.49:8123/app/03cabcc9_ring_mqtt",
            ha_login_url="http://192.168.4.49:8123/config/app/03cabcc9_ring_mqtt/info",
        )
        try:
            self.assertIsNone(dlg.webview)
            self.assertEqual(dlg.btn_ha_login.GetLabel(), "Open Ring-MQTT App Page In Browser")
            self.assertEqual(dlg.btn_ring_login.GetLabel(), "Try Direct Ring-MQTT Web UI In Browser")
            self.assertEqual(dlg.btn_try_embedded.GetLabel(), "Try Embedded Browser")
        finally:
            dlg.Destroy()
            parent.Destroy()

    def test_ring_mqtt_login_dialog_browser_buttons_open_expected_urls(self):
        class ParentFrame(main.wx.Frame):
            def on_find_live_rtsp_streams(self, event):
                return None

        app = main.wx.App.Get() or main.wx.App(False)
        parent = ParentFrame(None)
        dlg = main.RingMqttLoginDialog(
            parent,
            "http://192.168.4.49:8123/app/03cabcc9_ring_mqtt",
            ha_login_url="http://192.168.4.49:8123/config/app/03cabcc9_ring_mqtt/info",
        )
        try:
            with patch.object(setup_wizard, "open_url") as browser_open:
                dlg.on_ha_login(None)
                dlg.on_ring_login(None)
            self.assertEqual(browser_open.call_args_list[0].args[0], "http://192.168.4.49:8123/config/app/03cabcc9_ring_mqtt/info")
            self.assertEqual(browser_open.call_args_list[1].args[0], "http://192.168.4.49:8123/app/03cabcc9_ring_mqtt")
        finally:
            dlg.Destroy()
            parent.Destroy()

    def test_ring_mqtt_login_dialog_auto_opens_home_assistant_page(self):
        class ParentFrame(main.wx.Frame):
            def on_find_live_rtsp_streams(self, event):
                return None

        app = main.wx.App.Get() or main.wx.App(False)
        parent = ParentFrame(None)
        with patch.object(setup_wizard, "open_url", return_value=True) as open_url:
            dlg = main.RingMqttLoginDialog(
                parent,
                "http://192.168.4.49:8123/app/03cabcc9_ring_mqtt",
                ha_login_url="http://192.168.4.49:8123/config/app/03cabcc9_ring_mqtt/info",
            )
            try:
                dlg.open_initial_home_assistant_page()
            finally:
                dlg.Destroy()
                parent.Destroy()
        open_url.assert_called_with("http://192.168.4.49:8123/config/app/03cabcc9_ring_mqtt/info")

    def test_open_url_uses_startfile_fallback_when_webbrowser_fails(self):
        with patch.object(main.webbrowser, "open", return_value=False):
            with patch.object(main.os, "name", "nt"):
                with patch.object(main.os, "startfile") as startfile:
                    self.assertTrue(main.open_url("http://192.168.4.49:8123/"))
        startfile.assert_called_once_with("http://192.168.4.49:8123/")

    def test_open_ring_mqtt_login_uses_apps_page_not_legacy_addon_route(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        calls = []
        fake._settings = lambda: {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"}
        fake._ensure_addon_started = lambda settings, slug: True
        fake._resolve_addon_login_url = lambda settings, slug: main.HomeAssistantSetupDialog._absolute_ha_url(fake, settings, "/app/03cabcc9_ring_mqtt")
        fake._set_setup_status = lambda *args, **kwargs: None
        fake._after_ring_mqtt_login = lambda: None

        class FakeDialog:
            def __init__(self, parent, url, ha_login_url=""):
                calls.append((url, ha_login_url))

            def ShowModal(self):
                return main.wx.ID_CANCEL

            def Destroy(self):
                return None

        with patch.object(setup_wizard, "RingMqttLoginDialog", FakeDialog):
            main.HomeAssistantSetupDialog._open_ring_mqtt_login(fake, "03cabcc9_ring_mqtt")

        self.assertEqual(calls[0][0], "http://192.168.4.49:8123/app/03cabcc9_ring_mqtt")
        self.assertEqual(calls[0][1], "http://192.168.4.49:8123/config/app/03cabcc9_ring_mqtt/info")
        self.assertNotIn("/hassio/addon/", calls[0][1])

    def test_open_ring_mqtt_login_refuses_matter_slug(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        messages = []
        fake._settings = lambda: {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"}
        fake._set_setup_status = lambda message, **kwargs: messages.append(message)

        with patch.object(setup_wizard, "RingMqttLoginDialog") as dialog:
            main.HomeAssistantSetupDialog._open_ring_mqtt_login(fake, "core_matter_server")

        dialog.assert_not_called()
        self.assertIn("refused to open", messages[0].lower())

    def test_normalize_addon_webui_replaces_home_assistant_placeholders(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        url = main.HomeAssistantSetupDialog._normalize_addon_webui(
            fake,
            {"ha_ip": "192.168.4.49", "ha_port": "8123"},
            "[PROTO:ssl]://[HOST]:[PORT:8080]",
        )

        self.assertEqual(url, "http://192.168.4.49:8080")

    def test_supervisor_permission_check_reports_rejected_external_token(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        class FakeResponse:
            status_code = 403

            def raise_for_status(self):
                raise AssertionError("raise_for_status should not run for rejected tokens")

        with patch.object(main.requests, "request", return_value=FakeResponse()):
            with patch.object(
                main.HomeAssistantSetupDialog,
                "_hassio_ws_request",
                side_effect=RuntimeError("Home Assistant rejected this token for Supervisor add-on installation."),
            ):
                result = main.HomeAssistantSetupDialog._check_supervisor_install_permission(
                    fake,
                    {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
                )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "supervisor_token_rejected")
        self.assertIn("Supervisor add-on management rejected", result["message"])

    def test_hassio_request_falls_back_to_websocket_when_rest_rejects_token(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        class FakeResponse:
            status_code = 401

            def raise_for_status(self):
                raise AssertionError("raise_for_status should not run for rejected tokens")

        with patch.object(main.requests, "request", return_value=FakeResponse()):
            with patch.object(
                main.HomeAssistantSetupDialog,
                "_hassio_ws_request",
                return_value={"healthy": True},
            ) as ws_request:
                result = main.HomeAssistantSetupDialog._hassio_request(
                    fake,
                    {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
                    "GET",
                    "/supervisor/info",
                )

        self.assertEqual(result, {"healthy": True})
        ws_request.assert_called_once()

    def test_supervisor_permission_check_accepts_admin_capable_token(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)

        class FakeResponse:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"data": {"healthy": True}}

        with patch.object(main.requests, "request", return_value=FakeResponse()):
            result = main.HomeAssistantSetupDialog._check_supervisor_install_permission(
                fake,
                {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"},
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")

    def test_web_room_refresh_saves_rooms_to_config(self):
        main.dash_app = FakeDashboard()

        response = self.client.post("/remote/vacuum/rooms", data={"vacuum_entity": "vacuum.cinderella"})

        self.assertEqual(response.status_code, 302)
        self.assertTrue(main.dash_app.saved)
        rooms = main.dash_app.config["vacuum_rooms"]["vacuum.cinderella"]
        self.assertEqual(len(rooms), 3)
        self.assertEqual(rooms[1]["name"], "Kitchen")

    def test_web_room_clean_sends_segment_clean_command(self):
        main.dash_app = FakeDashboard()

        response = self.client.post(
            "/remote/vacuum/clean_rooms",
            data={
                "vacuum_entity": "vacuum.cinderella",
                "segments": ["7", "1"],
                "repeat": "3",
            },
        )

        self.assertEqual(response.status_code, 302)
        service, payload = main.dash_app.service_calls[-1]
        self.assertEqual(service, "vacuum/send_command")
        self.assertEqual(payload["entity_id"], "vacuum.cinderella")
        self.assertEqual(payload["command"], "app_segment_clean")
        self.assertEqual(payload["params"], [{"segments": [7, 1], "repeat": 3}])
        self.assertEqual(main.dash_app.config["vacuum_room_repeat_count"], 3)

    def test_web_room_repeat_count_can_be_saved_without_loaded_rooms(self):
        main.dash_app = FakeDashboard()

        response = self.client.post(
            "/remote/vacuum/room_repeat",
            data={"vacuum_entity": "vacuum.cinderella", "repeat": "3"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(main.dash_app.config["vacuum_room_repeat_count"], 3)

    def test_web_room_clean_applies_selected_cleaning_mode_first(self):
        main.dash_app = FakeDashboard()
        main.dash_app._last_web_vacuum_controls = {"vacuum.cinderella": _sample_states()}
        response = self.client.post(
            "/remote/vacuum/clean_rooms",
            data={
                "vacuum_entity": "vacuum.cinderella",
                "segments": ["7"],
                "repeat": "1",
                "cleaning_mode": "vacuum_only",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(
            ("select/select_option", {"entity_id": "select.cinderella_cleaning_mode", "option": "vacuum_only"}),
            main.dash_app.service_calls,
        )
        self.assertEqual(main.dash_app.service_calls[-1][0], "vacuum/send_command")
        self.assertEqual(main.dash_app.config["vacuum_cleaning_mode"], "vacuum_only")

    def test_web_vacuum_context_includes_state_specific_actions_and_modes(self):
        main.dash_app = FakeDashboard()
        main.dash_app.config["vacuum_room_repeat_count"] = 2
        with main.app.test_request_context("/remote?vacuum_entity=vacuum.cinderella"):
            with patch.object(main.discovery, "get_ha_states", return_value={"ok": True, "states": _sample_states()}):
                context = main._build_web_vacuum_context()

        action_services = {action["service"] for action in context["actions"]}
        self.assertIn("vacuum/start", action_services)
        self.assertNotIn("vacuum/pause", action_services)
        self.assertEqual(context["cleaning_mode"], "vacuum_mop")
        self.assertEqual(context["room_repeat_count"], 2)
        self.assertIn({"value": "mop_only", "label": "Mop only"}, context["cleaning_modes"])

    def test_web_vacuum_setting_routes_select_number_and_child_lock(self):
        main.dash_app = FakeDashboard()

        self.client.post(
            "/remote/vacuum/setting",
            data={
                "vacuum_entity": "vacuum.cinderella",
                "entity_id": "select.cinderella_mop_mode",
                "domain": "select",
                "option": "deep",
            },
        )
        self.client.post(
            "/remote/vacuum/setting",
            data={
                "vacuum_entity": "vacuum.cinderella",
                "entity_id": "number.cinderella_volume",
                "domain": "number",
                "value": "55",
            },
        )
        self.client.post(
            "/remote/vacuum/setting",
            data={
                "vacuum_entity": "vacuum.cinderella",
                "entity_id": "switch.cinderella_dock_child_lock",
                "domain": "switch",
                "turn_on": "1",
            },
        )

        self.assertEqual(
            main.dash_app.service_calls,
            [
                ("select/select_option", {"entity_id": "select.cinderella_mop_mode", "option": "deep"}),
                ("number/set_value", {"entity_id": "number.cinderella_volume", "value": 55.0}),
                ("switch/turn_on", {"entity_id": "switch.cinderella_dock_child_lock"}),
            ],
        )

    def test_vacuum_room_selection_uses_real_checkboxes_for_screen_readers(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        vacuum_text = Path("viper_ui_vacuum.py").read_text(encoding="utf-8")
        desktop_text = main_text + "\n" + vacuum_text
        vacuum_tab = vacuum_text.split("def setup_vacuum_tab", 1)[1].split("def on_refresh_vacuum", 1)[0]
        room_refresh = vacuum_text.split("def _finish_vacuum_room_refresh", 1)[1].split("def _sanitize_vacuum_rooms", 1)[0]

        self.assertIn("self.vacuum_room_scroll = wx.ScrolledWindow", vacuum_tab)
        self.assertIn("wx.CheckBox(self.vacuum_room_scroll", room_refresh)
        self.assertIn("_room_checkbox_label", room_refresh)
        self.assertIn("room ID", desktop_text)
        self.assertNotIn("wx.CheckListBox(self.tab_vacuum", vacuum_tab)

    def test_vacuum_dynamic_setting_buttons_include_target_names(self):
        vacuum_text = Path("viper_ui_vacuum.py").read_text(encoding="utf-8")
        dynamic = vacuum_text.split("def _rebuild_vacuum_dynamic_controls", 1)[1].split("def _show_vacuum_setting", 1)[0]

        self.assertIn('btn_label = f"Apply {label}"', dynamic)
        self.assertIn('btn_label = f"Turn {\'on\' if turn_on else \'off\'} {label}"', dynamic)
        self.assertNotIn('btn_on_label = f"Turn on {label}"', dynamic)
        self.assertNotIn('btn_off_label = f"Turn off {label}"', dynamic)
        self.assertIn('btn_label = f"Set {label}"', dynamic)
        self.assertIn('btn_label = f"Press {label}"', dynamic)

    def test_flaky_roborock_dock_empty_mode_is_hidden_from_easy_settings(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        remote_web_text = Path("viper_remote_web.py").read_text(encoding="utf-8")
        vacuum_text = Path("viper_vacuum.py").read_text(encoding="utf-8")

        self.assertFalse(main._web_show_vacuum_setting({"entity_id": "select.cinderella_dock_empty_mode"}))
        self.assertTrue(main._web_show_vacuum_setting({"entity_id": "select.cinderella_mop_intensity"}))
        self.assertTrue(vacuum.is_hidden_vacuum_setting_entity_id("select.cinderella_dock_empty_mode"))
        self.assertIn("HIDDEN_VACUUM_SETTING_SUFFIXES", main_text)
        self.assertIn('"_dock_empty_mode"', vacuum_text)
        self.assertIn("Home Assistant reports it but rejects write attempts", remote_web_text)

    def test_vacuum_settings_use_slow_service_timeout_and_clear_timeout_message(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        service_text = (
            main_text
            + "\n"
            + Path("viper_ui_fridge.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_vacuum.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ha_client.py").read_text(encoding="utf-8")
        )
        compact = re.sub(r"\s+", " ", service_text)

        self.assertIn('"select/select_option", {"entity_id": entity_id, "option": option}, f"Set {entity_id} to {option}.", timeout=30', compact)
        self.assertIn('"number/set_value", {"entity_id": entity_id, "value": value}, f"Set {entity_id} to {value}.", timeout=30', compact)
        self.assertIn('except requests.exceptions.ReadTimeout:', service_text)
        self.assertIn("press Refresh vacuum controls", service_text)

    def test_vacuum_setting_refresh_restores_focus_to_pressed_action_button(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        vacuum_text = Path("viper_ui_vacuum.py").read_text(encoding="utf-8")
        desktop_text = main_text + "\n" + vacuum_text
        dynamic = vacuum_text.split("def _rebuild_vacuum_dynamic_controls", 1)[1].split("def _show_vacuum_setting", 1)[0]
        service_runner = vacuum_text.split("def _run_ha_service_async", 1)[1]

        self.assertIn("self.vacuum_action_buttons = {}", desktop_text)
        self.assertIn("self._pending_vacuum_focus_entity_id = \"\"", desktop_text)
        self.assertIn("self.vacuum_action_buttons[entity_id] = btn", dynamic)
        self.assertIn("def _restore_pending_vacuum_focus", desktop_text)
        self.assertIn("def _focus_vacuum_action_button", desktop_text)
        self.assertIn("restore_focus_entity_id=entity_id", desktop_text)
        self.assertIn("self._pending_vacuum_focus_entity_id = restore_focus_entity_id", service_runner)
        self.assertIn("wx.CallAfter(self._focus_vacuum_action_button, button)", desktop_text)

    def test_desktop_accessibility_contract_for_statuses_and_buttons(self):
        main_text = Path("main.pyw").read_text(encoding="utf-8")
        main_dashboard = (
            main_text.split("class ViperDashboard", 1)[1]
            + "\n"
            + Path("viper_ui_dashboard.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_device_tools.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_doorbell.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_vacuum.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_diagnostics.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_lifecycle.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_prompts.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_speakers.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_setup_status.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_setup_windows.py").read_text(encoding="utf-8")
            + "\n"
            + Path("viper_ui_tts.py").read_text(encoding="utf-8")
        )

        forbidden_button_labels = [
            'label="Apply setting"',
            'label="Set number"',
            'label="Press button"',
            'label="Turn on"',
            'label="Turn off"',
            'label="Test"',
            'label="Del"',
        ]
        for label in forbidden_button_labels:
            self.assertNotIn(label, main_dashboard, f"Desktop button label is too generic for JAWS: {label}")

        focusable_status_names = [
            "Global mute status.",
            "Setup Status.",
            "Setup checklist.",
            "Doorbell video analysis status.",
            "Doorbell Vision status.",
            "AI Description status.",
            "Vacuum status.",
            "Vacuum room status.",
            "Health Summary.",
            "Safe Smoke Test results.",
            "Speed diagnostics status.",
            "Home Assistant status.",
        ]
        missing = [name for name in focusable_status_names if name not in main_dashboard]
        self.assertEqual(missing, [], f"Readable desktop status names missing: {missing}")

        literal_button_labels = re.findall(r"wx\.Button\([^\\n]+label=\"([^\"]*)\"", main_dashboard)
        empty_or_tiny = [label for label in literal_button_labels if len(label.strip()) < 2]
        self.assertEqual(empty_or_tiny, [], "Desktop buttons need visible text that JAWS can announce.")

        checklist_uses = re.findall(r"self\.([A-Za-z0-9_]+)\s*=\s*wx\.CheckListBox", main_dashboard)
        self.assertEqual(
            checklist_uses,
            ["speaker_list"],
            "wx.CheckListBox should only be used for the speaker list, which has explicit speech handlers. Use real wx.CheckBox controls elsewhere.",
        )

    def test_speaker_refresh_before_lazy_tab_exists_is_deferred(self):
        fake = type("FakeDashboard", (), {})()
        fake.config = {
            "speakers": {
                "Entryway": {"id": "media_player.entryway", "type": "ha", "enabled": True},
            }
        }

        main.ViperDashboard.refresh_speaker_list(fake)
        main.ViperDashboard._sync_speaker_routing_controls(fake)

        self.assertTrue(fake._pending_speaker_list_refresh)
        self.assertTrue(fake._pending_speaker_route_sync)

    def test_remote_accessibility_contract_for_buttons_and_statuses(self):
        template = Path("templates/remote.html").read_text(encoding="utf-8")
        parser = RemoteAccessibilityParser()
        parser.feed(template)

        ambiguous = []
        generic_labels = {
            "apply setting",
            "turn on",
            "turn off",
            "set number",
            "press button",
            "test",
            "del",
            "delete",
            "save",
            "close",
        }
        for button in parser.buttons:
            attrs = button["attrs"]
            text = _rendered_text(button["text"])
            accessible = _rendered_text(attrs.get("aria-label") or text)
            normalized = accessible.lower()
            if not accessible:
                ambiguous.append(f"line {button['line']}: empty button")
            elif normalized in generic_labels and not attrs.get("aria-label"):
                ambiguous.append(f"line {button['line']}: generic button text {accessible!r}")
            elif normalized in {"turn on", "turn off", "apply", "set"}:
                ambiguous.append(f"line {button['line']}: missing target in button text {accessible!r}")
        self.assertEqual(ambiguous, [], "Remote buttons need target-specific accessible names for JAWS.")

        self.assertIn('id="global-mute-status-text"', template)
        self.assertIn('id="arm-status-text"', template)
        self.assertIn('aria-live="polite"', template)
        self.assertIn('role="alert"', template)
        self.assertIn('aria-label="Doorbell trigger status"', template)
        self.assertIn('aria-label="Latest doorbell video analysis results"', template)
        self.assertIn('aria-label="System health summary"', template)
        self.assertIn('aria-label="Setup next action summary"', template)
        self.assertIn('aria-label="Setup checklist summary"', template)

    def test_remote_accessibility_contract_for_form_controls(self):
        template = Path("templates/remote.html").read_text(encoding="utf-8")
        parser = RemoteAccessibilityParser()
        parser.feed(template)

        unlabeled = []
        for control in parser.controls:
            attrs = control["attrs"]
            control_type = (attrs.get("type") or "").lower()
            if control_type in {"hidden", "submit"}:
                continue
            control_id = attrs.get("id")
            has_label = bool(control_id and control_id in parser.labels_for)
            has_aria = bool(attrs.get("aria-label") or attrs.get("aria-labelledby") or attrs.get("aria-describedby"))
            if not (has_label or has_aria or control["inside_label"]):
                name = attrs.get("name") or attrs.get("id") or control["tag"]
                unlabeled.append(f"line {control['line']}: {control['tag']} {name}")
        self.assertEqual(unlabeled, [], "Remote form controls need a label or aria text for screen readers.")

    def test_setup_wizard_accessibility_contract(self):
        setup_text = Path("viper_ui_setup_wizard.py").read_text(encoding="utf-8")
        wizard_text = setup_text.split("class ViperSetupWizardDialog", 1)[1]

        required_status_names = [
            "Setup wizard page title",
            "Current setup step status",
            "Setup wizard instructions",
            "Current setup checklist",
        ]
        missing = [name for name in required_status_names if name not in wizard_text]
        self.assertEqual(missing, [], f"Setup wizard readable status names missing: {missing}")

        required_buttons = [
            "Find Home Assistant",
            "Check This PC And Home Assistant",
            "Install Home Assistant",
            "Open Home Assistant Account Setup",
            "Open Home Assistant Token Page",
            "Save Selected Doorbell Triggers",
            "Save Selected Camera Streams",
            "Test Front Doorbell Camera",
            "Test Back Doorbell Camera",
            "Save Selected Speakers",
            "Test Checked Speakers",
            "Set Up Refrigerator Alerts",
            "Set Up Robot Vacuum",
            "Refresh Checklist",
        ]
        missing_buttons = [label for label in required_buttons if label not in wizard_text]
        self.assertEqual(missing_buttons, [], f"Setup wizard button labels missing: {missing_buttons}")

        forbidden = ['label="Test"', 'label="Save"', 'label="Apply setting"', 'label="Turn on"', 'label="Turn off"']
        present = [label for label in forbidden if label in wizard_text]
        self.assertEqual(present, [], "Setup wizard should not introduce generic button labels.")

    def test_accessibility_report_generator_writes_release_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            report_path = Path(tmp) / "accessibility_report.txt"
            report = accessibility_report.build_report(Path.cwd())
            report_path.write_text(report, encoding="utf-8")
            text = report_path.read_text(encoding="utf-8")

        self.assertIn("Viper Vision Accessibility Control Inventory", text)
        self.assertIn("Desktop wx Controls", text)
        self.assertIn("Remote Web Controls", text)
        self.assertIn("button: self.btn_arm", text)
        self.assertIn("Turn On Global Mute", text)
        self.assertNotIn("NO LABEL FOUND", text)

    def test_cinderella_specific_dock_error_prefers_dock_bucket(self):
        main.dash_app = FakeDashboard()
        main.dash_app.config["cinderella_messages"]["specific_errors"]["dock_duct_blockage"] = [
            "Dock duct blockage test message."
        ]

        message = main.choose_cinderella_message("error", error="duct_blockage", source="dock")

        self.assertEqual(message, "Dock duct blockage test message.")

    def test_current_config_requires_structured_doorbell_triggers(self):
        normalized = cfg.validate_and_normalize_config(
            {
                "ha_ip": "192.168.1.10",
                "front_camera_id": "front123",
                "back_camera_id": "back456",
                "rtsp_front": "rtsp://example/front",
                "front_doorbell_mqtt_topic": "ring/root/camera/front123/motion/state",
            }
        )

        self.assertTrue(normalized["ha_listener_enabled"])
        self.assertEqual(normalized["doorbell_triggers"]["front"]["rtsp_url"], "")
        self.assertEqual(normalized["doorbell_triggers"]["front"]["camera_id"], "")
        self.assertEqual(normalized["doorbell_triggers"]["front"]["mqtt_topic"], "")
        self.assertFalse(normalized["doorbell_triggers"]["front"]["enabled"])
        self.assertEqual(normalized["doorbell_triggers"]["back"]["rtsp_url"], "")

    def test_config_discards_unknown_runtime_source_keys(self):
        normalized = cfg.validate_and_normalize_config(
            {
                "ha_ip": "192.168.1.10",
                "ha_token_source": "windows_credential_manager",
                "gemini_api_key_source": "environment",
                "old_unused_option": True,
            }
        )

        self.assertEqual(normalized["ha_ip"], "192.168.1.10")
        self.assertNotIn("ha_token_source", normalized)
        self.assertNotIn("gemini_api_key_source", normalized)
        self.assertNotIn("old_unused_option", normalized)

    def test_setup_dialog_uses_configured_rtsp_not_derived_guess(self):
        settings = cfg.get_doorbell_settings(
            {
                "ha_ip": "192.168.1.10",
                "front_camera_id": "front123",
                "back_camera_id": "back456",
                "rtsp_front": "",
                "rtsp_back": "",
            },
            include_env=False,
        )

        self.assertEqual(settings["configured_rtsp_front"], "")
        self.assertEqual(settings["configured_rtsp_back"], "")
        self.assertEqual(settings["rtsp_front"], "rtsp://192.168.1.10:8554/front123_live")
        self.assertEqual(settings["rtsp_back"], "rtsp://192.168.1.10:8554/back456_live")

    def test_setup_dialog_does_not_advertise_ring_rtsp_guesses(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")

        self.assertIn('label="Discover Devices"', text)
        self.assertIn("configured_rtsp_front", text)
        self.assertNotIn('self.rtsp_front_txt.SetValue(found["rtsp_url"])', text)
        self.assertNotIn('self.rtsp_back_txt.SetValue(found["rtsp_url"])', text)
        self.assertNotIn('lines.append(f"  RTSP: {item[', text)

    def test_setup_rtsp_discovery_tests_all_candidates(self):
        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        fake._normalize_rtsp_host = lambda url, host: url
        captured = []
        streams = [
            {"name": "front_live", "rtsp_url": "rtsp://ha:8554/front_live"},
            {"name": "back_live", "rtsp_url": "rtsp://ha:8554/back_live"},
            {"name": "side_live", "rtsp_url": "rtsp://ha:8554/side_live"},
        ]

        def fake_grab_frame(url, *_args, **_kwargs):
            captured.append(url)
            return "frame.jpg" if "side" not in url else ""

        with patch.object(main.vision, "grab_frame", side_effect=fake_grab_frame):
            with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args: func(*args)):
                fake._finish_all_discovered_rtsp_tests = lambda results, host, attempts: captured.append(
                    ("results", [item["ok"] for item in results])
                )
                main.HomeAssistantSetupDialog._run_all_discovered_rtsp_tests(fake, streams, "ha", [])

        self.assertEqual(
            captured[:3],
            ["rtsp://ha:8554/front_live", "rtsp://ha:8554/back_live", "rtsp://ha:8554/side_live"],
        )
        self.assertEqual(captured[3], ("results", [True, True, False]))

    def test_ring_mqtt_stream_discovery_does_not_start_from_ha_camera_entities(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")

        self.assertNotIn('settings["_candidate_streams"] = self._camera_rtsp_candidates_from_discovery(host)', text)
        self.assertIn("_run_find_ha_ring_rtsp_streams", text)
        self.assertIn("_run_find_ring_mqtt_log_streams", text)

    def test_speaker_discovery_formats_ha_and_sonos_candidates_without_adding(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = {
            "speakers": {
                "Saved Sonos": {"id": "192.168.4.20", "type": "sonos"},
            }
        }
        result = {
            "ok": True,
            "categories": {
                "media_players": [
                    {
                        "entity_id": "media_player.living_room",
                        "friendly_name": "Living Room",
                        "platform": "cast",
                    },
                    {
                        "entity_id": "media_player.kitchen_sonos",
                        "friendly_name": "Kitchen Sonos",
                        "platform": "sonos",
                    },
                ]
            },
        }

        ha_candidates = main.ViperDashboard._ha_speaker_candidates_from_result(fake, result)

        self.assertEqual(len(ha_candidates), 2)
        self.assertEqual(ha_candidates[0]["name"], "Living Room")
        self.assertFalse(ha_candidates[0]["is_sonos"])
        self.assertTrue(ha_candidates[1]["is_sonos"])
        self.assertEqual(fake.config["speakers"], {"Saved Sonos": {"id": "192.168.4.20", "type": "sonos"}})

    def test_speaker_discovery_reports_network_sonos_not_clearly_in_ha(self):
        calls = []
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = {"speakers": {}}
        fake._show_text_dialog = lambda title, text: calls.append((title, text))
        fake.notify = lambda text, priority=5, interrupt=False: calls.append(("notify", text))
        fake._speaker_candidate_lines = lambda candidates, title: main.ViperDashboard._speaker_candidate_lines(fake, candidates, title)
        fake._configured_speaker_ids = lambda: set()
        ha_candidates = [
            {
                "name": "Kitchen Sonos",
                "id": "media_player.kitchen_sonos",
                "type": "ha",
                "source": "Home Assistant",
                "is_sonos": True,
            }
        ]
        sonos_candidates = [
            {
                "name": "Kitchen Sonos",
                "id": "192.168.4.20",
                "type": "sonos",
                "source": "Network Sonos",
                "is_sonos": True,
            }
        ]

        main.ViperDashboard._show_discovered_speakers(fake, ha_candidates, sonos_candidates)

        text = calls[-1][1]
        self.assertIn("Sonos speakers already visible in Home Assistant", text)
        self.assertIn("Network Sonos speakers not clearly visible in Home Assistant", text)
        self.assertIn("Kitchen Sonos | sonos | 192.168.4.20 | available", text)
        self.assertIn("Check the speakers Viper should add", text)

    def test_discovered_speaker_targets_can_be_added_after_discovery(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = {"speakers": {}}
        fake.save_config = lambda: None
        fake.refresh_speaker_list = lambda: None
        fake._sync_speaker_routing_controls = lambda: None
        fake.refresh_setup_checklist = lambda: None
        fake._configured_speaker_ids = lambda: {
            str(data.get("id") or "")
            for data in fake.config.get("speakers", {}).values()
            if isinstance(data, dict) and data.get("id")
        }
        fake._unique_speaker_name = lambda base_name, spk_type: main.ViperDashboard._unique_speaker_name(fake, base_name, spk_type)

        added = main.ViperDashboard._add_discovered_speaker_targets(
            fake,
            [
                {"name": "Living Room", "id": "media_player.living_room", "type": "ha"},
                {"name": "Kitchen", "id": "192.168.4.20", "type": "sonos"},
            ],
        )

        self.assertEqual(added, 2)
        self.assertIn("Living Room (HA)", fake.config["speakers"])
        self.assertIn("Kitchen (SONOS)", fake.config["speakers"])
        self.assertTrue(fake.config["speakers"]["Living Room (HA)"]["doorbell"])

    def test_setup_dialog_includes_speaker_discovery(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")

        self.assertIn('label="Discover Available Speakers"', text)
        self.assertIn('label="Add Selected Speakers"', text)
        self.assertIn('label="Save Selected Speakers"', text)
        self.assertIn("def _start_wizard_speaker_discovery", text)
        self.assertIn("def _populate_wizard_speaker_checks", text)
        self.assertIn("def on_save_wizard_speakers", text)
        self.assertIn("new speakers start unchecked", text.lower())
        self.assertIn("def on_discover_setup_speakers", text)
        self.assertIn("_run_setup_speaker_discovery", text)
        self.assertIn("lets you choose which ones to add", text)

    def test_setup_dialog_includes_summary_and_test_everything(self):
        root = Path(__file__).resolve().parents[1]
        text = (
            (root / "main.pyw").read_text(encoding="utf-8")
            + "\n"
            + (root / "viper_ui_setup_status.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "viper_ui_setup_windows.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "viper_ui_diagnostics.py").read_text(encoding="utf-8")
        )

        self.assertIn('label="Show Setup Summary"', text)
        self.assertIn('label="Test Everything"', text)
        self.assertIn('label="Create Support Report To Email Developer"', text)
        self.assertIn("def on_show_setup_summary", text)
        self.assertIn("def on_setup_test_everything", text)
        self.assertIn("def on_create_support_report", text)

    def test_suggested_setup_page_routes_to_missing_step(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        with patch.object(main.cfg, "get_ha_settings", return_value={"ha_ip": "", "ha_token": "", "ha_port": "8123"}):
            fake.config = {}
            self.assertEqual(main.ViperDashboard.suggested_setup_page(fake), "connect")

        fake.config = {
            "ha_ip": "192.168.4.56",
            "ha_token": "token",
            "doorbell_triggers": {},
        }
        self.assertEqual(main.ViperDashboard.suggested_setup_page(fake), "doorbells")

        fake.config = {
            "ha_ip": "192.168.4.56",
            "ha_token": "token",
            "rtsp_front": "rtsp://front",
            "rtsp_back": "rtsp://back",
            "doorbell_triggers": {
                "front": {"trigger_entity_id": "binary_sensor.front", "rtsp_url": "rtsp://front"},
                "back": {"trigger_entity_id": "binary_sensor.back", "rtsp_url": "rtsp://back"},
            },
        }
        self.assertEqual(main.ViperDashboard.suggested_setup_page(fake), "speakers")

        fake.config["gemini_api_key"] = "gemini"
        fake.config["speakers"] = {
            "Kitchen": {"enabled": True, "doorbell": True, "utilities": True, "fridge": True}
        }
        self.assertEqual(main.ViperDashboard.suggested_setup_page(fake), "test")

    def test_setup_rtsp_finish_excludes_failed_candidates_from_selection(self):
        calls = []

        class TextBox:
            def __init__(self):
                self.value = ""

            def SetValue(self, value):
                self.value = value

            def GetValue(self):
                return self.value

        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        fake._trusted_rtsp_urls = set()
        fake._verified_rtsp_urls = set()
        fake.rtsp_front_txt = TextBox()
        fake.rtsp_back_txt = TextBox()
        fake.parent = type("Parent", (), {"save_config": lambda _self: calls.append("saved")})()
        fake._set_busy = lambda busy: calls.append(("busy", busy))
        fake._set_setup_status = lambda message, announce=False: calls.append(("status", message))
        fake._settings = lambda: {"rtsp_front": fake.rtsp_front_txt.GetValue(), "rtsp_back": fake.rtsp_back_txt.GetValue()}
        fake._apply_settings_to_parent = lambda settings: calls.append(("apply", settings))

        def choose(side, passed, host):
            calls.append(("choose", side, [item["rtsp_url"] for item in passed]))
            return passed[0]["rtsp_url"] if side == "front" else passed[-1]["rtsp_url"]

        fake._choose_tested_ring_mqtt_stream = choose
        fake._auto_fill_tested_streams_if_clear = lambda passed, host: False
        results = [
            {"ok": True, "rtsp_url": "rtsp://ha:8554/front_live", "stream": {"name": "front_live"}},
            {"ok": False, "rtsp_url": "rtsp://ha:8554/bad_live", "stream": {"name": "bad_live"}, "message": "bad"},
            {"ok": True, "rtsp_url": "rtsp://ha:8554/back_live", "stream": {"name": "back_live"}},
            {"ok": True, "rtsp_url": "rtsp://ha:8554/side_live", "stream": {"name": "side_live"}},
        ]

        main.HomeAssistantSetupDialog._finish_all_discovered_rtsp_tests(fake, results, "ha", [])

        choose_calls = [item for item in calls if isinstance(item, tuple) and item[0] == "choose"]
        self.assertEqual(len(choose_calls), 2)
        self.assertNotIn("rtsp://ha:8554/bad_live", choose_calls[0][2])
        self.assertIn("rtsp://ha:8554/front_live", fake._trusted_rtsp_urls)
        self.assertIn("rtsp://ha:8554/back_live", fake._verified_rtsp_urls)
        self.assertEqual(fake.rtsp_front_txt.GetValue(), "rtsp://ha:8554/front_live")
        self.assertEqual(fake.rtsp_back_txt.GetValue(), "rtsp://ha:8554/side_live")
        self.assertIn("saved", calls)

    def test_restore_main_window_focus_uses_repeated_strong_restore(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        calls = []
        fake._restore_main_window_focus_once = lambda: calls.append("restore")

        with patch.object(main.wx, "CallLater", side_effect=lambda _delay, func, *args: calls.append(("later", _delay))):
            main.ViperDashboard.restore_main_window_focus(fake)

        self.assertEqual(calls[0], "restore")
        self.assertEqual([item[1] for item in calls[1:]], [100, 300, 700])

    def test_dashboard_activation_returns_focus_to_open_setup_window(self):
        calls = []

        class Event:
            def GetActive(self):
                return True

            def Skip(self):
                calls.append("skip")

        class SetupWindow:
            _initial_focus_given = True

            def GetHandle(self):
                return 123

            def IsIconized(self):
                return False

            def Restore(self):
                calls.append("restore")

            def Show(self, value):
                calls.append(("show", value))

            def Enable(self, value):
                calls.append(("enable", value))

            def Raise(self):
                calls.append("raise")

            def force_initial_focus(self):
                calls.append("setup_focus")

        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake._setup_wizard_dialog = SetupWindow()
        fake._ha_setup_dialog = None
        fake._ha_server_assistant_dialog = None
        fake._log_setup_focus_snapshot = lambda context: calls.append(("snapshot", context))

        with patch.object(main.wx, "CallAfter", lambda func, *args, **kwargs: func(*args, **kwargs)), \
             patch.object(main.wx, "CallLater", lambda _ms, func, *args, **kwargs: func(*args, **kwargs)):
            main.ViperDashboard.on_dashboard_activate(fake, Event())

        self.assertIn("raise", calls)
        self.assertIn("setup_focus", calls)
        self.assertNotIn("skip", calls)

    def test_setup_wizard_is_top_level_and_hides_dashboard_during_setup(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8")
        setup_status_text = (root / "viper_ui_setup_status.py").read_text(encoding="utf-8")
        setup_windows_text = (root / "viper_ui_setup_windows.py").read_text(encoding="utf-8")
        self.assertIn("dlg = ViperSetupWizardDialog(None, owner=self)", setup_status_text)
        self.assertIn("def _enter_setup_window_mode", setup_windows_text)
        self.assertIn("self.Show(False)", setup_windows_text)
        self.assertIn("def _leave_setup_window_mode", setup_windows_text)

    def test_startup_restore_does_not_force_control_focus(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        calls = []

        class Ctrl:
            def __init__(self, label=""):
                self.label = label

            def SetFocusFromKbd(self):
                calls.append(("kbd", self.label))

            def SetFocus(self):
                calls.append(("focus", self.label))

            def IsShownOnScreen(self):
                return True

            def IsEnabled(self):
                return True

            def CanAcceptFocus(self):
                return True

            def CanAcceptFocusFromKeyboard(self):
                return True

            def GetLabel(self):
                return self.label

            def GetName(self):
                return self.label

        class Notebook(Ctrl):
            def __init__(self):
                super().__init__("notebook")
                self.selection = None

            def GetPageCount(self):
                return 1

            def GetPage(self, _idx):
                return fake.tab_dash

            def SetSelection(self, idx):
                self.selection = idx

        fake.tab_dash = object()
        fake.notebook = Notebook()
        fake.btn_arm = Ctrl("Disarm System")
        fake.broadcast_input = Ctrl("Broadcast")
        fake._setup_window_attrs = lambda: []
        fake._is_live_window = lambda _window: False
        fake.Show = lambda value: calls.append(("show", value))
        fake.IsIconized = lambda: False
        fake.Restore = lambda: calls.append("restore")
        fake.Raise = lambda: calls.append("raise")
        fake._nudge_windows_foreground = lambda: calls.append("nudge")

        main.ViperDashboard.restore_startup_focus(fake)

        self.assertIn(("show", True), calls)
        self.assertIn("raise", calls)
        self.assertNotIn(("kbd", "notebook"), calls)
        self.assertNotIn(("kbd", "Disarm System"), calls)

    def test_tray_restore_uses_dashboard_focus_restore_when_available(self):
        calls = []

        class Frame:
            def restore_from_tray_focus(self):
                calls.append("tray_restore")

        fake = main.ViperTaskBarIcon.__new__(main.ViperTaskBarIcon)
        fake.frame = Frame()
        main.ViperTaskBarIcon._restore_frame(fake)
        self.assertEqual(calls, ["tray_restore"])

    def test_tray_restore_fallback_does_not_crash_without_dashboard_helper(self):
        calls = []

        class Frame:
            def Show(self, value):
                calls.append(("show", value))

            def IsIconized(self):
                return False

            def Restore(self):
                calls.append("restore")

            def SetFocus(self):
                calls.append("focus")

            def Raise(self):
                calls.append("raise")

            def RequestUserAttention(self, _level):
                calls.append("attention")

            def GetHandle(self):
                return 0

        fake = main.ViperTaskBarIcon.__new__(main.ViperTaskBarIcon)
        fake.frame = Frame()
        main.ViperTaskBarIcon._restore_frame(fake)
        self.assertIn("focus", calls)
        self.assertIn("raise", calls)

    def test_tray_restore_prefers_tab_control(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)

        class Ctrl:
            def __init__(self, label):
                self.label = label

            def SetFocus(self):
                pass

            def IsShownOnScreen(self):
                return True

            def IsEnabled(self):
                return True

            def CanAcceptFocus(self):
                return True

            def CanAcceptFocusFromKeyboard(self):
                return True

        class Notebook(Ctrl):
            def __init__(self):
                super().__init__("notebook")

            def GetSelection(self):
                return 0

            def GetPage(self, _idx):
                return fake.tab_doorbell

        fake.tab_doorbell = object()
        fake.notebook = Notebook()
        fake.btn_doorbell_setup = Ctrl("doorbell setup")
        fake.btn_analyze_front_video = Ctrl("analyze front")

        target = main.ViperDashboard._preferred_focus_after_tray_restore(fake)

        self.assertIs(target, fake.notebook)

    def test_tab_change_does_not_force_focus(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        calls = []

        class Ctrl:
            def __init__(self, label):
                self.label = label

            def SetFocusFromKbd(self):
                calls.append(("kbd", self.label))

            def SetFocus(self):
                calls.append(("focus", self.label))

            def IsShownOnScreen(self):
                return True

            def IsEnabled(self):
                return True

            def CanAcceptFocus(self):
                return True

            def CanAcceptFocusFromKeyboard(self):
                return True

            def GetLabel(self):
                return self.label

            def GetName(self):
                return self.label

        class Notebook(Ctrl):
            def __init__(self, page):
                super().__init__("notebook")
                self.page = page

            def GetSelection(self):
                return 0

            def GetPage(self, _idx):
                return self.page

        class Event:
            def __init__(self, notebook):
                self.notebook = notebook
                self.skipped = False

            def GetEventObject(self):
                return self.notebook

            def Skip(self):
                self.skipped = True

        fake.tab_doorbell = object()
        fake.tab_setup = object()
        fake.btn_doorbell_setup = Ctrl("old doorbell button")
        fake.btn_setup_wizard = Ctrl("new setup button")
        fake.notebook = Notebook(fake.tab_setup)

        event = Event(fake.notebook)
        with patch.object(main.wx, "CallAfter", lambda func, *args, **kwargs: func(*args, **kwargs)), \
             patch.object(main.wx, "CallLater", lambda _ms, func, *args, **kwargs: func(*args, **kwargs)):
            main.ViperDashboard.on_notebook_page_changed(fake, event)

        self.assertTrue(event.skipped)
        self.assertNotIn(("kbd", "notebook"), calls)
        self.assertNotIn(("kbd", "new setup button"), calls)
        self.assertNotIn(("kbd", "old doorbell button"), calls)

    def test_focus_logging_is_opt_in_and_truncated(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)

        class Control:
            def __init__(self):
                self.bound = False
                self.name = ""
                self.tooltip = ""

            def SetName(self, value):
                self.name = value

            def SetToolTip(self, value):
                self.tooltip = value

            def Bind(self, *_args):
                self.bound = True

        control = Control()
        with patch.object(main.os, "getenv", return_value=""):
            main.ViperDashboard._describe_control(fake, control, "Accessible description")
        self.assertFalse(control.bound)

        control = Control()
        with patch.object(main.os, "getenv", return_value="1"):
            main.ViperDashboard._describe_control(fake, control, "Accessible description")
        self.assertTrue(control.bound)

        long_text = "x" * 300
        shortened = main.ViperDashboard._truncate_focus_log_text(fake, long_text, limit=20)
        self.assertEqual(shortened, "x" * 20 + "...[truncated]")

    def test_desktop_keeps_real_tabs_without_startup_focus_spam(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8")
        self.assertIn("self.notebook = wx.Notebook(self.panel)", main_text)
        self.assertIn("self.audio_notebook = wx.Notebook(self.tab_audio_shell)", main_text)
        self.assertIn("self.devices_notebook = wx.Notebook(self.tab_devices_shell)", main_text)
        self.assertIn("self.diagnostics_notebook = wx.Notebook(self.tab_diagnostics_shell)", main_text)
        self.assertIn('self.diagnostics_notebook.AddPage(self.tab_recent_events, "Recent Events")', main_text)
        self.assertIn('self._setup_tab_once("recent_events", self.setup_recent_events_tab, page)', main_text)
        self.assertNotIn("self.notebook = wx.Simplebook(self.panel)", main_text)
        self.assertNotIn("wx.CallAfter(self.restore_startup_focus)", main_text)
        self.assertNotIn("wx.CallLater(150, self.restore_startup_focus)", main_text)
        self.assertNotIn("class StartupStatusFrame", main_text)
        startup_block = main_text.split('if __name__ == "__main__":', 1)[1]
        self.assertNotIn("StartupStatusFrame()", startup_block)
        self.assertNotIn("startup_frame.Show", startup_block)
        self.assertNotIn("dash_app.Raise()", startup_block)
        self.assertIn("dash_app = ViperDashboard()", startup_block)

    def test_recent_events_text_combines_runtime_and_recovery_events(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.ha_listener = type("Listener", (), {"status": lambda _self: {"connected": True}})()
        import viper_ui_diagnostics

        with patch.object(viper_ui_diagnostics, "recent_events", return_value=[]), \
             patch.object(viper_ui_diagnostics, "format_recent_events", return_value=["Recent Viper events:", "now: hvac: refreshed"]), \
             patch.object(viper_ui_diagnostics.viper_health, "recent_health_events", return_value=[
                 {"timestamp": "2026-06-26T10:00:00+00:00", "event_type": "smartthings_reload_skipped", "status": "cooldown", "message": "Skipped reload."}
             ]):
            text = main.ViperDashboard._build_recent_events_text(fake)

        self.assertIn("Health History", text)
        self.assertIn("HA listener: connected.", text)
        self.assertIn("Recent Events", text)
        self.assertIn("now: hvac: refreshed", text)
        self.assertIn("Recent Home Assistant recovery events:", text)
        self.assertIn("Skipped reload.", text)

    def test_health_history_summarizes_last_key_events(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.ha_listener = type(
            "Listener",
            (),
            {
                "status": lambda _self: {
                    "connected": True,
                    "last_connected_at": 1782477600,
                    "last_reconnect_at": 1782477000,
                    "reconnect_count": 2,
                    "last_successful_poll_at": 1782477660,
                    "last_event_entity": "binary_sensor.front_door_ding",
                    "last_event_old_state": "off",
                    "last_event_new_state": "on",
                    "last_routed_action": {"type": "doorbell", "side": "front"},
                    "last_smartthings_reload_at": 1782477100,
                    "last_smartthings_reload_result": "reloaded",
                    "repeated_smartthings_reloads_24h": 1,
                }
            },
        )()
        runtime_events = [
            {"time": "2026-06-26T10:02:00", "kind": "hvac", "message": "Heat pump status refreshed."},
            {"time": "2026-06-26T10:01:00", "kind": "doorbell", "message": "Front doorbell event routed from Home Assistant."},
            {"time": "2026-06-26T10:00:00", "kind": "broadcast", "message": "Manual intercom broadcast sent."},
        ]
        health_events = [
            {"timestamp": "2026-06-26T09:55:00+00:00", "event_type": "smartthings_reload", "status": "ok", "message": "Reloaded."}
        ]

        import viper_ui_diagnostics

        with patch.object(viper_ui_diagnostics, "recent_events", return_value=runtime_events), \
             patch.object(viper_ui_diagnostics.viper_health, "recent_health_events", return_value=health_events):
            text = "\n".join(main.ViperDashboard._build_health_history_lines(fake))

        self.assertIn("HA listener: connected.", text)
        self.assertIn("Reconnect count: 2.", text)
        self.assertIn("Last HA event: binary_sensor.front_door_ding; off -> on.", text)
        self.assertIn("Last routed action: doorbell.", text)
        self.assertIn("Last doorbell action: 2026-06-26T10:01:00: Front doorbell event routed from Home Assistant.", text)
        self.assertIn("Last HVAC action: 2026-06-26T10:02:00: Heat pump status refreshed.", text)
        self.assertIn("Last broadcast: 2026-06-26T10:00:00: Manual intercom broadcast sent.", text)
        self.assertIn("SmartThings reloads in 24 hours: 1.", text)
        self.assertIn("Last SmartThings recovery journal: 2026-06-26T09:55:00+00:00: smartthings_reload ok: Reloaded.", text)

    def test_startup_health_event_includes_first_issue(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake._startup_health_checked = False
        fake.notified = []
        fake.notify = lambda message, priority=10, speak=False: fake.notified.append(message)
        fake.refresh_system_health_display = lambda: None
        fake._current_diagnostics = lambda check_ha=False: {
            "critical_workflows": {
                "overall": "SUSPICIOUS",
                "items": [
                    {"name": "HA API", "status": "SUSPICIOUS", "message": "Not checked in this quick summary."}
                ],
            }
        }
        recorded = []

        with patch.object(main, "record_event", side_effect=lambda kind, message, **details: recorded.append((kind, message))), \
             patch.object(main.wx, "CallAfter", lambda func, *args, **kwargs: func(*args, **kwargs)):
            main.ViperDashboard.run_startup_health_self_test(fake)

        self.assertIn("HA API: Not checked in this quick summary.", fake.notified[0])
        self.assertEqual(recorded[-1][0], "startup health")
        self.assertIn("HA API: Not checked in this quick summary.", recorded[-1][1])

    def test_startup_api_checks_skip_gemini_and_do_not_send_pushes(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({
            "ha_ip": "homeassistant",
            "ha_port": "8123",
            "ha_token": "token",
            "pushover_enabled": True,
            "pushover_user_key": "user",
            "pushover_api_token": "push-token",
            "speakers": {"Office": {"enabled": True, "doorbell": True, "utilities": True, "fridge": False}},
        })
        fake.ha_listener = type("Listener", (), {"status": lambda _self: {"critical_health_status": "ok", "critical_health_message": "Door stream healthy."}})()
        fake.refresh_system_health_display = lambda: None
        recorded = []

        with patch.object(viper_ui_dashboard.discovery, "test_ha_connection", return_value={"ok": True, "entity_count": 123}) as ha_test, \
             patch.object(main.audio, "_send_text_pushover", side_effect=AssertionError("startup must not send pushover")), \
             patch.object(main.vision, "get_gemini_client", side_effect=AssertionError("startup must not call Gemini")), \
             patch.object(viper_ui_dashboard, "record_event", side_effect=lambda kind, message, **details: recorded.append((kind, message))), \
             patch.object(viper_ui_dashboard.wx, "CallAfter", lambda func, *args, **kwargs: func(*args, **kwargs)):
            main.ViperDashboard._run_startup_api_checks_worker(fake)

        ha_test.assert_called_once()
        status = fake.startup_api_status
        self.assertTrue(status["ok"])
        text = "\n".join(status["lines"])
        self.assertIn("HA REST API: ok. Entities visible: 123.", text)
        self.assertIn("Pushover: configured. No startup test push sent.", text)
        self.assertIn("Gemini: skipped to avoid billable startup checks.", text)
        self.assertEqual(recorded[-1], ("startup api", "Startup API checks finished: ok."))

    def test_remote_flask_secret_does_not_use_hardcoded_default(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8")
        self.assertIn("app.secret_key = _get_flask_secret_key()", main_text)
        self.assertIn('os.getenv("VIPER_SECRET_KEY")', main_text)
        self.assertIn("secrets.token_hex(32)", main_text)
        self.assertNotIn('app.secret_key = os.getenv("VIPER_SECRET_KEY", "viper_vision_secure_key")', main_text)

    def test_broadcast_mode_aliases_keep_chime_only_from_speaking(self):
        config = {
            "broadcast_channels": {
                "default": {"mode": "speak", "chime": ""},
                "fridge_open": {"mode": "Chime only", "chime": "ding.mp3"},
            }
        }
        settings = main._resolve_channel_settings("fridge_open", config)
        self.assertEqual(main._normalize_broadcast_mode(settings["mode"]), "chime")

    def _setup_broadcast_dashboard(self, channels=None):
        main.is_shutting_down.clear()
        fake = FakeDashboard()
        fake.config["speakers"] = {
            "Kitchen": {
                "id": "media_player.kitchen",
                "type": "ha",
                "enabled": True,
                "doorbell": False,
                "utilities": False,
                "fridge": True,
            }
        }
        fake.config["broadcast_channels"] = channels or {
            "default": {"mode": "speak", "chime": ""},
            "fridge_open": {"mode": "chime", "chime": "fridge-open.mp3"},
            "fridge_closed": {"mode": "chime", "chime": "fridge-closed.mp3"},
            "freezer_open": {"mode": "chime", "chime": "freezer-open.mp3"},
            "freezer_closed": {"mode": "chime", "chime": "freezer-closed.mp3"},
        }
        fake.notifications = []
        fake.notify = lambda *args, **kwargs: fake.notifications.append((args, kwargs))
        main.dash_app = fake
        return fake

    def _immediate_future_submit(self, func, *args):
        func(*args)
        return object()

    def _future_submit(self, func, *args):
        future = Future()
        try:
            future.set_result(func(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future

    def test_broadcast_fridge_chime_channel_never_calls_tts(self):
        self._setup_broadcast_dashboard()
        calls = []

        with main.app.test_request_context("/remote/broadcast", method="POST", headers={"Accept": "application/json"}):
            with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
                 patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
                 patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
                response, status = main._broadcast_message("The fridge door is open.", channel="fridge_open")

        self.assertEqual(status, 200)
        self.assertEqual(calls, [("chime", ("fridge-open.mp3", "fridge_open"))])

    def test_dispatch_broadcast_fridge_chime_channel_never_calls_tts(self):
        self._setup_broadcast_dashboard()
        calls = []

        with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
             patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
             patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
            result = main._dispatch_broadcast_message("The refrigerator door is open.", channel="fridge_open")

        self.assertTrue(result["ok"])
        self.assertEqual(result["path"], "chime")
        self.assertEqual(result["resolved_channel"], "fridge_open")
        self.assertEqual(result["target_count"], 1)
        self.assertEqual(calls, [("chime", ("fridge-open.mp3", "fridge_open"))])

    def test_dispatch_broadcast_reports_failed_chime_queue(self):
        self._setup_broadcast_dashboard()

        with patch.object(main.audio, "play_broadcast_chime", return_value={"ok": False, "reason": "missing_chime", "target_count": 0}), \
             patch.object(main.audio, "play_notification") as tts, \
             patch.object(main, "safe_submit", side_effect=self._future_submit):
            result = main._dispatch_broadcast_message("The refrigerator door is open.", channel="fridge_open")

        self.assertFalse(result["ok"])
        self.assertEqual(result["path"], "chime_failed")
        self.assertEqual(result["reason"], "missing_chime")
        self.assertEqual(result["status_code"], 409)
        tts.assert_not_called()

    def test_broadcast_chime_reports_no_enabled_fridge_targets(self):
        fake = self._setup_broadcast_dashboard()
        fake.config["speakers"]["Kitchen"]["enabled"] = False
        calls = []

        with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
             patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
             patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
            result = main._dispatch_broadcast_message("The refrigerator door is open.", channel="fridge_open")

        self.assertFalse(result["ok"])
        self.assertEqual(result["path"], "no_chime_targets")
        self.assertEqual(result["status_code"], 409)
        self.assertEqual(result["target_count"], 0)
        self.assertEqual(calls, [])

    def test_broadcast_push_still_sends_pushover_for_chime_channel(self):
        self._setup_broadcast_dashboard()
        calls = []

        with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
             patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
             patch.object(main.audio, "_send_text_pushover", side_effect=lambda *args: calls.append(("push", args))), \
             patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
            result = main._dispatch_broadcast_message("The refrigerator door is open.", push=True, channel="fridge_open")

        self.assertTrue(result["ok"])
        self.assertEqual(result["path"], "chime")
        self.assertEqual(
            calls,
            [
                ("chime", ("fridge-open.mp3", "fridge_open")),
                ("push", ("Home Alert", "The refrigerator door is open.")),
            ],
        )

    def test_global_mute_broadcast_logs_without_audio(self):
        fake = self._setup_broadcast_dashboard()
        fake.config["global_mute"] = True
        calls = []

        with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
             patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
             patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
            result = main._dispatch_broadcast_message("Test mute", channel="manual")

        self.assertTrue(result["ok"])
        self.assertEqual(result["path"], "muted")
        self.assertEqual(calls, [])
        self.assertIn("Global mute is on", fake.notifications[0][0][0])

    def test_global_mute_remote_button_is_present(self):
        template = Path("templates/remote.html").read_text(encoding="utf-8")
        self.assertIn("web_toggle_global_mute", template)
        self.assertIn("Turn On Global Mute", template)
        self.assertIn("Turn Off Global Mute", template)

    def test_viper_control_api_exposes_exact_state_for_matter_bridge(self):
        fake = FakeDashboard()
        fake.is_armed = True
        fake.config["global_mute"] = False
        fake.config["speakers"] = {
            "entry way speaker": {"id": "media_player.entry", "type": "ha", "enabled": True},
            "office sonos": {"id": "192.168.4.34", "type": "sonos", "enabled": False},
        }
        main.dash_app = fake

        with main.app.test_client() as client:
            response = client.get("/api/control/state")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ready"])
        self.assertTrue(data["armed"])
        self.assertFalse(data["global_mute"])
        self.assertTrue(data["speakers"]["entry way speaker"]["enabled"])
        self.assertFalse(data["speakers"]["office sonos"]["enabled"])

    def test_viper_control_api_sets_armed_without_toggling(self):
        fake = FakeDashboard()
        fake.is_armed = True
        fake.btn_arm = mock.Mock()
        fake.notifications = []
        fake.notify = lambda *args, **kwargs: fake.notifications.append((args, kwargs))
        main.dash_app = fake

        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            with main.app.test_client() as client:
                first = client.post("/api/control/armed", json={"state": False})
                second = client.post("/api/control/armed", json={"state": False})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertFalse(fake.is_armed)
        self.assertFalse(fake.config["is_armed"])
        self.assertTrue(fake.saved)
        fake.btn_arm.SetLabel.assert_called_with("Arm System")

    def test_viper_control_api_sets_global_mute_and_speaker_enabled(self):
        fake = FakeDashboard()
        fake.config["speakers"] = {
            "entry way speaker": {"id": "media_player.entry", "type": "ha", "enabled": True},
        }
        mute_calls = []
        fake.set_global_mute = lambda muted, source="api": (mute_calls.append((muted, source)), fake.config.__setitem__("global_mute", bool(muted)))
        fake.refresh_speaker_list = mock.Mock()
        fake.notify = lambda *args, **kwargs: None
        main.dash_app = fake

        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            with main.app.test_client() as client:
                mute_response = client.post("/api/control/global_mute", json={"state": True})
                speaker_response = client.post("/api/control/speakers/entry%20way%20speaker/enabled", json={"state": False})

        self.assertEqual(mute_response.status_code, 200)
        self.assertEqual(speaker_response.status_code, 200)
        self.assertEqual(mute_calls, [(True, "api")])
        self.assertTrue(fake.config["global_mute"])
        self.assertFalse(fake.config["speakers"]["entry way speaker"]["enabled"])
        fake.refresh_speaker_list.assert_called_once()

    def test_viper_control_api_sets_ice_maker_through_viper_handlers(self):
        fake = FakeDashboard()
        calls = []
        fake._configured_ice_maker_entities = lambda: {
            "switch": "switch.refrigerator_cubed_ice",
            "keep_on": "input_boolean.keep_ice_maker_on",
            "auto_refill": "input_boolean.ice_maker_auto_refill_running",
            "counter": "counter.ice_usage_counter",
        }
        fake._call_ha_service = lambda service, entity_id: calls.append((service, entity_id)) or True
        fake._set_ice_maker_switch_with_confirmation = lambda entities, expected: calls.append(("switch", expected)) or True
        fake._reset_ice_maker_counter = lambda entities: calls.append(("counter/reset", entities["counter"])) or True
        fake.refresh_ice_maker_status = mock.Mock()
        fake.notify = mock.Mock()
        fake.get_ice_maker_status = lambda timeout=2: {
            "is_on": any(call == ("switch", "on") for call in calls),
            "switch_state": "on" if any(call == ("switch", "on") for call in calls) else "off",
            "switch_entity": "switch.refrigerator_cubed_ice",
            "keep_on_state": "on" if any(call == ("switch", "on") for call in calls) else "off",
            "counter_text": "0",
        }
        main.dash_app = fake

        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            with main.app.test_client() as client:
                on_response = client.post("/api/control/ice_maker/enabled", json={"state": True})
                calls.clear()
                fake.get_ice_maker_status = lambda timeout=2: {
                    "is_on": False,
                    "switch_state": "off",
                    "switch_entity": "switch.refrigerator_cubed_ice",
                    "keep_on_state": "off",
                    "counter_text": "0",
                }
                off_response = client.post("/api/control/ice_maker/enabled", json={"state": False})

        self.assertEqual(on_response.status_code, 200)
        self.assertEqual(off_response.status_code, 200)
        self.assertIn(("switch", "off"), calls)
        fake.refresh_ice_maker_status.assert_called()
        self.assertTrue(on_response.get_json()["state"]["ice_maker"]["enabled"])
        self.assertFalse(off_response.get_json()["state"]["ice_maker"]["enabled"])

    def test_viper_control_api_reports_ice_maker_confirmation_failure(self):
        fake = FakeDashboard()
        fake._configured_ice_maker_entities = lambda: {
            "switch": "switch.refrigerator_cubed_ice",
            "keep_on": "input_boolean.keep_ice_maker_on",
            "auto_refill": "input_boolean.ice_maker_auto_refill_running",
            "counter": "counter.ice_usage_counter",
        }
        fake._call_ha_service = lambda service, entity_id: True
        fake._set_ice_maker_switch_with_confirmation = lambda entities, expected: False
        fake._reset_ice_maker_counter = lambda entities: True
        fake.refresh_ice_maker_status = mock.Mock()
        fake.notify = mock.Mock()
        fake.get_ice_maker_status = lambda timeout=2: {
            "is_on": True,
            "switch_state": "on",
            "switch_entity": "switch.refrigerator_cubed_ice",
            "keep_on_state": "on",
            "counter_text": "0",
        }
        main.dash_app = fake

        with patch.object(main.wx, "CallAfter", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)):
            with main.app.test_client() as client:
                on_response = client.post("/api/control/ice_maker/enabled", json={"state": True})

        self.assertEqual(on_response.status_code, 502)
        self.assertFalse(on_response.get_json()["ok"])

    def test_matter_package_generates_exact_state_switches_for_voice_assistants(self):
        config = cfg.validate_and_normalize_config({
            "viper_host": "192.168.4.56",
            "flask_port": 5050,
            "speakers": {
                "Entry way speaker": {"id": "media_player.entry", "type": "ha", "enabled": True},
                "Office Sonos": {"id": "192.168.4.34", "type": "sonos", "enabled": False},
            },
        })

        package_text = viper_matter.generate_matter_controls_package(config)

        self.assertIn("rest_command:", package_text)
        self.assertIn("viper_set_armed_on:", package_text)
        self.assertIn("viper_set_armed_off:", package_text)
        self.assertIn("http://192.168.4.56:5050/api/control/armed", package_text)
        self.assertIn("viper_set_global_mute_on:", package_text)
        self.assertIn("viper_set_ice_maker_on:", package_text)
        self.assertIn("viper_set_ice_maker_off:", package_text)
        ice_commands = package_text.split("  viper_set_ice_maker_on:", 1)[1].split("  viper_entryway_speaker_enabled_on:", 1)[0]
        self.assertEqual(ice_commands.count("timeout: 30"), 2)
        self.assertIn("viper_entryway_speaker_enabled_on:", package_text)
        self.assertIn("viper_office_sonos_speaker_enabled_on:", package_text)
        self.assertIn("/api/control/ice_maker/enabled", package_text)
        self.assertIn("/api/control/speakers/Entry%20way%20speaker/enabled", package_text)
        self.assertIn('name: "Viper Armed"', package_text)
        self.assertIn('name: "Viper Global Mute"', package_text)
        self.assertIn('name: "Viper Ice Maker"', package_text)
        self.assertIn('name: "Viper Entryway Speaker"', package_text)
        self.assertIn('name: "Viper Office Sonos"', package_text)
        self.assertIn("state_attr('sensor.viper_control_state', 'armed')", package_text)
        self.assertIn("state_attr('sensor.viper_control_state', 'ice_maker')", package_text)
        self.assertIn("state_attr('sensor.viper_control_state', 'speakers')", package_text)
        self.assertIn('payload: \'{"state": true}\'', package_text)
        self.assertIn('payload: \'{"state": false}\'', package_text)
        self.assertIn("service: rest_command.viper_set_ice_maker_on", package_text)
        self.assertIn("service: rest_command.viper_set_ice_maker_off", package_text)
        self.assertIn("service: homeassistant.update_entity", package_text)
        self.assertIn("entity_id: sensor.viper_control_state", package_text)
        self.assertNotIn("tojson", package_text)

    def test_matter_package_can_target_viper_core_addon(self):
        package_text = viper_matter.generate_matter_controls_package({
            "viper_core_url": "http://local-viper-core:8099",
            "speakers": {"Office Sonos": {"id": "192.168.4.34", "type": "sonos", "enabled": True}},
        })

        self.assertIn("http://local-viper-core:8099/api/control/armed", package_text)
        self.assertIn("http://local-viper-core:8099/api/control/speakers/Office%20Sonos/enabled", package_text)
        self.assertNotIn(":5050/api/control", package_text)

    def test_config_preserves_viper_core_control_target(self):
        normalized = cfg.validate_and_normalize_config({
            "viper_core_url": "http://local-viper-core:8099/",
            "use_viper_core": True,
        })

        self.assertEqual(normalized["viper_core_url"], "http://local-viper-core:8099")
        self.assertTrue(normalized["use_viper_core"])

    def test_matter_control_health_uses_viper_core_url_when_configured(self):
        response = mock.Mock(status_code=200)
        response.json.return_value = {"ready": True}
        with patch.object(viper_matter.requests, "get", return_value=response) as get:
            result = viper_matter.check_viper_control_api({"viper_core_url": "http://local-viper-core:8099"})

        self.assertTrue(result["ok"])
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], "http://local-viper-core:8099/api/control/state")

    def test_matter_entity_ids_match_generated_template_switches(self):
        config = cfg.validate_and_normalize_config({
            "speakers": {
                "Entry way speaker": {"id": "media_player.entry", "type": "ha", "enabled": True},
            },
        })

        entity_ids = viper_matter.matter_entity_ids(config)

        self.assertEqual(entity_ids[:6], [
            "switch.viper_armed",
            "switch.viper_global_mute",
            "switch.viper_ice_maker",
            "switch.viper_front_door_agent",
            "switch.viper_back_door_agent",
            "switch.viper_entryway_speaker",
        ])
        self.assertIn("climate.office_heat_pump_alexa", entity_ids)
        self.assertIn("climate.master_bedroom_heat_pump_alexa", entity_ids)
        self.assertIn("script.office_boost", entity_ids)
        self.assertIn("script.living_room_boost", entity_ids)
        self.assertIn("script.kitchen_boost", entity_ids)
        self.assertIn("script.jamies_room_boost", entity_ids)
        self.assertIn("script.master_bedroom_boost", entity_ids)

    def test_matter_entity_ids_include_configured_fans(self):
        config = cfg.validate_and_normalize_config({
            "matter_fan_entities": ["fan.living_room_ceiling_fan", "light.not_a_fan", "fan.living_room_ceiling_fan"],
        })

        self.assertIn("fan.living_room_ceiling_fan", viper_matter.matter_entity_ids(config))
        self.assertNotIn("light.not_a_fan", viper_matter.matter_entity_ids(config))
        self.assertEqual(viper_matter.matter_entity_domains(config), ["climate", "fan", "script", "switch"])

    def test_matter_package_keeps_stable_home_assistant_unique_ids(self):
        config = cfg.validate_and_normalize_config({
            "speakers": {
                "Entry way speaker": {"id": "media_player.entry", "type": "ha", "enabled": True},
            },
        })

        package_text = viper_matter.generate_matter_controls_package(config)

        self.assertIn("unique_id: viper_control_state", package_text)
        self.assertIn('unique_id: "viper_armed"', package_text)
        self.assertIn('unique_id: "viper_global_mute"', package_text)
        self.assertIn('unique_id: "viper_ice_maker"', package_text)
        self.assertIn('unique_id: "viper_front_door_agent"', package_text)
        self.assertIn('unique_id: "viper_back_door_agent"', package_text)
        self.assertIn('payload: \'{"front_door_agent_enabled": true}\'', package_text)
        self.assertIn('payload: \'{"back_door_agent_enabled": false}\'', package_text)
        self.assertIn("      - agent_controls", package_text)
        self.assertIn('unique_id: "viper_entryway_speaker_enabled"', package_text)
        self.assertNotIn('unique_id: "switch_viper_entryway_speaker"', package_text)

    def test_matter_entity_id_for_sonos_matches_home_assistant_friendly_name(self):
        config = cfg.validate_and_normalize_config({
            "speakers": {
                "Office Sonos": {"id": "192.168.4.34", "type": "sonos", "enabled": True},
            },
        })

        self.assertIn("switch.viper_office_sonos", viper_matter.matter_entity_ids(config))
        self.assertNotIn("switch.viper_office_sonos_speaker", viper_matter.matter_entity_ids(config))

    def test_matter_health_uses_device_name_from_current_matterbridge_api(self):
        responses = {
            "/api/settings": {"matterbridgeInformation": {}},
            "/api/plugins": [],
            "/api/devices": [{"deviceName": "Office Powerful", "reachable": True}],
            "/api/matter": {},
        }
        with patch.object(viper_matter, "_matterbridge_call", side_effect=lambda _url, path, *_args, **_kwargs: responses[path]):
            report = viper_matter._matterbridge_health({"ha_ip": "192.168.4.36", "ha_token": "token"})

        self.assertEqual(report["devices"][0]["name"], "Office Powerful")

    def test_matter_health_detects_duplicate_suffix_entities(self):
        config = cfg.validate_and_normalize_config({
            "ha_ip": "192.168.4.49",
            "ha_token": "token",
            "speakers": {
                "Office": {"id": "media_player.office", "type": "ha", "enabled": True},
            },
        })
        states = [
            {"entity_id": "sensor.viper_control_state", "state": "True"},
            {"entity_id": "switch.viper_armed", "state": "on"},
            {"entity_id": "switch.viper_global_mute", "state": "off"},
            {"entity_id": "switch.viper_office_speaker", "state": "unavailable"},
            {"entity_id": "switch.viper_office_speaker_2", "state": "on"},
        ]

        with patch.object(viper_matter.discovery, "get_ha_states", return_value={"ok": True, "states": states}), \
             patch.object(viper_matter, "check_viper_control_api", return_value={"ok": True, "message": "ok"}), \
             patch.object(viper_matter, "check_samba_access", return_value={"ok": True, "message": "ok"}), \
             patch.object(viper_matter, "check_ssh_config_access", return_value={"ok": True, "message": "ok"}), \
             patch.object(viper_matter, "_matterbridge_health", return_value={"reachable": True, "plugin_loaded": True, "device_count": 3, "restart_required": False, "alexa_fabric": True}):
            report = viper_matter.matter_health_report(config)

        self.assertFalse(report["ok"])
        self.assertEqual(report["ha"]["duplicates"][0]["entity_id"], "switch.viper_office_speaker_2")
        self.assertTrue(any("duplicate Viper Matter entities" in issue for issue in report["issues"]))

    def test_setup_tab_has_alexa_google_switch_setup_button(self):
        setup_status_text = Path("viper_ui_setup_status.py").read_text(encoding="utf-8")
        self.assertIn("Set Up Alexa And Google Controls", setup_status_text)
        self.assertIn("Add Alexa Ceiling Fan", setup_status_text)
        self.assertIn("on_setup_matter_switches", setup_status_text)

    def test_diagnostics_tab_has_matter_health_and_repair_buttons(self):
        text = Path("viper_ui_diagnostics.py").read_text(encoding="utf-8")
        self.assertIn("Check Matter And Alexa", text)
        self.assertIn("Repair Matter And Alexa", text)
        self.assertIn("matter_health_report", text)
        self.assertIn("repair_matter_stack", text)

    def test_matter_setup_prefers_ssh_package_install_over_samba(self):
        config = cfg.validate_and_normalize_config({
            "ha_ip": "192.168.4.49",
            "ha_token": "token",
            "speakers": {
                "Office": {"id": "media_player.office", "type": "ha", "enabled": True},
            },
        })

        with patch.object(viper_matter, "ensure_samba_addon", return_value={"ok": True, "message": "Samba installed."}), \
             patch.object(viper_matter, "ensure_matterbridge_addon", return_value={"ok": True, "message": "Matterbridge installed."}), \
             patch.object(viper_matter, "install_matter_package_via_samba", return_value={"ok": False, "message": "Samba credentials rejected."}) as samba_install, \
             patch.object(viper_matter, "install_matter_package_via_ssh", return_value={"ok": True, "method": "ssh", "message": "Installed over SSH."}) as ssh_install, \
             patch.object(viper_matter, "check_viper_control_api", return_value={"ok": True, "message": "API ok."}), \
             patch.object(viper_matter, "check_ha_matter_entities", return_value={"ok": True, "message": "HA ok.", "missing": []}), \
             patch.object(viper_matter, "configure_matterbridge_hass", return_value={"ok": True, "message": "Matterbridge ok."}):
            report = viper_matter.setup_status_report(config)

        ssh_install.assert_called_once()
        samba_install.assert_not_called()
        self.assertTrue(report["install"]["ok"])
        self.assertEqual(report["install"]["method"], "ssh")
        self.assertIn("Installed over SSH", report["install"]["message"])

    def test_matter_setup_report_uses_configured_ha_host_and_no_hardcoded_pairing_code(self):
        config = cfg.validate_and_normalize_config({
            "ha_ip": "10.0.0.25",
            "ha_port": "8123",
            "ha_token": "token",
            "speakers": {
                "Kitchen": {"id": "media_player.kitchen", "type": "ha", "enabled": True},
            },
        })
        report = {
            "api": {"ok": True, "message": "ok"},
            "samba_install": {"ok": True, "message": "ok"},
            "install": {"ok": True, "message": "ok"},
            "ha": {"ok": True, "message": "ok", "missing": []},
            "matterbridge_install": {"ok": False, "message": "Matterbridge add-on unavailable."},
            "matterbridge": {"ok": False, "message": "Matterbridge is not reachable."},
            "entity_ids": viper_matter.matter_entity_ids(config),
            "matterbridge_url": "http://10.0.0.25:8283",
        }

        text = viper_matter.format_setup_report(report)

        self.assertIn("http://10.0.0.25:8283", text)
        self.assertIn("ws://10.0.0.25:8123", text)
        self.assertIn("switch.viper_kitchen_speaker", text)
        self.assertIn("pairing code is unique", text)
        self.assertNotIn("192.168.4.49", text)
        self.assertNotIn("16213156459", text)
        self.assertNotIn("Y.K90SO", text)

    def test_matterbridge_addon_already_installed_is_started(self):
        calls = []
        config = cfg.validate_and_normalize_config({"ha_ip": "10.0.0.25", "ha_token": "token"})

        def fake_hassio(settings, method, path, **kwargs):
            calls.append((method, path))
            if path == "/supervisor/info":
                return {"data": {}}
            if path == "/addons":
                return {"data": {"addons": [{"slug": "246dd49f_matterbridge", "name": "Matterbridge"}]}}
            if path == "/addons/246dd49f_matterbridge/info":
                return {"data": {"state": "started"}}
            return {"data": {}}

        with patch.object(viper_matter, "_hassio_request", side_effect=fake_hassio):
            result = viper_matter.ensure_matterbridge_addon(config)

        self.assertTrue(result["ok"])
        self.assertEqual(result["slug"], "246dd49f_matterbridge")
        self.assertIn(("GET", "/supervisor/info"), calls)

    def test_matterbridge_addon_fresh_install_adds_repo_installs_and_starts(self):
        calls = []
        config = cfg.validate_and_normalize_config({"ha_ip": "10.0.0.25", "ha_token": "token"})

        def fake_hassio(settings, method, path, **kwargs):
            calls.append((method, path, kwargs.get("payload")))
            if path == "/supervisor/info":
                return {"data": {}}
            if path == "/addons":
                return {"data": {"addons": []}}
            if path == "/store/addons":
                return {"data": {"addons": [{"slug": "246dd49f_matterbridge", "name": "Matterbridge", "installed": False}]}}
            if path == "/addons/246dd49f_matterbridge/info":
                return {"data": {"state": "started"}}
            return {"data": {}}

        with patch.object(viper_matter, "_hassio_request", side_effect=fake_hassio):
            result = viper_matter.ensure_matterbridge_addon(config)

        self.assertTrue(result["ok"])
        self.assertIn(("POST", "/store/repositories", {"repository": viper_matter.MATTERBRIDGE_REPOSITORY_URL}), calls)
        self.assertIn(("POST", "/store/addons/246dd49f_matterbridge/install", {"background": False}), calls)

    def test_samba_addon_fresh_install_installs_core_samba(self):
        calls = []
        config = cfg.validate_and_normalize_config({"ha_ip": "10.0.0.25", "ha_token": "token"})

        def fake_hassio(settings, method, path, **kwargs):
            calls.append((method, path, kwargs.get("payload")))
            if path == "/supervisor/info":
                return {"data": {}}
            if path == "/addons":
                return {"data": {"addons": []}}
            if path == "/store/addons":
                return {"data": {"addons": [{"slug": "core_samba", "name": "Samba share", "installed": False}]}}
            if path == "/addons/core_samba/info":
                return {"data": {"state": "started"}}
            return {"data": {}}

        with patch.object(viper_matter, "_hassio_request", side_effect=fake_hassio):
            result = viper_matter.ensure_samba_addon(config)

        self.assertTrue(result["ok"])
        self.assertIn(("POST", "/store/addons/core_samba/install", {"background": False}), calls)

    def test_samba_addon_supervisor_blocked_reports_manual_steps(self):
        config = cfg.validate_and_normalize_config({"ha_ip": "10.0.0.25", "ha_token": "token"})

        with patch.object(viper_matter, "_hassio_request", side_effect=RuntimeError("forbidden")):
            result = viper_matter.ensure_samba_addon(config)

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "supervisor_unavailable")
        self.assertTrue(any("Samba share" in step for step in result["manual_steps"]))

    def test_matterbridge_addon_supervisor_blocked_reports_manual_steps(self):
        config = cfg.validate_and_normalize_config({"ha_ip": "10.0.0.25", "ha_token": "token"})

        with patch.object(viper_matter, "_hassio_request", side_effect=RuntimeError("forbidden")):
            result = viper_matter.ensure_matterbridge_addon(config)

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "supervisor_unavailable")
        self.assertTrue(any("matterbridge-home-assistant-addon" in step for step in result["manual_steps"]))

    def test_matterbridge_hass_plugin_installs_when_missing(self):
        calls = []
        config = cfg.validate_and_normalize_config({"ha_ip": "10.0.0.25", "ha_token": "token"})
        plugin = {
            "name": "matterbridge-hass",
            "version": "1.3.1",
            "configJson": {},
            "registeredDevices": 0,
        }

        def fake_call(ws_url, method, params=None, timeout=12, **kwargs):
            calls.append((method, params))
            if method == "/api/plugins":
                api_plugins_calls = [call for call in calls if call[0] == "/api/plugins"]
                return [] if len(api_plugins_calls) == 1 else [plugin]
            return {"ok": True}

        with patch.object(viper_matter, "_matterbridge_call_with_retry", side_effect=fake_call), \
             patch.object(viper_matter, "_matterbridge_call", side_effect=fake_call):
            result = viper_matter.configure_matterbridge_hass(config, install_plugin=True)

        self.assertTrue(result["ok"])
        self.assertIn(("/api/install", {"packageName": "matterbridge-hass", "restart": False}), calls)
        save_calls = [params for method, params in calls if method == "/api/savepluginconfig"]
        self.assertEqual(save_calls[0]["formData"]["entityWhiteList"], ["climate", "script", "switch"])
        self.assertIn("switch.viper_armed", save_calls[0]["formData"]["whiteList"])
        self.assertIn("climate.office_heat_pump_alexa", save_calls[0]["formData"]["whiteList"])

    def test_matterbridge_hass_plugin_preserves_heat_pumps_and_existing_whitelist(self):
        calls = []
        config = cfg.validate_and_normalize_config({
            "ha_ip": "10.0.0.25",
            "ha_token": "token",
            "matter_fan_entities": ["fan.living_room_ceiling_fan"],
        })
        plugin = {
            "name": "matterbridge-hass",
            "version": "1.3.1",
            "configJson": {
                "whiteList": ["light.keep_this_existing_light", "climate.office_heat_pump_alexa", "switch.office_powerful"],
                "entityWhiteList": ["light", "climate"],
                "reconnectRetries": "0",
                "reconnectTimeout": 0,
            },
            "registeredDevices": 0,
        }

        def fake_call(ws_url, method, params=None, timeout=12, **kwargs):
            calls.append((method, params))
            if method == "/api/plugins":
                return [plugin]
            return {"ok": True}

        with patch.object(viper_matter, "_matterbridge_call_with_retry", side_effect=fake_call), \
             patch.object(viper_matter, "_matterbridge_call", side_effect=fake_call):
            result = viper_matter.configure_matterbridge_hass(config, install_plugin=True)

        self.assertTrue(result["ok"])
        save_calls = [params for method, params in calls if method == "/api/savepluginconfig"]
        self.assertEqual(save_calls[0]["formData"]["entityWhiteList"], ["light", "climate", "fan", "script", "switch"])
        self.assertEqual(save_calls[0]["formData"]["reconnectRetries"], 10)
        self.assertEqual(save_calls[0]["formData"]["reconnectTimeout"], 60)
        self.assertIn("light.keep_this_existing_light", save_calls[0]["formData"]["whiteList"])
        self.assertIn("climate.office_heat_pump_alexa", save_calls[0]["formData"]["whiteList"])
        self.assertIn("script.office_boost", save_calls[0]["formData"]["whiteList"])
        self.assertNotIn("switch.office_powerful", save_calls[0]["formData"]["whiteList"])
        self.assertIn("climate.master_bedroom_heat_pump_alexa", save_calls[0]["formData"]["whiteList"])
        self.assertIn("fan.living_room_ceiling_fan", save_calls[0]["formData"]["whiteList"])

    def test_ha_listener_broadcast_uses_channel_routing_not_utility_tts(self):
        self._setup_broadcast_dashboard()
        calls = []

        with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
             patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
             patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
            main._handle_ha_listener_action({
                "type": "broadcast",
                "channel": "fridge_open",
                "message": "The refrigerator door is open.",
            })

        self.assertEqual(calls, [("chime", ("fridge-open.mp3", "fridge_open"))])

    def test_broadcast_legacy_fridge_manual_message_infers_chime(self):
        self._setup_broadcast_dashboard()
        calls = []

        with main.app.test_request_context("/remote/broadcast", method="POST", headers={"Accept": "application/json"}):
            with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
                 patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
                 patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
                response, status = main._broadcast_message("The fridge door is open.", channel="manual")

        self.assertEqual(status, 200)
        self.assertEqual(calls, [("chime", ("fridge-open.mp3", "fridge_open"))])

    def test_broadcast_legacy_refrigerator_closed_infers_chime(self):
        self._setup_broadcast_dashboard()
        calls = []

        with main.app.test_request_context("/remote/broadcast", method="POST", headers={"Accept": "application/json"}):
            with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
                 patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
                 patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
                response, status = main._broadcast_message("The refrigerator door is closed.", channel="")

        self.assertEqual(status, 200)
        self.assertEqual(calls, [("chime", ("fridge-closed.mp3", "fridge_closed"))])

    def test_broadcast_legacy_freezer_messages_infer_chime(self):
        self._setup_broadcast_dashboard()
        calls = []

        with main.app.test_request_context("/remote/broadcast", method="POST", headers={"Accept": "application/json"}):
            with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
                 patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
                 patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
                main._broadcast_message("The freezer door is open.", channel="default")
                main._broadcast_message("The freezer door is closed.", channel="manual")

        self.assertEqual(
            calls,
            [
                ("chime", ("freezer-open.mp3", "freezer_open")),
                ("chime", ("freezer-closed.mp3", "freezer_closed")),
            ],
        )

    def test_broadcast_normal_manual_message_still_speaks(self):
        self._setup_broadcast_dashboard()
        calls = []

        with main.app.test_request_context("/remote/broadcast", method="POST", headers={"Accept": "application/json"}):
            with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
                 patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
                 patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
                response, status = main._broadcast_message("This is a normal whole-house announcement.", channel="manual")

        self.assertEqual(status, 200)
        self.assertEqual(calls, [("tts", ("manual", "This is a normal whole-house announcement.", False))])

    def test_broadcast_silent_mode_calls_neither_chime_nor_tts(self):
        self._setup_broadcast_dashboard(
            {
                "default": {"mode": "speak", "chime": ""},
                "fridge_open": {"mode": "silent", "chime": "fridge-open.mp3"},
            }
        )
        calls = []

        with main.app.test_request_context("/remote/broadcast", method="POST", headers={"Accept": "application/json"}):
            with patch.object(main.audio, "play_broadcast_chime", side_effect=lambda *args: calls.append(("chime", args))), \
                 patch.object(main.audio, "play_notification", side_effect=lambda *args: calls.append(("tts", args))), \
                 patch.object(main, "safe_submit", side_effect=self._immediate_future_submit):
                response, status = main._broadcast_message("The fridge door is open.", channel="")

        self.assertEqual(status, 200)
        self.assertEqual(calls, [])

    def test_config_normalizes_broadcast_mode_aliases(self):
        normalized = cfg.validate_and_normalize_config(
            {"broadcast_channels": {"fridge_open": {"mode": "sound only", "chime": "ding.mp3"}}}
        )
        self.assertEqual(normalized["broadcast_channels"]["fridge_open"]["mode"], "chime")

        normalized = cfg.validate_and_normalize_config(
            {"broadcast_channels": {"fridge_open": {"mode": "tone only", "chime": "ding.mp3"}}}
        )
        self.assertEqual(normalized["broadcast_channels"]["fridge_open"]["mode"], "chime")

    def test_ha_discovery_missing_host_is_clear(self):
        with patch.object(discovery.cfg, "get_ha_settings", return_value={"ha_ip": "", "ha_port": "8123", "ha_token": ""}):
            result = discovery.discover_ha_entities(ha_ip="", ha_port="8123", token="token")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "missing_host")

    def test_ha_listener_routes_doorbell_state_to_rtsp_action(self):
        config = cfg.validate_and_normalize_config(
            {
                "doorbell_triggers": {
                    "front": {
                        "enabled": True,
                        "source": "ha_state",
                        "trigger_entity_id": "binary_sensor.front_doorbell_motion",
                        "rtsp_url": "rtsp://camera/front",
                    }
                }
            }
        )

        actions = ha_listener.route_state_change(
            config,
            "binary_sensor.front_doorbell_motion",
            {"state": "off"},
            {"state": "on"},
        )

        self.assertEqual(actions[0]["type"], "doorbell")
        self.assertEqual(actions[0]["side"], "front")
        self.assertEqual(actions[0]["rtsp_url"], "rtsp://camera/front")

    def test_ha_listener_routes_doorbell_secondary_ding_trigger_to_same_rtsp_action(self):
        config = cfg.validate_and_normalize_config(
            {
                "doorbell_triggers": {
                    "front": {
                        "enabled": True,
                        "source": "ha_state",
                        "trigger_entity_id": "binary_sensor.front_doorbell_motion",
                        "trigger_entity_ids": [
                            "binary_sensor.front_doorbell_motion",
                            "binary_sensor.front_doorbell_ding",
                        ],
                        "rtsp_url": "rtsp://camera/front",
                    }
                }
            }
        )

        actions = ha_listener.route_state_change(
            config,
            "binary_sensor.front_doorbell_ding",
            {"state": "off"},
            {"state": "on"},
        )

        self.assertEqual(actions, [
            {
                "type": "doorbell",
                "side": "front",
                "location": "front door",
                "rtsp_url": "rtsp://camera/front",
            }
        ])

    def test_doorbell_trigger_normalization_keeps_legacy_primary_in_trigger_list(self):
        config = cfg.validate_and_normalize_config(
            {
                "doorbell_triggers": {
                    "back": {
                        "trigger_entity_id": "binary_sensor.back_doorbell_motion",
                        "trigger_entity_ids": ["binary_sensor.back_doorbell_ding"],
                    }
                }
            }
        )

        trigger = config["doorbell_triggers"]["back"]
        self.assertEqual(trigger["trigger_entity_id"], "binary_sensor.back_doorbell_motion")
        self.assertEqual(
            trigger["trigger_entity_ids"],
            ["binary_sensor.back_doorbell_motion", "binary_sensor.back_doorbell_ding"],
        )

    def test_ha_listener_recovers_open_fridge_state_on_connect(self):
        actions = []
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({}),
            actions.append,
        )

        def fake_state(_ha_ip, _ha_port, _token, entity_id):
            if entity_id == "binary_sensor.refrigerator_fridge_door":
                return {"state": "on"}
            return {"state": "off"}

        with patch.object(listener, "_fetch_ha_state", side_effect=fake_state):
            asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=True))

        self.assertEqual(
            actions,
            [{"type": "broadcast", "channel": "fridge_open", "message": "The refrigerator door is open."}],
        )

    def test_ha_listener_routes_fridge_state_aliases(self):
        config = cfg.validate_and_normalize_config({})

        aliases = [
            ("binary_sensor.refrigerator_fridge_door", "off", "opened", "fridge_open", "The refrigerator door is open."),
            ("binary_sensor.refrigerator_fridge_door", "true", "clear", "fridge_closed", "The refrigerator door is closed."),
            ("binary_sensor.refrigerator_freezer_door", "false", "detected", "freezer_open", "The freezer door is open."),
            ("binary_sensor.refrigerator_freezer_door", "open", "false", "freezer_closed", "The freezer door is closed."),
        ]

        for entity_id, old_state, new_state, channel, message in aliases:
            with self.subTest(entity_id=entity_id, new_state=new_state):
                self.assertEqual(
                    ha_listener.route_state_change(config, entity_id, {"state": old_state}, {"state": new_state}),
                    [{"type": "broadcast", "channel": channel, "message": message}],
                )

    def test_ha_listener_ignores_fridge_refreshes_that_do_not_change_open_closed_state(self):
        config = cfg.validate_and_normalize_config({})

        refreshes = [
            ("binary_sensor.refrigerator_fridge_door", "off", "closed"),
            ("binary_sensor.refrigerator_fridge_door", "unknown", "closed"),
            ("binary_sensor.refrigerator_freezer_door", "false", "clear"),
            ("binary_sensor.refrigerator_freezer_door", "open", "on"),
        ]

        for entity_id, old_state, new_state in refreshes:
            with self.subTest(entity_id=entity_id, old_state=old_state, new_state=new_state):
                self.assertEqual(
                    ha_listener.route_state_change(config, entity_id, {"state": old_state}, {"state": new_state}),
                    [],
                )

    def test_ha_listener_websocket_payload_dispatches_fridge_broadcast(self):
        actions = []
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({}),
            actions.append,
        )

        listener._handle_ws_payload(
            {
                "type": "event",
                "event": {
                    "event_type": "state_changed",
                    "data": {
                        "entity_id": "binary_sensor.refrigerator_fridge_door",
                        "old_state": {"state": "off"},
                        "new_state": {"state": "on"},
                    },
                },
            }
        )

        self.assertEqual(
            actions,
            [{"type": "broadcast", "channel": "fridge_open", "message": "The refrigerator door is open."}],
        )
        self.assertEqual(listener.status()["last_action_at"] > 0, True)
        status = listener.status()
        self.assertEqual(status["last_event_entity"], "binary_sensor.refrigerator_fridge_door")
        self.assertEqual(status["last_event_old_state"], "off")
        self.assertEqual(status["last_event_new_state"], "on")
        self.assertEqual(status["last_event_new_normalized"], "on")
        self.assertEqual(status["last_event_action_count"], 1)
        self.assertEqual(status["last_routed_action"]["channel"], "fridge_open")

    def test_ha_listener_fridge_poll_catches_missed_transition(self):
        actions = []
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({}),
            actions.append,
        )
        states = {
            "binary_sensor.refrigerator_fridge_door": "off",
            "binary_sensor.refrigerator_freezer_door": "off",
        }

        def fake_state(_ha_ip, _ha_port, _token, entity_id):
            return {"state": states[entity_id]}

        with patch.object(listener, "_fetch_ha_state", side_effect=fake_state):
            asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=False))
            states["binary_sensor.refrigerator_fridge_door"] = "on"
            asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=False))
            states["binary_sensor.refrigerator_fridge_door"] = "off"
            asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=False))

        self.assertEqual(
            actions,
            [
                {"type": "broadcast", "channel": "fridge_open", "message": "The refrigerator door is open."},
                {"type": "broadcast", "channel": "fridge_closed", "message": "The refrigerator door is closed."},
            ],
        )

    def test_ha_listener_fridge_poll_catches_alias_transitions(self):
        actions = []
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({}),
            actions.append,
        )
        states = {
            "binary_sensor.refrigerator_fridge_door": "false",
            "binary_sensor.refrigerator_freezer_door": "false",
        }

        def fake_state(_ha_ip, _ha_port, _token, entity_id):
            return {"state": states[entity_id]}

        with patch.object(listener, "_fetch_ha_state", side_effect=fake_state):
            asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=False))
            states["binary_sensor.refrigerator_fridge_door"] = "true"
            asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=False))
            states["binary_sensor.refrigerator_fridge_door"] = "clear"
            asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=False))

        self.assertEqual(
            actions,
            [
                {"type": "broadcast", "channel": "fridge_open", "message": "The refrigerator door is open."},
                {"type": "broadcast", "channel": "fridge_closed", "message": "The refrigerator door is closed."},
            ],
        )

    def test_ha_listener_poll_health_resets_after_success(self):
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({}),
            lambda action: None,
        )

        listener._record_poll_health({"checked": True, "successes": 0, "failures": 2, "errors": ["timeout"]})
        self.assertEqual(listener.status()["poll_failure_count"], 1)
        self.assertEqual(listener.status()["last_poll_error"], "timeout")

        listener._record_poll_health({"checked": True, "successes": 1, "failures": 1, "errors": ["one entity missing"]})

        self.assertEqual(listener.status()["poll_failure_count"], 0)
        self.assertEqual(listener.status()["last_poll_error"], "")
        self.assertGreater(listener.status()["last_successful_poll_at"], 0)

    def test_ha_listener_poll_watchdog_forces_reconnect_after_repeated_failures(self):
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({}),
            lambda action: None,
        )

        for _ in range(ha_listener.POLL_RECONNECT_FAILURE_LIMIT):
            listener._record_poll_health({"checked": True, "successes": 0, "failures": 2, "errors": ["timeout"]})

        with self.assertRaises(RuntimeError) as raised:
            listener._raise_if_poll_watchdog_tripped()

        self.assertIn("Home Assistant polling failed", str(raised.exception))

    def test_ha_listener_fridge_poll_reports_failures_when_all_reads_fail(self):
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({}),
            lambda action: None,
        )

        with patch.object(listener, "_fetch_ha_state", side_effect=TimeoutError("timeout")):
            result = asyncio.run(listener._refresh_fridge_states("ha.local", "8123", "token", recover_open=False))

        self.assertEqual(result["successes"], 0)
        self.assertEqual(result["failures"], 2)
        self.assertTrue(result["errors"])

    def test_ha_listener_ignores_repeated_active_doorbell_state(self):
        config = cfg.validate_and_normalize_config(
            {
                "doorbell_triggers": {
                    "back": {
                        "enabled": True,
                        "source": "ha_state",
                        "trigger_entity_id": "binary_sensor.back_doorbell_motion",
                        "rtsp_url": "rtsp://camera/back",
                    }
                }
            }
        )

        actions = ha_listener.route_state_change(
            config,
            "binary_sensor.back_doorbell_motion",
            {"state": "on"},
            {"state": "on"},
        )

        self.assertEqual(actions, [])

    def test_ha_listener_routes_roborock_status_and_errors(self):
        config = cfg.validate_and_normalize_config({"cinderella_enabled": True})

        status_actions = ha_listener.route_state_change(
            config,
            "sensor.cinderella_status",
            {"state": "cleaning"},
            {"state": "washing_the_mop"},
        )
        error_actions = ha_listener.route_state_change(
            config,
            "sensor.cinderella_dock_dock_error",
            {"state": "ok"},
            {"state": "duct_blockage"},
        )

        self.assertEqual(status_actions, [{"type": "cinderella", "event": "washing", "error": "", "source": "vacuum"}])
        self.assertEqual(error_actions, [{"type": "cinderella", "event": "error", "error": "duct_blockage", "source": "dock"}])

    def test_ha_listener_routes_roborock_status_aliases_and_custom_entities(self):
        config = cfg.validate_and_normalize_config(
            {
                "cinderella_enabled": True,
                "cinderella_status_entity": "sensor.saros_status",
                "cinderella_vacuum_error_entity": "sensor.saros_error",
                "cinderella_dock_error_entity": "sensor.saros_dock_error",
                "cinderella_mop_drying_entity": "binary_sensor.saros_mop_drying",
            }
        )

        self.assertEqual(
            ha_listener.route_state_change(config, "sensor.saros_status", {"state": "idle"}, {"state": "room_cleaning"}),
            [{"type": "cinderella", "event": "departure", "error": "", "source": "vacuum"}],
        )
        self.assertEqual(
            ha_listener.route_state_change(config, "sensor.saros_status", {"state": "cleaning"}, {"state": "returning_to_dock"}),
            [{"type": "cinderella", "event": "returning", "error": "", "source": "vacuum"}],
        )
        self.assertEqual(
            ha_listener.route_state_change(config, "binary_sensor.saros_mop_drying", {"state": "false"}, {"state": "true"}),
            [{"type": "cinderella", "event": "drying", "error": "", "source": "dock"}],
        )
        self.assertEqual(
            ha_listener.route_state_change(config, "sensor.saros_error", {"state": "ok"}, {"state": "brush_jammed"}),
            [{"type": "cinderella", "event": "error", "error": "brush_jammed", "source": "vacuum"}],
        )

    def test_ha_listener_websocket_payload_dispatches_vacuum_action(self):
        actions = []
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({"cinderella_enabled": True}),
            actions.append,
        )

        listener._handle_ws_payload(
            {
                "type": "event",
                "event": {
                    "event_type": "state_changed",
                    "data": {
                        "entity_id": "sensor.cinderella_status",
                        "old_state": {"state": "idle"},
                        "new_state": {"state": "cleaning"},
                    },
                },
            }
        )

        self.assertEqual(actions, [{"type": "cinderella", "event": "departure", "error": "", "source": "vacuum"}])
        self.assertEqual(listener.status()["last_action_at"] > 0, True)

    def test_ha_listener_only_info_logs_important_state_changes(self):
        config = cfg.validate_and_normalize_config(
            {
                "cinderella_enabled": True,
                "doorbell_triggers": {
                    "front": {
                        "enabled": True,
                        "source": "ha_state",
                        "trigger_entity_id": "binary_sensor.front_door_motion",
                    }
                },
            }
        )

        self.assertFalse(ha_listener.should_log_state_change_at_info(config, "sensor.cinderella_cleaning_time", []))
        self.assertFalse(ha_listener.should_log_state_change_at_info(config, "image.cinderella_map_0", []))
        self.assertTrue(ha_listener.should_log_state_change_at_info(config, "sensor.cinderella_status", []))
        self.assertTrue(ha_listener.should_log_state_change_at_info(config, "binary_sensor.refrigerator_fridge_door", []))
        self.assertTrue(ha_listener.should_log_state_change_at_info(config, "binary_sensor.front_door_motion", []))
        self.assertTrue(
            ha_listener.should_log_state_change_at_info(
                config,
                "sensor.cinderella_cleaning_time",
                [{"type": "cinderella", "event": "departure", "error": "", "source": "vacuum"}],
            )
        )

    def test_ha_listener_vacuum_poll_catches_missed_transition(self):
        actions = []
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({"cinderella_enabled": True}),
            actions.append,
        )
        states = {
            "sensor.cinderella_status": "idle",
            "sensor.cinderella_vacuum_error": "ok",
            "sensor.cinderella_dock_dock_error": "ok",
            "binary_sensor.cinderella_dock_mop_drying": "off",
        }

        def fake_state(_ha_ip, _ha_port, _token, entity_id):
            return {"state": states[entity_id]}

        with patch.object(listener, "_fetch_ha_state", side_effect=fake_state):
            asyncio.run(listener._refresh_cinderella_states("ha.local", "8123", "token", recover_active=False))
            states["sensor.cinderella_status"] = "room_cleaning"
            asyncio.run(listener._refresh_cinderella_states("ha.local", "8123", "token", recover_active=False))
            states["sensor.cinderella_status"] = "returning_to_dock"
            asyncio.run(listener._refresh_cinderella_states("ha.local", "8123", "token", recover_active=False))

        self.assertEqual(
            actions,
            [
                {"type": "cinderella", "event": "departure", "error": "", "source": "vacuum"},
                {"type": "cinderella", "event": "returning", "error": "", "source": "vacuum"},
            ],
        )

    def test_ha_listener_vacuum_poll_recovers_active_errors_only_on_connect(self):
        actions = []
        listener = ha_listener.HomeAssistantEventListener(
            lambda: cfg.validate_and_normalize_config({"cinderella_enabled": True}),
            actions.append,
        )
        states = {
            "sensor.cinderella_status": "cleaning",
            "sensor.cinderella_vacuum_error": "ok",
            "sensor.cinderella_dock_dock_error": "duct_blockage",
            "binary_sensor.cinderella_dock_mop_drying": "true",
        }

        def fake_state(_ha_ip, _ha_port, _token, entity_id):
            return {"state": states[entity_id]}

        with patch.object(listener, "_fetch_ha_state", side_effect=fake_state):
            asyncio.run(listener._refresh_cinderella_states("ha.local", "8123", "token", recover_active=True))

        self.assertEqual(
            actions,
            [
                {"type": "cinderella", "event": "error", "error": "duct_blockage", "source": "dock"},
                {"type": "cinderella", "event": "drying", "error": "", "source": "dock"},
            ],
        )

    def test_ha_listener_does_not_derive_ring_rtsp_url_from_flat_fields(self):
        triggers = ha_listener.normalize_doorbell_triggers(
            {
                "ha_ip": "192.168.1.10",
                "front_camera_id": "abc123",
                "rtsp_front": "rtsp://192.168.1.10:8554/abc123_live",
            }
        )

        self.assertFalse(triggers["front"]["enabled"])
        self.assertEqual(triggers["front"]["rtsp_url"], "")
        self.assertEqual(triggers["front"]["camera_id"], "")

    def test_ha_host_normalization_accepts_url_and_plain_host(self):
        self.assertEqual(discovery.normalize_ha_host("http://homeassistant.local:8123"), ("homeassistant.local", "8123"))
        self.assertEqual(discovery.normalize_ha_host("192.168.1.10"), ("192.168.1.10", "8123"))

    def test_find_home_assistant_saves_resolved_ip_for_local_name(self):
        class FakeResponse:
            status_code = 200

        with patch.object(discovery, "candidate_ha_hosts", return_value=[{"ha_ip": "homeassistant.local", "ha_port": "8123", "reason": "test"}]):
            with patch.object(discovery.requests, "get", return_value=FakeResponse()):
                with patch.object(discovery.socket, "gethostbyname", return_value="192.168.4.50"):
                    result = discovery.find_home_assistant(token="good-token", timeout=1)

        self.assertTrue(result["ok"])
        self.assertEqual(result["ha_ip"], "192.168.4.50")
        self.assertEqual(result["ha_host"], "homeassistant.local")
        self.assertEqual(result["ha_url"], "http://192.168.4.50:8123")

    def test_first_run_check_pc_saves_found_home_assistant_ip(self):
        saved = []
        fake = main.HomeAssistantFirstRunAssistantDialog.__new__(main.HomeAssistantFirstRunAssistantDialog)
        fake.parent = type(
            "Parent",
            (),
            {
                "config": {},
                "save_config": lambda self: saved.append(dict(self.config)),
            },
        )()
        fake.status_txt = type("Status", (), {"SetValue": lambda self, value: saved.append({"status": value})})()
        fake._finish_check_pc(
            {"installed": True, "version": "test", "path": "VBoxManage.exe"},
            {"installed": True, "version": "winget-test", "path": "winget.exe"},
            True,
            {"ok": True, "ha_ip": "192.168.4.50", "ha_port": "8123", "auth_ok": False},
            {"supported": True, "architecture": "amd64", "message": "supported test"},
        )

        self.assertEqual(fake.parent.config["ha_ip"], "192.168.4.50")
        self.assertEqual(fake.parent.config["ha_port"], "8123")
        self.assertTrue(any(item.get("ha_ip") == "192.168.4.50" for item in saved))

    def test_wait_for_home_assistant_first_boot_reports_delayed_success(self):
        progress = []
        results = [
            {"ok": False, "attempts": [{"error": "connection refused"}]},
            {"ok": True, "ha_ip": "192.168.4.50", "ha_port": "8123", "auth_ok": False},
        ]
        core_results = [
            {"ready": True, "ha_ip": "192.168.4.50", "ha_port": "8123", "auth_ok": False, "message": "Core ready"},
        ]

        with patch.object(main.discovery, "find_home_assistant", side_effect=results):
            with patch.object(main, "_check_home_assistant_core_ready", side_effect=core_results):
                with patch.object(main.time, "sleep", return_value=None):
                    result = main.wait_for_home_assistant_first_boot(
                        progress=progress.append,
                        seed_host="192.168.4.50",
                        timeout_seconds=60,
                        interval_seconds=5,
                    )

        self.assertTrue(result["ok"])
        self.assertEqual(result["ha_ip"], "192.168.4.50")
        self.assertTrue(any("Waiting for Home Assistant first boot" in line for line in progress))

    def test_wait_for_home_assistant_first_boot_does_not_accept_preparing_core(self):
        progress = []
        found = {"ok": True, "ha_ip": "192.168.4.50", "ha_port": "8123", "auth_ok": False}
        core_results = [
            {
                "ready": False,
                "found": True,
                "ha_ip": "192.168.4.50",
                "ha_port": "8123",
                "message": "Home Assistant web interface is responding, but Core/auth is still preparing.",
            },
            {
                "ready": True,
                "ha_ip": "192.168.4.50",
                "ha_port": "8123",
                "auth_ok": False,
                "message": "Core ready after download",
            },
        ]

        with patch.object(main.discovery, "find_home_assistant", return_value=found):
            with patch.object(main, "_check_home_assistant_core_ready", side_effect=core_results):
                with patch.object(main.time, "sleep", return_value=None):
                    result = main.wait_for_home_assistant_first_boot(
                        progress=progress.append,
                        seed_host="192.168.4.50",
                        timeout_seconds=60,
                        interval_seconds=5,
                    )

        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "Core ready after download")
        self.assertTrue(any("Core/auth is still preparing" in line for line in progress))

    def test_home_assistant_core_ready_requires_auth_layer_without_token(self):
        class PreparingResponse:
            status_code = 200
            text = "Preparing Home Assistant. Downloading Home Assistant Core."

        class ReadyResponse:
            status_code = 401
            text = "Unauthorized"

        candidates = [{"ha_ip": "192.168.4.50", "ha_port": "8123", "reason": "test"}]
        with patch.object(main.discovery, "candidate_ha_hosts", return_value=candidates):
            with patch.object(main.requests, "get", return_value=PreparingResponse()):
                preparing = main._check_home_assistant_core_ready(seed_host="192.168.4.50")
            with patch.object(main.requests, "get", return_value=ReadyResponse()):
                ready = main._check_home_assistant_core_ready(seed_host="192.168.4.50")

        self.assertFalse(preparing["ready"])
        self.assertTrue(preparing["found"])
        self.assertIn("still preparing", preparing["message"])
        self.assertTrue(ready["ready"])
        self.assertFalse(ready["auth_ok"])

    def test_setup_progress_parser_uses_real_download_percent(self):
        state = main._classify_setup_progress_message(
            "Downloading Home Assistant OS: 250 MB of 1000 MB, 25 percent."
        )

        self.assertEqual(state["phase"], "haos_download")
        self.assertEqual(state["phase_label"], "Downloading Home Assistant OS")
        self.assertEqual(state["percent"], 25)
        self.assertTrue(state["active"])

    def test_setup_progress_parser_uses_real_winget_byte_percent(self):
        state = main._classify_setup_progress_message("winget: ███████████████ 85 MB / 170 MB")

        self.assertEqual(state["phase"], "virtualbox_install")
        self.assertEqual(state["percent"], 50)

    def test_process_progress_line_removes_winget_progress_bar_symbols(self):
        line = main._clean_process_progress_line("██████████▒▒▒▒▒▒ 85 MB / 170 MB", output_prefix="winget")

        self.assertEqual(line, "VirtualBox download: 50 percent, 85 MB of 170 MB.")
        self.assertNotIn("█", line)
        self.assertNotIn("▒", line)

    def test_setup_progress_parser_tracks_home_assistant_core_wait(self):
        state = main._classify_setup_progress_message(
            "Waiting for Home Assistant first boot. Elapsed about 10 minute(s) of up to 25. Last check: Home Assistant web interface is responding, but Core/auth is still preparing."
        )

        self.assertEqual(state["phase"], "ha_core_wait")
        self.assertEqual(state["percent"], 40)
        self.assertIn("Home Assistant Core", state["phase_label"])
        formatted = main._format_setup_progress_state(state, ["detail line"])
        self.assertIn("Progress: 40%", formatted)
        self.assertIn("Recent detailed progress", formatted)

    def test_config_preserves_setup_progress_state_for_resume(self):
        config = cfg.validate_and_normalize_config(
            {
                "setup_progress": {
                    "active": True,
                    "phase": "ha_core_wait",
                    "phase_label": "Waiting For Home Assistant Core",
                    "status": "Still preparing",
                    "percent": 67,
                    "next_action": "Keep waiting.",
                }
            }
        )

        self.assertTrue(config["setup_progress"]["active"])
        self.assertEqual(config["setup_progress"]["phase"], "ha_core_wait")
        self.assertEqual(config["setup_progress"]["percent"], 67)

    def test_find_home_assistant_reports_bad_token_on_reachable_host(self):
        class FakeResponse:
            status_code = 401

        with patch.object(discovery, "candidate_ha_hosts", return_value=[{"ha_ip": "192.168.4.49", "ha_port": "8123", "reason": "test"}]):
            with patch.object(discovery.requests, "get", return_value=FakeResponse()):
                result = discovery.find_home_assistant(token="bad-token", timeout=1)

        self.assertTrue(result["ok"])
        self.assertEqual(result["ha_ip"], "192.168.4.49")
        self.assertFalse(result["auth_ok"])
        self.assertEqual(result["auth_error"], "bad_token")

    def test_ha_core_health_detects_core_hung_with_observer_alive(self):
        def fake_probe(url, **kwargs):
            if ":4357/" in url:
                return {"ok": True, "status_code": 200, "elapsed_ms": 50, "message": "HTTP 200 in 50 ms."}
            return {"ok": False, "error": "timeout", "elapsed_ms": 5000, "message": "Timed out after 5000 ms."}

        with patch.object(discovery, "_probe_url", side_effect=fake_probe):
            result = discovery.check_ha_core_health(ha_ip="192.168.4.49", ha_port="8123", timeout=1)

        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "core_hung")
        self.assertIn("VM is alive", result["message"])

    def test_diagnostics_text_includes_ha_health_split(self):
        diag = diagnostics.collect_diagnostics(
            cfg.validate_and_normalize_config({}),
            ha_health={
                "checked": True,
                "state": "core_hung",
                "message": "Observer is responding, Core is not.",
                "core": {"ok": False, "message": "Timed out."},
                "observer": {"ok": True, "message": "HTTP 200."},
            },
        )
        text = diagnostics.diagnostics_text(diag)

        self.assertIn("HA health state: core_hung", text)
        self.assertIn("HA Core API: not responding", text)
        self.assertIn("HA Observer: responding", text)

    def test_health_summary_includes_ha_event_health(self):
        diag = diagnostics.collect_diagnostics(
            cfg.validate_and_normalize_config({}),
            ha_listener_status={
                "connected": True,
                "last_event_entity": "binary_sensor.refrigerator_fridge_door",
                "last_event_old_state": "off",
                "last_event_new_state": "on",
                "last_event_old_normalized": "off",
                "last_event_new_normalized": "on",
                "last_event_action_count": 1,
            },
        )

        text = diagnostics.health_summary_text(diag)

        self.assertIn("HA event health:", text)
        self.assertIn("Last event entity: binary_sensor.refrigerator_fridge_door", text)
        self.assertIn("Last routed action count: 1", text)

    def test_ha_integration_snapshot_diff_tracks_entity_shape_changes(self):
        config = cfg.validate_and_normalize_config({})
        states_before = [
            {
                "entity_id": "binary_sensor.refrigerator_fridge_door",
                "state": "off",
                "attributes": {"friendly_name": "Fridge door"},
            }
        ]
        states_after = [
            {
                "entity_id": "binary_sensor.refrigerator_fridge_door",
                "state": "on",
                "attributes": {"friendly_name": "Fridge door"},
            },
            {
                "entity_id": "sensor.cinderella_status",
                "state": "room_cleaning",
                "attributes": {"friendly_name": "Cinderella status"},
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            first = diagnostics.save_ha_integration_snapshot(config, ha_states=states_before, output_dir=tmp)
            second = diagnostics.save_ha_integration_snapshot(config, ha_states=states_after, output_dir=tmp)

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertIn("sensor.cinderella_status", second["diff"]["added"])
        changed = {item["entity_id"]: item for item in second["diff"]["changed"]}
        self.assertEqual(changed["binary_sensor.refrigerator_fridge_door"]["fields"]["state"]["old"], "off")
        self.assertEqual(changed["binary_sensor.refrigerator_fridge_door"]["fields"]["state"]["new"], "on")

    def test_refrigerator_diagnostics_flags_stale_fridge_sensor_when_freezer_moves(self):
        states = [
            {
                "entity_id": "binary_sensor.refrigerator_fridge_door",
                "state": "off",
                "last_changed": "2026-05-26T18:26:23+00:00",
            },
            {
                "entity_id": "binary_sensor.refrigerator_freezer_door",
                "state": "off",
                "last_changed": "2026-05-26T18:33:13+00:00",
            },
        ]
        histories = {
            "binary_sensor.refrigerator_fridge_door": [
                {"state": "off", "last_changed": "2026-05-26T18:00:00+00:00"},
                {"state": "off", "last_changed": "2026-05-26T18:26:23+00:00"},
            ],
            "binary_sensor.refrigerator_freezer_door": [
                {"state": "off", "last_changed": "2026-05-26T18:00:00+00:00"},
                {"state": "on", "last_changed": "2026-05-26T18:27:53+00:00"},
                {"state": "off", "last_changed": "2026-05-26T18:28:05+00:00"},
            ],
        }

        result = diagnostics.refrigerator_door_sensor_diagnostics(states=states, histories=histories)

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "fridge_sensor_stale")
        self.assertIn("Freezer door events are reaching Home Assistant", result["message"])

    def test_diagnostics_health_summary_includes_refrigerator_sensor_issue(self):
        diag = diagnostics.collect_diagnostics(
            cfg.validate_and_normalize_config({"speakers": {"Kitchen": {"enabled": True}}}),
            ha_states=[
                {"entity_id": "binary_sensor.refrigerator_fridge_door", "state": "off"},
                {"entity_id": "binary_sensor.refrigerator_freezer_door", "state": "off"},
            ],
            fridge_histories={
                "binary_sensor.refrigerator_fridge_door": [{"state": "off"}],
                "binary_sensor.refrigerator_freezer_door": [{"state": "on"}, {"state": "off"}],
            },
        )
        text = diagnostics.diagnostics_text(diag)

        self.assertEqual(diag["fridge_sensor_health"]["status"], "fridge_sensor_stale")
        self.assertIn("Fridge sensor health: fridge_sensor_stale", text)
        self.assertIn("Freezer door events are reaching Home Assistant", text)

    def test_refrigerator_event_health_flags_door_stream_stale_against_power_updates(self):
        states = [
            {
                "entity_id": "binary_sensor.refrigerator_fridge_door",
                "state": "off",
                "last_updated": "2026-06-18T19:04:12+00:00",
            },
            {
                "entity_id": "binary_sensor.refrigerator_freezer_door",
                "state": "off",
                "last_updated": "2026-06-18T18:22:47+00:00",
            },
            {
                "entity_id": "sensor.refrigerator_power",
                "state": "133",
                "last_updated": "2026-06-19T01:12:47+00:00",
            },
        ]

        result = viper_health.refrigerator_event_stream_health(
            states,
            now=viper_health.parse_ha_datetime("2026-06-19T01:21:00+00:00"),
            stale_seconds=20 * 60,
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "door_stream_stale")
        self.assertIn("Viper should reload the SmartThings entry", result["message"])

    def test_ha_listener_watchdog_reloads_stale_smartthings_entry(self):
        listener = ha_listener.HomeAssistantEventListener(
            lambda: {
                "ha_smartthings_recovery_enabled": True,
                "ha_smartthings_stale_minutes": 20,
                "ha_smartthings_reload_cooldown_minutes": 60,
                "ha_smartthings_max_reloads_per_day": 3,
            },
            lambda action: None,
        )
        states = [
            {
                "entity_id": "binary_sensor.refrigerator_fridge_door",
                "state": "off",
                "last_updated": "2026-06-18T19:04:12+00:00",
            },
            {
                "entity_id": "binary_sensor.refrigerator_freezer_door",
                "state": "off",
                "last_updated": "2026-06-18T18:22:47+00:00",
            },
            {
                "entity_id": "sensor.refrigerator_power",
                "state": "133",
                "last_updated": "2026-06-19T01:12:47+00:00",
            },
        ]

        async def fake_states(*_args):
            return states, []

        async def fake_entry(*_args):
            return {"ok": True, "config_entry_id": "entry123", "platform": "smartthings"}

        with patch.object(listener, "_fetch_refrigerator_health_states", side_effect=fake_states), \
             patch.object(viper_health, "find_config_entry_for_entity", side_effect=fake_entry), \
             patch.object(viper_health, "count_recent_health_events", return_value=0), \
             patch.object(viper_health, "reload_config_entry", return_value={"ok": True, "message": "reloaded"}):
            result = asyncio.run(listener._run_critical_health_watchdog("ha", "8123", "token"))

        status = listener.status()
        self.assertFalse(result["ok"])
        self.assertTrue(result["reloaded"])
        self.assertEqual(status["smartthings_reload_count"], 1)
        self.assertEqual(status["last_smartthings_reload_result"], "reloaded")

    def test_ha_listener_watchdog_stops_after_daily_reload_limit(self):
        listener = ha_listener.HomeAssistantEventListener(
            lambda: {
                "ha_smartthings_recovery_enabled": True,
                "ha_smartthings_stale_minutes": 20,
                "ha_smartthings_reload_cooldown_minutes": 60,
                "ha_smartthings_max_reloads_per_day": 3,
            },
            lambda action: None,
        )
        states = [
            {"entity_id": "binary_sensor.refrigerator_fridge_door", "state": "off", "last_updated": "2026-06-18T19:04:12+00:00"},
            {"entity_id": "binary_sensor.refrigerator_freezer_door", "state": "off", "last_updated": "2026-06-18T18:22:47+00:00"},
            {"entity_id": "sensor.refrigerator_power", "state": "133", "last_updated": "2026-06-19T01:12:47+00:00"},
        ]

        async def fake_states(*_args):
            return states, []

        with patch.object(listener, "_fetch_refrigerator_health_states", side_effect=fake_states), \
             patch.object(viper_health, "count_recent_health_events", return_value=3), \
             patch.object(viper_health, "find_config_entry_for_entity") as find_entry, \
             patch.object(viper_health, "reload_config_entry") as reload_entry:
            result = asyncio.run(listener._run_critical_health_watchdog("ha", "8123", "token"))

        self.assertFalse(result["reloaded"])
        self.assertTrue(result["daily_limit"])
        self.assertIn("already tried 3 automatic SmartThings reloads", listener.status()["critical_health_message"])
        find_entry.assert_not_called()
        reload_entry.assert_not_called()

    def test_beginner_health_lines_explain_watchdog_status(self):
        diag = diagnostics.collect_diagnostics(
            cfg.validate_and_normalize_config({"speakers": {"Kitchen": {"enabled": True}}}),
            ha_listener_status={
                "connected": True,
                "critical_health_status": "door_stream_stale",
                "critical_health_message": "Door stream looks stale.",
                "last_smartthings_reload_at": 1,
                "last_smartthings_reload_result": "reloaded",
            },
        )

        text = diagnostics.health_summary_text(diag)

        self.assertIn("Plain-English status:", text)
        self.assertIn("Critical watchdog: door_stream_stale", text)
        self.assertIn("Last automatic SmartThings reload:", text)

    def test_health_journal_records_and_counts_recent_recoveries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            viper_health.record_health_event(
                "smartthings_reload",
                "ok",
                "Reloaded refrigerator SmartThings.",
                path=path,
                now=viper_health.parse_ha_datetime("2026-06-19T01:00:00+00:00"),
            )
            viper_health.record_health_event(
                "manual_smartthings_reload",
                "ok",
                "Manual reload.",
                path=path,
                now=viper_health.parse_ha_datetime("2026-06-19T01:05:00+00:00"),
            )

            events = viper_health.recent_health_events(path=path)
            count = viper_health.count_recent_health_events(
                "smartthings_reload",
                path=path,
                now=viper_health.parse_ha_datetime("2026-06-19T02:00:00+00:00"),
            )

        self.assertEqual(len(events), 2)
        self.assertEqual(count, 1)
        self.assertEqual(events[0]["event_type"], "smartthings_reload")

    def test_critical_workflow_summary_flags_missing_fridge_route(self):
        config = cfg.validate_and_normalize_config({
            "speakers": {"Kitchen": {"enabled": True, "doorbell": True, "utilities": True, "fridge": False}},
        })
        summary = viper_health.critical_workflow_status(
            config,
            diag={
                "ha_listener": {"connected": True, "critical_health_status": "ok", "last_host": "ha:8123"},
                "ha_connection": {"checked": True, "ok": True, "message": "ok"},
                "fridge_sensor_health": {"checked": True, "ok": True, "message": "ok"},
                "ffmpeg": {"available": True},
            },
        )

        route = next(item for item in summary["items"] if item["name"] == "Fridge chime route")
        self.assertEqual(summary["overall"], "BROKEN")
        self.assertEqual(route["status"], "BROKEN")
        self.assertIn("No enabled speaker", route["message"])

    def test_critical_workflow_summary_treats_all_disabled_speakers_as_intentionally_quiet(self):
        config = cfg.validate_and_normalize_config({
            "speakers": {"Kitchen": {"enabled": False, "doorbell": True, "utilities": True, "fridge": True}},
        })
        summary = viper_health.critical_workflow_status(
            config,
            diag={
                "ha_listener": {"connected": True, "critical_health_status": "ok", "last_host": "ha:8123"},
                "ha_connection": {"checked": True, "ok": True, "message": "ok"},
                "fridge_sensor_health": {"checked": True, "ok": True, "message": "ok"},
                "ffmpeg": {"available": True},
            },
        )

        route = next(item for item in summary["items"] if item["name"] == "Fridge chime route")
        self.assertEqual(summary["overall"], "SUSPICIOUS")
        self.assertEqual(route["status"], "SUSPICIOUS")
        self.assertIn("intentionally quiet", route["message"])

    def test_diagnostics_text_includes_critical_workflows_and_recovery_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            viper_health.record_health_event(
                "smartthings_reload",
                "ok",
                "Reloaded refrigerator SmartThings.",
                path=data_dir / viper_health.HEALTH_JOURNAL_FILE,
            )
            with patch.object(cfg, "DATA_DIR", data_dir), patch.object(diagnostics, "ffmpeg_status", return_value={"available": True, "configured": "ffmpeg", "resolved": "ffmpeg"}):
                diag = diagnostics.collect_diagnostics(
                    cfg.validate_and_normalize_config({
                        "ha_ip": "192.168.4.49",
                        "ha_token": "token",
                        "speakers": {"Entry": {"id": "media_player.entry", "enabled": True, "fridge": True}},
                    }),
                    ha_listener_status={"connected": True, "critical_health_status": "ok", "last_host": "ha:8123"},
                    ha_connection={"checked": True, "ok": True, "message": "ok"},
                )
                text = diagnostics.health_summary_text(diag)

        self.assertIn("Critical workflow canaries:", text)
        self.assertIn("Critical workflows:", text)
        self.assertIn("Recent health recovery journal:", text)
        self.assertIn("Reloaded refrigerator SmartThings.", text)

    def test_diagnostics_health_summary_splits_active_and_historical_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "viper_last_crash.txt").write_text("active crash", encoding="utf-8")
            (data_dir / "viper_last_crash.resolved.20260517_131116.txt").write_text("resolved crash", encoding="utf-8")
            (data_dir / "viper_full_debug.log").write_text(
                "\n".join([
                    "2026-05-17 10:00:00,000 [INFO] [ALEXA PLAY SKIP - media_player.test]: Alexa uses announce, not direct media playback.",
                    "2026-05-17 10:01:00,000 [INFO] [DOORBELL TIMING] trace=x ignored_disarmed",
                    "2026-05-17 10:02:00,000 [WARNING] [HA LISTENER] connection failed: no close frame received or sent",
                ]),
                encoding="utf-8",
            )

            with patch.object(cfg, "DATA_DIR", data_dir), patch.object(diagnostics, "ffmpeg_status", return_value={"available": True, "configured": "ffmpeg", "resolved": "ffmpeg"}):
                diag = diagnostics.collect_diagnostics(
                    cfg.validate_and_normalize_config({"ha_ip": "192.168.4.49", "ha_token": "token", "speakers": {"Kitchen": {"id": "media_player.kitchen"}}}),
                    ha_listener_status={"connected": True, "last_error": ""},
                )

        self.assertEqual(diag["health"]["status"], "attention")
        self.assertTrue(any("Active crash report" in item for item in diag["health"]["active_issues"]))
        self.assertTrue(any("Resolved crash archive" in item for item in diag["health"]["stale_history"]))
        self.assertTrue(any("close-frame warning" in item for item in diag["health"]["stale_history"]))
        self.assertTrue(any("ALEXA PLAY SKIP" in item for item in diag["health"]["normal_noise"]))
        self.assertTrue(diag["health"]["log_rotation"]["enabled"])

    def test_diagnostics_text_leads_with_no_active_issues_when_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "viper_full_debug.log").write_text("2026-05-17 10:00:00,000 [INFO] all good", encoding="utf-8")
            with patch.object(cfg, "DATA_DIR", data_dir), patch.object(diagnostics, "ffmpeg_status", return_value={"available": True, "configured": "ffmpeg", "resolved": "ffmpeg"}):
                diag = diagnostics.collect_diagnostics(
                    cfg.validate_and_normalize_config({"ha_ip": "192.168.4.49", "ha_token": "token", "speakers": {"Kitchen": {"id": "media_player.kitchen"}}}),
                    ha_listener_status={"connected": True, "last_error": ""},
                    ha_connection={"checked": True, "ok": True, "message": "ok"},
                    ha_health={"checked": True, "ok": True, "state": "healthy", "message": "ok"},
                )
                text = diagnostics.diagnostics_text(diag)

        self.assertEqual(diag["health"]["status"], "ok")
        self.assertIn("Active issues:\nNone detected.", text)
        self.assertIn("Log rotation:", text)

    def test_first_run_assistant_helpers_are_safe_without_virtualbox(self):
        with patch.object(main.shutil, "which", return_value=None), patch.object(main.Path, "exists", return_value=False):
            self.assertEqual(main.find_vboxmanage(), "")
            status = main.get_virtualbox_status()
        self.assertFalse(status["installed"])
        self.assertIn("not found", status["message"].lower())

    def test_find_ha_with_token_chains_into_entity_discovery(self):
        calls = []

        class FakeSetupDialog:
            ha_token_txt = type("Token", (), {"GetValue": lambda _self: "token"})()
            ha_ip_txt = type("Text", (), {"SetValue": lambda _self, value: calls.append(("ha_ip", value))})()
            ha_port_txt = type("Text", (), {"SetValue": lambda _self, value: calls.append(("ha_port", value))})()
            status_txt = type("Status", (), {"SetValue": lambda _self, value: calls.append(("status", value))})()

            def _settings(self):
                return {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"}

            def _refresh_derived_doorbell_preview(self):
                calls.append(("refresh", True))

            def _set_busy(self, busy):
                calls.append(("busy", busy))

            def _run_discovery_test(self, settings):
                calls.append(("discover", settings["ha_ip"]))

        fake = FakeSetupDialog()
        with patch.object(setup_wizard, "safe_submit", side_effect=lambda func, *args: func(*args)):
            main.HomeAssistantSetupDialog._finish_find_ha(
                fake,
                {"ok": True, "ha_ip": "192.168.4.49", "ha_port": "8123", "auth_ok": True},
            )

        self.assertIn(("discover", "192.168.4.49"), calls)
        self.assertNotIn(("busy", False), calls)

    def test_find_ha_bad_token_does_not_chain_into_discovery(self):
        calls = []

        class FakeSetupDialog:
            ha_token_txt = type("Token", (), {"GetValue": lambda _self: "bad-token"})()
            ha_ip_txt = type("Text", (), {"SetValue": lambda _self, value: calls.append(("ha_ip", value))})()
            ha_port_txt = type("Text", (), {"SetValue": lambda _self, value: calls.append(("ha_port", value))})()
            status_txt = type("Status", (), {"SetValue": lambda _self, value: calls.append(("status", value))})()

            def _settings(self):
                return {"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "bad-token"}

            def _refresh_derived_doorbell_preview(self):
                calls.append(("refresh", True))

            def _set_busy(self, busy):
                calls.append(("busy", busy))

            def _run_discovery_test(self, settings):
                calls.append(("discover", settings["ha_ip"]))

        fake = FakeSetupDialog()
        with patch.object(main, "safe_submit", side_effect=lambda func, *args: func(*args)):
            main.HomeAssistantSetupDialog._finish_find_ha(
                fake,
                {"ok": True, "ha_ip": "192.168.4.49", "ha_port": "8123", "auth_ok": False, "auth_error": "bad_token"},
            )

        self.assertNotIn(("discover", "192.168.4.49"), calls)
        self.assertIn(("busy", False), calls)
        self.assertTrue(any("rejected the token" in value for key, value in calls if key == "status"))

    def test_official_setup_links_include_home_assistant_install(self):
        self.assertIn("home-assistant.io/installation/windows", main.OFFICIAL_LINKS["ha_windows"])
        self.assertIn("virtualbox.org", main.OFFICIAL_LINKS["virtualbox"])

    def test_winget_status_missing_is_clear(self):
        with patch.object(main.shutil, "which", return_value=None):
            status = main.get_winget_status()
        self.assertFalse(status["installed"])
        self.assertIn("winget was not found", status["message"])

    def test_ha_vm_platform_rejects_arm_for_auto_install(self):
        with patch.object(main.platform, "machine", return_value="ARM64"):
            status = main.get_ha_vm_platform_status()
            result = main.install_virtualbox_with_winget()
        self.assertFalse(status["supported"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["unsupported_platform"])
        self.assertIn("not supported", result["message"])

    def test_ha_vm_ram_normalization_clamps_values(self):
        self.assertEqual(main.normalize_ha_vm_ram_mb("bad"), 4096)
        self.assertEqual(main.normalize_ha_vm_ram_mb(1024), 2048)
        self.assertEqual(main.normalize_ha_vm_ram_mb(32768), 16384)
        self.assertEqual(main.normalize_ha_vm_ram_mb(6144), 6144)

    def test_ha_vm_disk_normalization_clamps_values(self):
        self.assertEqual(main.normalize_ha_vm_disk_gb("bad"), 32)
        self.assertEqual(main.normalize_ha_vm_disk_gb(8), 16)
        self.assertEqual(main.normalize_ha_vm_disk_gb(512), 256)
        self.assertEqual(main.normalize_ha_vm_disk_gb(64), 64)

    def test_latest_haos_asset_prefers_haos_ova_zip(self):
        fake_response = type(
            "Response",
            (),
            {
                "raise_for_status": lambda _self: None,
                "json": lambda _self: {
                    "tag_name": "17.1",
                    "assets": [
                        {"name": "haos_generic-aarch64-17.1.img.xz", "browser_download_url": "bad", "size": 10},
                        {"name": "haos_ova-17.1.vdi.zip", "browser_download_url": "https://example.test/haos.zip", "size": 20},
                    ],
                },
            },
        )()
        with patch.object(main.requests, "get", return_value=fake_response):
            asset = main.get_latest_haos_virtualbox_asset()
        self.assertEqual(asset["name"], "haos_ova-17.1.vdi.zip")
        self.assertEqual(asset["url"], "https://example.test/haos.zip")

    def test_create_ha_vm_from_vdi_uses_expected_virtualbox_settings(self):
        calls = []

        def fake_run_vbox(args, timeout=120):
            calls.append(args)
            if args == ["list", "bridgedifs"]:
                return "Name: Wi-Fi\nStatus: Up\n"
            return ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(main, "_run_vbox", side_effect=fake_run_vbox):
            main._create_ha_vm_from_vdi(Path(tmp) / "haos.vdi", ram_mb=6144)

        flattened = [" ".join(call) for call in calls]
        self.assertTrue(any("--memory 6144" in call for call in flattened))
        self.assertTrue(any("--cpus 2" in call for call in flattened))
        self.assertTrue(any("--firmware efi" in call for call in flattened))
        self.assertTrue(any("--nic1 bridged" in call for call in flattened))
        self.assertTrue(any("--hostiocache on" in call for call in flattened))

    def test_install_ha_vm_from_vdi_resizes_disk_before_attach(self):
        calls = []

        def fake_run_vbox(args, timeout=120, progress=None):
            calls.append(args)
            if args == ["list", "vms"]:
                return ""
            if args == ["list", "bridgedifs"]:
                return "Name: Wi-Fi\nStatus: Up\n"
            return ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(main, "_run_vbox_progress", side_effect=fake_run_vbox), patch.object(main, "_run_vbox", side_effect=fake_run_vbox):
            vdi = Path(tmp) / "haos.vdi"
            vdi.write_text("fake", encoding="utf-8")
            result = main.install_home_assistant_vm_from_image(vdi, ram_mb=6144, disk_gb=64)

        flattened = [" ".join(str(part) for part in call) for call in calls]
        self.assertTrue(result["ok"])
        self.assertTrue(any("modifymedium disk" in call and "--resize 65536" in call for call in flattened))
        self.assertTrue(any("--memory 6144" in call for call in flattened))

    def test_ha_install_preflight_summary_is_plain_english(self):
        with patch.object(main, "get_ha_vm_platform_status", return_value={"supported": True, "message": "Automatic install is supported."}), \
             patch.object(main, "get_virtualbox_status", return_value={"installed": True, "version": "7.2.8", "message": "VirtualBox found."}), \
             patch.object(main, "get_windows_virtualization_status", return_value={"is_windows": True, "needs_attention": True, "message": "Windows hypervisor features appear to be enabled."}), \
             patch.object(main, "get_ha_vm_drive_space_status", return_value={"ok": True, "message": "Drive space: 100 GB free."}):
            summary = main.build_ha_install_preflight_summary({"ram_mb": 6144, "disk_gb": 64})

        self.assertTrue(summary["ok"])
        self.assertTrue(summary["drive_ok"])
        self.assertIn("RAM for Home Assistant: 6144 MB", summary["message"])
        self.assertIn("Disk space for Home Assistant: 64 GB", summary["message"])
        self.assertIn("first boot can take up to 25 minutes", summary["message"])
        self.assertIn("Continue with these settings", summary["message"])

    def test_support_bundle_redacts_secrets(self):
        config = cfg.validate_and_normalize_config(
            {
                "ha_token": "super-secret-ha-token",
                "gemini_api_key": "secret-gemini-key",
                "pushover_user_key": "secret-push-user",
                "pushover_api_token": "secret-push-token",
                "mqtt_password": "secret-mqtt-password",
                "rtsp_front": "rtsp://user:secret-rtsp-password@192.168.1.50:8554/front_live",
                "front_camera_id": "ring-front-camera-id",
                "ring_topic_root": "ring-location-id",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = diagnostics.create_support_bundle(
                config,
                setup_summary="Setup summary with token=super-secret-ha-token",
                setup_events=[{"event": "entity_discovery_finish", "message": "done", "ha_token": "super-secret-ha-token"}],
                last_setup_status="Last status with gemini_api_key=secret-gemini-key",
                output_dir=tmp,
            )
            with zipfile.ZipFile(result["path"], "r") as zf:
                names = zf.namelist()
                combined = "\n".join(zf.read(name).decode("utf-8", errors="ignore") for name in zf.namelist())

        self.assertNotIn("super-secret-ha-token", combined)
        self.assertNotIn("secret-gemini-key", combined)
        self.assertNotIn("secret-push-user", combined)
        self.assertNotIn("secret-push-token", combined)
        self.assertNotIn("secret-mqtt-password", combined)
        self.assertNotIn("secret-rtsp-password", combined)
        self.assertNotIn("ring-front-camera-id", combined)
        self.assertIn("setup/setup_summary.txt", names)
        self.assertIn("setup/setup_events.json", names)
        self.assertIn("setup/last_setup_status.txt", names)
        self.assertIn("[REDACTED]", combined)

    def test_support_email_draft_is_addressed_and_redacted(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        url = main.ViperDashboard._support_email_url(fake, r"C:\temp\viper_support_bundle.zip")

        self.assertIn("mailto:ckadlik%40gmail.com", url.replace("@", "%40"))
        self.assertIn("Viper%20Vision%20Support%20Report", url)
        self.assertIn("viper_support_bundle.zip", url)
        self.assertNotIn("token", url.lower())

    def test_setup_event_logging_redacts_secrets(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.setup_events = []
        fake.last_setup_status = ""
        main.ViperDashboard.record_setup_event(
            fake,
            "entity_discovery_finish",
            "token=secret-token-value",
            ha_token="secret-token-value",
            entity_count=12,
        )

        event = fake.setup_events[-1]
        self.assertEqual(event["event"], "entity_discovery_finish")
        self.assertEqual(event["entity_count"], 12)
        self.assertNotIn("secret-token-value", str(event))
        self.assertIn("[REDACTED]", str(event))

    def test_installer_metadata_is_v12_and_help_is_packaged(self):
        root = Path(__file__).resolve().parents[1]
        iss = (root / "ViperVision.iss").read_text(encoding="utf-8")
        spec = (root / "ViperVision.spec").read_text(encoding="utf-8")
        self.assertIn('#define MyAppVersion "1.2.4"', iss)
        self.assertIn('OutputBaseFilename=ViperVision-v{#MyAppVersion}-Setup', iss)
        self.assertIn('("help", "help")', spec)
        self.assertIn('("watch_ha_health.ps1", ".")', spec)

    def test_crash_report_formatter_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            crash_path = Path(tmp) / "crash.txt"
            with patch.object(main, "CRASH_LOG_PATH", crash_path), patch.object(main.logging, "critical"):
                try:
                    raise RuntimeError("diagnostic crash test")
                except RuntimeError:
                    exc_type, exc_value, exc_tb = main.sys.exc_info()
                    text = main._write_crash_report(exc_type, exc_value, exc_tb, source="test")
            saved = crash_path.read_text(encoding="utf-8")
        self.assertIn("diagnostic crash test", text)
        self.assertIn("diagnostic crash test", saved)

    def test_help_files_exist_for_f1_topics(self):
        root = Path(__file__).resolve().parents[1]
        for name in [
            "index.html",
            "ha-install.html",
            "setup.html",
            "ring-setup.html",
            "scenarios.html",
            "tts.html",
            "speakers.html",
            "vacuum.html",
            "troubleshooting.html",
            "style.css",
        ]:
            self.assertTrue((root / "help" / name).exists(), name)

    def test_help_docs_match_current_product_navigation(self):
        root = Path(__file__).resolve().parents[1]
        combined = "\n".join(path.read_text(encoding="utf-8") for path in (root / "help").glob("*.html"))
        self.assertIn("Home Assistant tab", combined)
        self.assertIn("Doorbell Vision", combined)
        self.assertIn("Speakers and Audio", combined)
        self.assertIn("Home Devices", combined)
        self.assertIn("Diagnostics", combined)
        self.assertIn("About Viper Vision And Data Folders", combined)
        self.assertNotIn("Open Utilities, then Home Assistant Setup", combined)
        self.assertNotIn("Viper does not install Home Assistant, VirtualBox, Mosquitto, or ring-mqtt automatically.", combined)

    def test_setup_wizard_is_documented_and_available(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8")
        setup_status_text = (root / "viper_ui_setup_status.py").read_text(encoding="utf-8")
        setup_text = (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")
        combined_text = main_text + "\n" + setup_status_text + "\n" + setup_text
        setup_help = (root / "help" / "setup.html").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn("class ViperSetupWizardDialog", setup_text)
        self.assertIn("Open Setup Wizard", combined_text)
        self.assertIn("Test Everything", combined_text)
        self.assertEqual(combined_text.count("Test Front Camera Now"), 3)
        self.assertEqual(combined_text.count("Test Back Camera Now"), 3)
        self.assertNotIn('label="Test Front Camera"', combined_text)
        self.assertNotIn('label="Test Back Camera"', combined_text)
        self.assertIn("Change Doorbell Triggers", combined_text)
        self.assertIn("Change Camera Streams", combined_text)
        self.assertIn("Front selected trigger", combined_text)
        self.assertIn("Front live stream", combined_text)
        self.assertNotIn("camera candidate:", combined_text)
        self.assertNotIn("possible Home Assistant camera entity", combined_text)
        self.assertIn("Continue To {next_title}", combined_text)
        self.assertIn("self.btn_next.Show(next_available)", combined_text)
        self.assertIn("def _page_completion_status", combined_text)
        self.assertIn("def _configured_doorbell_trigger_count", combined_text)
        self.assertIn('label="Save Selected Doorbell Triggers"', combined_text)
        self.assertIn("self.wizard_front_trigger_choice = wx.ComboBox", combined_text)
        self.assertIn("self.wizard_back_trigger_choice = wx.ComboBox", combined_text)
        self.assertIn("def on_save_wizard_doorbell_triggers", combined_text)
        self.assertIn('label="Save Selected Camera Streams"', combined_text)
        self.assertIn("self.wizard_front_stream_choice = wx.ComboBox", combined_text)
        self.assertIn("self.wizard_back_stream_choice = wx.ComboBox", combined_text)
        self.assertIn("def on_save_wizard_camera_streams", combined_text)
        self.assertIn("Do not use a camera stream for this door", combined_text)
        self.assertIn('label="Test Front Doorbell Camera"', combined_text)
        self.assertIn('label="Test Back Doorbell Camera"', combined_text)
        self.assertIn('label="Test Checked Speakers"', combined_text)
        self.assertIn("def on_test_wizard_camera", combined_text)
        self.assertIn("def on_test_wizard_speakers", combined_text)
        wizard_text = setup_text.split("class ViperSetupWizardDialog", 1)[1]
        self.assertNotIn("Advanced Manual Setup", wizard_text)
        self.assertNotIn("btn_advanced", wizard_text)
        self.assertNotIn("show_home_assistant_setup", wizard_text)
        self.assertIn('label="Check This PC And Home Assistant"', wizard_text)
        self.assertIn('label="Install VirtualBox"', wizard_text)
        self.assertIn('label="Install Home Assistant"', wizard_text)
        self.assertIn('label="Start Or Wait For Home Assistant"', wizard_text)
        self.assertIn('label="Open Home Assistant Account Setup"', wizard_text)
        self.assertIn('label="Open Home Assistant Token Page"', wizard_text)
        self.assertIn("Home Assistant IP or host", combined_text)
        self.assertIn("Home Assistant long-lived access token", combined_text)
        self.assertIn("def on_find_home_assistant", combined_text)
        self.assertIn("Connect And Discover Devices", combined_text)
        self.assertIn("Home Assistant install is part of this wizard now", combined_text)
        self.assertNotIn("owner.show_new_user_setup_assistant()", wizard_text)
        self.assertIn("Recommended: Follow The Setup Wizard", setup_help)
        self.assertIn("The Continue button for the next page only appears after the current step is ready", setup_help)
        self.assertIn("The normal Ring integration in Home Assistant provides these trigger entities", setup_help)
        self.assertIn("The **Home Assistant** tab is the recommended beginner path", readme)

    def test_first_run_assistant_continue_returns_to_setup_wizard_not_advanced_dialog(self):
        class FakeOwner:
            def __init__(self):
                self._ha_server_assistant_dialog = None
                self.opened_wizard = 0
                self.opened_advanced = 0

            def show_initial_setup_assistant(self):
                self.opened_wizard += 1

            def show_home_assistant_setup(self, *args, **kwargs):
                self.opened_advanced += 1

        fake = main.HomeAssistantFirstRunAssistantDialog.__new__(main.HomeAssistantFirstRunAssistantDialog)
        owner = FakeOwner()
        owner._ha_server_assistant_dialog = fake
        fake.parent = owner
        fake._destroyed = False
        fake.destroyed = False
        fake.Destroy = lambda: setattr(fake, "destroyed", True)

        with patch.object(main.wx, "CallAfter", lambda func, *args, **kwargs: func(*args, **kwargs)):
            main.HomeAssistantFirstRunAssistantDialog.on_continue(fake, None)

        self.assertEqual(owner.opened_wizard, 1)
        self.assertEqual(owner.opened_advanced, 0)
        self.assertTrue(fake.destroyed)

    def test_setup_wizard_install_home_assistant_stays_in_wizard(self):
        class FakeButton:
            def __init__(self):
                self.enabled = True
                self.label = "Check This PC And Home Assistant"
                self.name = self.label
                self.focused = False

            def Enable(self, value):
                self.enabled = bool(value)

            def SetLabel(self, value):
                self.label = value

            def SetName(self, value):
                self.name = value

            def SetFocusFromKbd(self):
                self.focused = True

        class FakeOwner:
            def __init__(self):
                self._setup_wizard_dialog = None
                self.opened = 0

            def show_new_user_setup_assistant(self):
                self.opened += 1

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        owner = FakeOwner()
        owner._setup_wizard_dialog = fake
        fake.parent = owner
        fake.PAGES = main.ViperSetupWizardDialog.PAGES
        fake.page_index = 0
        fake.btn_wizard_check_pc = FakeButton()
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)
        fake._render = lambda: None

        main.ViperSetupWizardDialog.on_install_home_assistant(fake, None)

        self.assertEqual(owner.opened, 0)
        self.assertEqual(fake.PAGES[fake.page_index]["action"], "ha_connect")
        self.assertTrue(fake.btn_wizard_check_pc.focused)
        self.assertIn("Home Assistant install is part of this wizard now", fake.status[-1])

    def test_advanced_setup_install_home_assistant_button_opens_assistant(self):
        class FakeButton:
            def __init__(self):
                self.enabled = True
                self.label = "Install Home Assistant On This PC"
                self.name = self.label

            def Enable(self, value):
                self.enabled = bool(value)

            def SetLabel(self, value):
                self.label = value

            def SetName(self, value):
                self.name = value

        class FakeOwner:
            def __init__(self):
                self._ha_setup_dialog = None
                self.opened = 0

            def show_new_user_setup_assistant(self):
                self.opened += 1

        fake = main.HomeAssistantSetupDialog.__new__(main.HomeAssistantSetupDialog)
        owner = FakeOwner()
        owner._ha_setup_dialog = fake
        fake.parent = owner
        fake.btn_install_ha = FakeButton()
        fake.events = []
        fake.hidden = False
        fake.destroyed = False
        fake._record_setup_event = lambda event, message, **details: fake.events.append((event, message))
        fake._set_setup_status = lambda message, announce=False: fake.events.append(("status", message))
        fake.Hide = lambda: setattr(fake, "hidden", True)
        fake.Show = lambda value=True: setattr(fake, "hidden", not value)
        fake.Destroy = lambda: setattr(fake, "destroyed", True)

        with patch.object(main.wx, "CallLater", lambda _ms, func, *args, **kwargs: func(*args, **kwargs)):
            main.HomeAssistantSetupDialog.on_install_home_assistant_from_setup(fake, None)

        self.assertEqual(owner.opened, 1)
        self.assertIsNone(owner._ha_setup_dialog)
        self.assertTrue(fake.hidden)
        self.assertTrue(fake.destroyed)
        self.assertEqual(fake.btn_install_ha.label, "Opening Home Assistant Installer")
        self.assertFalse(fake.btn_install_ha.enabled)

    def test_setup_wizard_critical_buttons_are_bound_to_handlers(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")
        required_bindings = [
            "self.btn_find_ha_wizard.Bind(wx.EVT_BUTTON, self.on_find_home_assistant)",
            "self.btn_wizard_check_pc.Bind(wx.EVT_BUTTON, self.on_wizard_check_pc)",
            "self.btn_wizard_install_vbox.Bind(wx.EVT_BUTTON, self.on_wizard_install_virtualbox)",
            "self.btn_wizard_install_ha.Bind(wx.EVT_BUTTON, self.on_wizard_install_home_assistant_vm)",
            "self.btn_wizard_start_ha.Bind(wx.EVT_BUTTON, self.on_wizard_start_home_assistant_vm)",
            "self.btn_wizard_open_ha.Bind(wx.EVT_BUTTON, self.on_wizard_open_home_assistant)",
            "self.btn_wizard_open_token.Bind(wx.EVT_BUTTON, self.on_wizard_open_token_page)",
            "self.btn_save_wizard_triggers.Bind(wx.EVT_BUTTON, self.on_save_wizard_doorbell_triggers)",
            "self.btn_save_wizard_streams.Bind(wx.EVT_BUTTON, self.on_save_wizard_camera_streams)",
            'self.btn_test_wizard_front_camera.Bind(wx.EVT_BUTTON, lambda event: self.on_test_wizard_camera(event, "front"))',
            'self.btn_test_wizard_back_camera.Bind(wx.EVT_BUTTON, lambda event: self.on_test_wizard_camera(event, "back"))',
            "self.btn_test_wizard_speakers.Bind(wx.EVT_BUTTON, self.on_test_wizard_speakers)",
            "self.btn_action.Bind(wx.EVT_BUTTON, self.on_action)",
            "self.btn_next.Bind(wx.EVT_BUTTON, self.on_next)",
            "self.btn_save_wizard_speakers.Bind(wx.EVT_BUTTON, self.on_save_wizard_speakers)",
        ]
        for binding in required_bindings:
            self.assertIn(binding, main_text)
        self.assertIn("def _start_direct_home_assistant_setup", main_text)
        self.assertIn("def _start_wizard_ring_mqtt_setup", main_text)
        self.assertIn("def _start_wizard_live_stream_discovery", main_text)
        self.assertIn("def _start_wizard_speaker_discovery", main_text)

    def test_setup_wizard_saves_user_selected_doorbell_triggers(self):
        class Choice:
            def __init__(self, selection):
                self.selection = selection

            def GetSelection(self):
                return self.selection

        class Parent:
            def __init__(self):
                self.config = {
                    "rtsp_front": "rtsp://ha:8554/front",
                    "rtsp_back": "rtsp://ha:8554/back",
                    "doorbell_triggers": {
                        "front": {"rtsp_url": "rtsp://ha:8554/front"},
                        "back": {"rtsp_url": "rtsp://ha:8554/back"},
                    },
                }
                self.saved = 0
                self.refreshed = 0

            def save_config(self):
                self.saved += 1

            def refresh_setup_checklist(self):
                self.refreshed += 1

            def build_setup_checklist_summary(self):
                return "summary"

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake._wizard_doorbell_trigger_choices = [
            {"entity_id": "binary_sensor.front_door_ding"},
            {"entity_id": "event.back_door_ding"},
        ]
        fake.wizard_front_trigger_choice = Choice(0)
        fake.wizard_back_trigger_choice = Choice(1)
        fake._session_completed_actions = set()
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)
        fake._render = lambda: None

        main.ViperSetupWizardDialog.on_save_wizard_doorbell_triggers(fake, None)

        triggers = fake.parent.config["doorbell_triggers"]
        self.assertEqual(triggers["front"]["trigger_entity_id"], "binary_sensor.front_door_ding")
        self.assertEqual(triggers["back"]["trigger_entity_id"], "event.back_door_ding")
        self.assertTrue(triggers["front"]["enabled"])
        self.assertTrue(triggers["back"]["enabled"])
        self.assertEqual(fake.parent.saved, 1)
        self.assertEqual(fake.parent.refreshed, 1)
        self.assertIn("doorbells", fake._session_completed_actions)

    def test_setup_wizard_rejects_duplicate_doorbell_trigger_selection(self):
        class Choice:
            def GetSelection(self):
                return 0

        class Parent:
            config = {"doorbell_triggers": {}}

            def build_setup_checklist_summary(self):
                return "summary"

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake._wizard_doorbell_trigger_choices = [{"entity_id": "binary_sensor.same_ding"}]
        fake.wizard_front_trigger_choice = Choice()
        fake.wizard_back_trigger_choice = Choice()
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)

        main.ViperSetupWizardDialog.on_save_wizard_doorbell_triggers(fake, None)

        self.assertIn("cannot be the same entity", fake.status[-1])

    def test_setup_wizard_saves_user_selected_camera_streams(self):
        class Choice:
            def __init__(self, selection):
                self.selection = selection

            def GetSelection(self):
                return self.selection

        class Parent:
            def __init__(self):
                self.config = {
                    "doorbell_triggers": {
                        "front": {"trigger_entity_id": "binary_sensor.front_door_ding"},
                        "back": {"trigger_entity_id": "binary_sensor.back_door_ding"},
                    }
                }
                self.saved = 0
                self.refreshed = 0

            def save_config(self):
                self.saved += 1

            def refresh_setup_checklist(self):
                self.refreshed += 1

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake._wizard_stream_choices = [
            None,
            {
                "name": "front_live",
                "rtsp_url": "rtsp://ha:8554/front_live",
                "stream": {"camera_id": "front123", "topic": "ring/location/camera/front123/info/state"},
            },
            {
                "name": "back_live",
                "rtsp_url": "rtsp://ha:8554/back_live",
                "stream": {"camera_id": "back456", "topic": "ring/location/camera/back456/info/state"},
            },
        ]
        fake.wizard_front_stream_choice = Choice(1)
        fake.wizard_back_stream_choice = Choice(2)
        fake._session_completed_actions = set()
        fake._wizard_saved_stream_urls = set()
        fake._wizard_camera_test_status = {}
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)
        fake._render = lambda: None

        main.ViperSetupWizardDialog.on_save_wizard_camera_streams(fake, None)

        self.assertEqual(fake.parent.config["rtsp_front"], "rtsp://ha:8554/front_live")
        self.assertEqual(fake.parent.config["rtsp_back"], "rtsp://ha:8554/back_live")
        self.assertEqual(fake.parent.config["doorbell_triggers"]["front"]["rtsp_url"], "rtsp://ha:8554/front_live")
        self.assertEqual(fake.parent.config["doorbell_triggers"]["back"]["rtsp_url"], "rtsp://ha:8554/back_live")
        self.assertEqual(fake.parent.config["doorbell_triggers"]["front"]["camera_id"], "front123")
        self.assertEqual(fake.parent.config["doorbell_triggers"]["back"]["camera_id"], "back456")
        self.assertEqual(fake.parent.saved, 1)
        self.assertEqual(fake.parent.refreshed, 1)
        self.assertIn("live_streams", fake._session_completed_actions)

    def test_setup_wizard_rejects_duplicate_camera_stream_selection(self):
        class Choice:
            def GetSelection(self):
                return 1

        class Parent:
            config = {"doorbell_triggers": {}}

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake._wizard_stream_choices = [
            None,
            {"name": "same_live", "rtsp_url": "rtsp://ha:8554/same_live", "stream": {}},
        ]
        fake.wizard_front_stream_choice = Choice()
        fake.wizard_back_stream_choice = Choice()
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)

        main.ViperSetupWizardDialog.on_save_wizard_camera_streams(fake, None)

        self.assertIn("cannot be the same stream", fake.status[-1])

    def test_setup_wizard_camera_test_reports_passed_stream(self):
        class Parent:
            config = {
                "rtsp_front": "rtsp://ha:8554/front_live",
                "doorbell_triggers": {"front": {"rtsp_url": "rtsp://ha:8554/front_live"}},
            }

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake._wizard_camera_test_status = {}
        fake._wizard_saved_stream_urls = set()
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)
        fake._render = lambda: None
        fake._set_busy = lambda busy: None
        fake._stream_name_from_rtsp_url = lambda url: "front_live"

        main.ViperSetupWizardDialog._finish_wizard_camera_test(
            fake,
            "front",
            {"ok": True, "rtsp_url": "rtsp://ha:8554/front_live", "frame": r"C:\frame.jpg", "elapsed": 1.2},
        )

        self.assertIn("Front doorbell camera test passed", fake.status[-1])
        self.assertIn("saved and tested successfully", fake.status[-1])
        self.assertIn("rtsp://ha:8554/front_live", fake._wizard_saved_stream_urls)

    def test_setup_wizard_tests_checked_speakers(self):
        class Check:
            def __init__(self, value=True):
                self._value = value
                self._target = {"name": "Kitchen", "id": "media_player.kitchen", "type": "ha"}

            def IsEnabled(self):
                return True

            def GetValue(self):
                return self._value

            @property
            def _viper_speaker_target(self):
                return self._target

        class Parent:
            config = {"speakers": {}}

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake._wizard_speaker_checks = [Check()]
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)
        fake.finished = []
        fake._finish_wizard_speaker_tests = lambda results, source: fake.finished.append((results, source))

        with patch.object(setup_wizard, "safe_submit", lambda func, *args, **kwargs: func(*args, **kwargs)), \
             patch.object(main.wx, "CallAfter", lambda func, *args, **kwargs: func(*args, **kwargs)), \
             patch.object(main.audio, "announce_specific_speaker") as announce:
            main.ViperSetupWizardDialog.on_test_wizard_speakers(fake, None)

        announce.assert_called_once_with("ha", "media_player.kitchen", "Viper speaker setup test.")
        self.assertEqual(fake.finished[0][1], "checked")

    def test_setup_wizard_speaker_test_finish_marks_complete_when_routes_saved(self):
        class Parent:
            config = {
                "speakers": {
                    "Kitchen": {
                        "enabled": True,
                        "doorbell": True,
                        "utilities": True,
                        "fridge": True,
                    }
                }
            }

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake._session_completed_actions = set()
        fake.status = []
        fake._set_step_status = lambda message, announce=False: fake.status.append(message)
        fake._render = lambda: None

        main.ViperSetupWizardDialog._finish_wizard_speaker_tests(
            fake,
            [{"name": "Kitchen", "ok": True, "message": "Test announcement sent."}],
            "saved",
        )

        self.assertIn("Speaker test finished", fake.status[-1])
        self.assertIn("speakers_voice", fake._session_completed_actions)

    def test_home_assistant_install_assistant_buttons_are_bound_to_handlers(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")
        required_buttons = [
            '("Check This PC", self.on_check_pc',
            '("Install VirtualBox With Winget", self.on_install_virtualbox_winget',
            '("Optimize Windows For VirtualBox", self.on_optimize_windows_virtualbox',
            '("Download And Install Home Assistant VM", self.on_download_install_ha_vm',
            '("Choose Downloaded HA OS Image", self.on_choose_haos_image',
            '("Start Home Assistant VM", self.on_start_ha_vm',
            '("Find Home Assistant", self.on_find_ha',
            '("Open Home Assistant", self.on_open_found_ha',
            '("Continue To Viper Setup", self.on_continue',
        ]
        for button in required_buttons:
            self.assertIn(button, main_text)

    def test_home_assistant_setup_includes_safe_virtualbox_optimization_controls(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")
        ha_vm_text = (root / "viper_ha_vm.py").read_text(encoding="utf-8")
        delegate_text = (root / "viper_ha_vm_delegates.py").read_text(encoding="utf-8")
        self.assertIn("def optimize_windows_for_virtualbox", ha_vm_text)
        self.assertIn('"optimize_windows_for_virtualbox"', delegate_text)
        self.assertIn("ha_vm_delegates.install_simple_delegates(globals(), ha_vm)", main_text)
        self.assertIn("def on_wizard_optimize_windows_virtualbox", main_text)
        self.assertIn("def on_optimize_windows_virtualbox", main_text)
        self.assertIn("WSL2, Docker Desktop, Windows Sandbox", main_text)
        self.assertIn("WSL2, Docker Desktop, Windows Sandbox", ha_vm_text)
        self.assertIn("wx.MessageDialog", main_text)
        self.assertIn("is_windows_admin()", ha_vm_text)

    def test_home_assistant_address_recovery_updates_saved_ip(self):
        class FakeParent:
            def __init__(self):
                self.config = {
                    "ha_ip": "192.168.4.49",
                    "ha_port": "8123",
                    "ha_token": "token",
                }
                self.saved = 0

            def save_config(self):
                self.saved += 1

        fake = FakeParent()
        with mock.patch.object(main.cfg, "get_ha_settings", return_value={"ha_ip": "192.168.4.49", "ha_port": "8123", "ha_token": "token"}), \
             mock.patch.object(main.discovery, "check_ha_core_health", return_value={"ok": False, "message": "timeout"}), \
             mock.patch.object(main.discovery, "find_home_assistant", return_value={"ok": True, "ha_ip": "192.168.4.50", "ha_port": "8123", "auth_ok": True}), \
             mock.patch.object(main.cfg, "sync_globals_from_config"):
            result = main.ViperDashboard.check_and_repair_home_assistant_address(fake)

        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual(fake.config["ha_ip"], "192.168.4.50")
        self.assertEqual(fake.saved, 1)

    def test_ring_mqtt_login_find_streams_uses_setup_wizard_handler(self):
        class FakeParent:
            def __init__(self):
                self.discovery_started = 0
                self.legacy_started = 0

            def _start_wizard_live_stream_discovery(self):
                self.discovery_started += 1

            def on_find_live_rtsp_streams(self, event):
                self.legacy_started += 1

        class FakeText:
            def __init__(self):
                self.value = ""

            def SetValue(self, value):
                self.value = value

        fake = main.RingMqttLoginDialog.__new__(main.RingMqttLoginDialog)
        fake.parent = FakeParent()
        fake.status_txt = FakeText()

        main.RingMqttLoginDialog.on_find_streams(fake, None)

        self.assertEqual(fake.parent.discovery_started, 1)
        self.assertEqual(fake.parent.legacy_started, 0)
        self.assertIn("finding and testing doorbell cameras", fake.status_txt.value)

    def test_ring_mqtt_login_find_streams_uses_advanced_setup_fallback(self):
        class FakeParent:
            def __init__(self):
                self.legacy_started = 0

            def on_find_live_rtsp_streams(self, event):
                self.legacy_started += 1

        class FakeText:
            def __init__(self):
                self.value = ""

            def SetValue(self, value):
                self.value = value

        fake = main.RingMqttLoginDialog.__new__(main.RingMqttLoginDialog)
        fake.parent = FakeParent()
        fake.status_txt = FakeText()

        main.RingMqttLoginDialog.on_find_streams(fake, None)

        self.assertEqual(fake.parent.legacy_started, 1)
        self.assertIn("Ring-MQTT streams", fake.status_txt.value)

    def test_setup_wizard_page_order_matches_product_areas(self):
        titles = [page["title"] for page in main.ViperSetupWizardDialog.PAGES]
        self.assertEqual(
            titles,
            [
                "Welcome",
                "Home Assistant Connection",
                "Ring In Home Assistant",
                "Ring-MQTT Live Video",
                "Test Doorbell Cameras",
                "Confirm Doorbell Triggers",
                "Speakers And Audio",
                "AI And Speech",
                "Final Test",
                "Finish And Optional Devices",
            ],
        )
        actions = [page["action"] for page in main.ViperSetupWizardDialog.PAGES]
        self.assertIn("ring_integration", actions)
        self.assertIn("live_streams", actions)
        self.assertIn("tts", actions)
        self.assertNotIn("refrigerator_ice", actions)
        self.assertNotIn("robot_vacuum", actions)
        self.assertNotIn("ha_server", actions)

    def test_setup_wizard_resumes_to_final_test_when_core_ready(self):
        class Parent:
            def __init__(self):
                self.config = cfg.validate_and_normalize_config({
                    "ha_ip": "192.168.1.10",
                    "ha_token": "token",
                    "gemini_api_key": "gemini",
                    "rtsp_front": "rtsp://front",
                    "rtsp_back": "rtsp://back",
                    "doorbell_triggers": {
                        "front": {"trigger_entity_id": "binary_sensor.front", "rtsp_url": "rtsp://front"},
                        "back": {"trigger_entity_id": "binary_sensor.back", "rtsp_url": "rtsp://back"},
                    },
                    "speakers": {
                        "Kitchen": {"enabled": True, "doorbell": True, "utilities": True, "fridge": True}
                    },
                })

            def suggested_setup_page(self):
                return main.ViperDashboard.suggested_setup_page(self)

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake.page_index = 0
        fake.PAGES = main.ViperSetupWizardDialog.PAGES

        main.ViperSetupWizardDialog._apply_initial_resume_position(fake, fake.parent.suggested_setup_page())

        self.assertEqual(fake.PAGES[fake.page_index]["action"], "test")

    def test_setup_wizard_optional_buttons_show_mini_wizard_steps(self):
        class Parent:
            config = {}

            def build_setup_checklist_summary(self):
                return "summary"

        fake = main.ViperSetupWizardDialog.__new__(main.ViperSetupWizardDialog)
        fake.parent = Parent()
        fake.messages = []
        fake._open_product_area = lambda top, nested=None: fake.messages.append(f"opened {top} {nested}")
        fake.checklist_txt = type("Text", (), {"SetValue": lambda _self, value: fake.messages.append(value)})()

        main.ViperSetupWizardDialog.on_optional_fridge(fake, None)
        main.ViperSetupWizardDialog.on_optional_vacuum(fake, None)

        self.assertTrue(any("Mini-wizard: Refrigerator" in item for item in fake.messages))
        self.assertTrue(any("Mini-wizard: Robot vacuum" in item for item in fake.messages))

    def test_setup_confidence_summary_reports_ready_state(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({
            "ha_ip": "192.168.1.10",
            "ha_token": "token",
            "gemini_api_key": "gemini",
            "rtsp_front": "rtsp://front",
            "rtsp_back": "rtsp://back",
            "doorbell_triggers": {
                "front": {"trigger_entity_id": "binary_sensor.front", "rtsp_url": "rtsp://front"},
                "back": {"trigger_entity_id": "binary_sensor.back", "rtsp_url": "rtsp://back"},
            },
            "speakers": {
                "Kitchen": {"enabled": True, "doorbell": True, "utilities": True, "fridge": True}
            },
        })
        fake.ha_listener = type("Listener", (), {"status": lambda _self: {"connected": True}})()

        text = main.ViperDashboard.build_setup_confidence_summary(fake)

        self.assertIn("Doorbell system ready: yes", text)
        self.assertIn("Recommended next: run Test Everything", text)

    def test_setup_status_command_center_points_to_first_fix_and_optional_cards(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({
            "setup_skips": {"fridge": True},
            "speakers": {
                "Kitchen": {
                    "id": "media_player.kitchen",
                    "type": "ha",
                    "enabled": True,
                    "doorbell": True,
                    "utilities": True,
                    "fridge": True,
                }
            },
        })
        fake.ha_listener = type("Listener", (), {"status": lambda _self: {"connected": False}})()
        fake.last_setup_status = "Speaker test passed."

        with patch.object(main.cfg, "get_ha_settings", return_value={"ha_ip": "", "ha_token": "", "ha_port": "8123"}):
            next_action = main.ViperDashboard.build_setup_next_action_summary(fake)
            checklist = main.ViperDashboard.build_setup_checklist_summary(fake)

        self.assertIn("Next recommended action: Fix Home Assistant", next_action)
        self.assertIn("Last successful step: Speaker test passed.", next_action)
        self.assertIn("Fridge/freezer alerts: skipped", checklist)
        self.assertIn("Troubleshooting Recipes", checklist)

    def test_setup_status_reports_core_ready_and_exact_fix_pages(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({
            "ha_ip": "192.168.1.10",
            "ha_token": "token",
            "setup_skips": {"gemini": True, "pushover": True, "fridge": True, "vacuum": True},
            "doorbell_triggers": {
                "front": {"trigger_entity_id": "binary_sensor.front", "rtsp_url": "rtsp://front"},
                "back": {"trigger_entity_id": "binary_sensor.back", "rtsp_url": "rtsp://back"},
            },
            "speakers": {
                "Kitchen": {"id": "media_player.kitchen", "type": "ha", "enabled": True, "doorbell": True, "utilities": True, "fridge": True}
            },
        })
        fake.ha_listener = type("Listener", (), {"status": lambda _self: {"connected": True}})()

        summary = main.ViperDashboard.build_setup_next_action_summary(fake)

        self.assertIn("Core setup is ready.", summary)
        self.assertIn("Recommended next: run Test Everything", summary)
        self.assertEqual(main.ViperDashboard._setup_page_for_issue(fake, "home_assistant"), "connect")
        self.assertEqual(main.ViperDashboard._setup_page_for_issue(fake, "doorbell_triggers"), "doorbells")
        self.assertEqual(main.ViperDashboard._setup_page_for_issue(fake, "live_video"), "live_streams")
        self.assertEqual(main.ViperDashboard._setup_page_for_issue(fake, "speakers"), "speakers")

    def test_restore_optional_setup_items_clears_skips(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({"setup_skips": {"gemini": True, "fridge": True}})
        fake.events = []
        fake.messages = []
        fake.record_setup_event = lambda event, message="", **details: fake.events.append((event, details))
        fake._refresh_setup_status_controls = lambda: fake.events.append(("refresh", {}))
        fake.notify = lambda message, priority=0, speak=False: fake.messages.append(message)

        with patch.object(cfg, "save_config") as save_config:
            main.ViperDashboard.on_restore_optional_setup_items(fake, None)

        save_config.assert_called_once()
        self.assertFalse(any(fake.config["setup_skips"].values()))
        self.assertTrue(any(event[0] == "optional_setup_restored" for event in fake.events))

    def test_setup_backup_omits_secrets(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({
            "ha_ip": "192.168.4.49",
            "ha_token": "super-secret-token",
            "gemini_api_key": "gemini-secret",
            "speakers": {
                "Kitchen": {"id": "media_player.kitchen", "type": "ha", "enabled": True}
            },
        })

        backup = main.ViperDashboard._non_secret_setup_backup(fake)

        self.assertEqual(backup["config"]["ha_token"], "")
        self.assertEqual(backup["config"]["gemini_api_key"], "")
        self.assertEqual(backup["config"]["ha_ip"], "192.168.4.49")

    def test_test_everything_appends_safe_smoke_report(self):
        fake = main.ViperDashboard.__new__(main.ViperDashboard)
        fake.config = cfg.validate_and_normalize_config({})
        fake.build_setup_checklist_summary = lambda live_result=None: "Checklist"
        fake._collect_safe_smoke_results = lambda: [("Config file", True, "ok", "")]
        fake._format_safe_smoke_report = lambda results: "Smoke Test: PASS"
        fake.finished = []

        with patch.object(main.wx, "CallAfter", lambda func, *args, **kwargs: fake.finished.append(args[0])):
            main.ViperDashboard._run_test_everything(fake)

        self.assertIn("Checklist", fake.finished[0])
        self.assertIn("Smoke Test: PASS", fake.finished[0])

    def test_advanced_home_assistant_setup_uses_product_page_names(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_setup_wizard.py").read_text(encoding="utf-8")

        self.assertIn('title="Advanced Home Assistant Setup"', main_text)
        self.assertIn('"Home Assistant", "Doorbell Vision", "Ring-MQTT Advanced", "Final Checks"', main_text)
        self.assertIn('notebook.AddPage(connect_page, "Home Assistant")', main_text)
        self.assertIn('notebook.AddPage(doorbell_page, "Doorbell Vision")', main_text)
        self.assertIn('notebook.AddPage(ring_page, "Ring-MQTT Advanced")', main_text)
        self.assertIn('notebook.AddPage(finish_page, "Final Checks")', main_text)
        self.assertIn("Doorbell video analysis uses RTSP URLs", main_text)
        self.assertNotIn("Home Assistant camera snapshot entities are not live video streams", main_text)
        self.assertNotIn("Home Assistant snapshots are too stale", main_text)
        self.assertIn("Run Beginner Auto Setup", main_text)

    def test_release_checklist_exists(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "RELEASE_CHECKLIST.md").read_text(encoding="utf-8")
        self.assertIn(".\\run_tests.ps1", text)
        self.assertIn(".\\build_installer.ps1", text)
        self.assertIn(".\\smoke_installer.ps1", text)
        self.assertIn("Create Support Bundle", text)
        self.assertIn("Fresh-PC Screen Reader Acceptance Script", text)
        self.assertIn("About Viper Vision And Data Folders", text)
        self.assertNotIn("Viper does not install Home Assistant, VirtualBox, Mosquitto, or ring-mqtt automatically.", text)

    def test_about_dialog_is_available_from_diagnostics(self):
        root = Path(__file__).resolve().parents[1]
        main_text = (root / "main.pyw").read_text(encoding="utf-8") + "\n" + (root / "viper_ui_diagnostics.py").read_text(encoding="utf-8")
        self.assertIn("About Viper Vision And Data Folders", main_text)
        self.assertIn("def on_show_about", main_text)
        self.assertIn("Copy Data Folder", main_text)
        self.assertIn("Open Remote", main_text)
        self.assertIn("Support bundles redact Home Assistant tokens", main_text)

    def test_smoke_installer_script_exists(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "smoke_installer.ps1").read_text(encoding="utf-8")
        self.assertIn("ViperVision-v1.2.4-Setup.exe", text)
        self.assertIn("VIPER_CLEAN_FIRST_RUN_TEST", text)
        self.assertIn("ffmpeg.exe", text)

    def test_home_assistant_stability_scripts_exist(self):
        root = Path(__file__).resolve().parents[1]
        watch = (root / "watch_ha_health.ps1").read_text(encoding="utf-8")
        harden = (root / "harden_ha_virtualbox.ps1").read_text(encoding="utf-8")
        vm_watchdog = (root / "watch_home_assistant_vm.ps1").read_text(encoding="utf-8")
        vm_boot = (root / "start_home_assistant_vm_safe.ps1").read_text(encoding="utf-8")
        host_hardening = (root / "harden_home_assistant_virtualbox_host.ps1").read_text(encoding="utf-8")
        ha_recovery_text = (root / "viper_ha_recovery.py").read_text(encoding="utf-8")
        spec = (root / "ViperVision.spec").read_text(encoding="utf-8")

        self.assertIn("core_hung_vm_alive", watch)
        self.assertIn("4357", watch)
        self.assertIn("Refusing to harden while the VM is", harden)
        self.assertIn("--hostiocache on", harden)
        self.assertIn("UseVirtioNet", harden)
        self.assertIn("Windows Hypervisor/Hyper-V", harden)
        self.assertIn("viper_ha_recovery.py", vm_watchdog)
        self.assertIn("ViperVision.exe", vm_watchdog)
        self.assertIn("--ha-recovery-once", vm_watchdog)
        self.assertIn("--compact", vm_watchdog)
        self.assertIn("Viper HA recovery engine", vm_watchdog)
        self.assertIn("ha_watchdog_paused.txt", vm_watchdog)
        self.assertIn("ha_vm_watchdog.lock", vm_watchdog)
        self.assertIn("MinimumRunIntervalSeconds", vm_watchdog)
        self.assertIn("Skipping watchdog run", vm_watchdog)
        self.assertIn("VBoxSDS", vm_boot)
        self.assertIn("vboxsup", vm_boot)
        self.assertIn("VBoxSup.inf", vm_boot)
        self.assertIn("harden_home_assistant_virtualbox_host.ps1", vm_boot)
        self.assertIn("startvm", vm_boot)
        self.assertIn('("start_home_assistant_vm_safe.ps1", ".")', spec)
        self.assertIn('("harden_home_assistant_virtualbox_host.ps1", ".")', spec)
        self.assertIn('("viper_heat_pump_alexa.yaml", ".")', spec)
        self.assertIn("HiberbootEnabled", host_hardening)
        self.assertIn("VBoxNetLwf.inf", host_hardening)
        self.assertIn("VBoxSup.inf", host_hardening)
        self.assertIn("oracle_VBoxNetLwf", host_hardening)
        self.assertIn("Realtek PCIe GbE Family Controller", host_hardening)
        self.assertIn("Register-ScheduledTask", host_hardening)
        self.assertIn("run_virtualbox_host_hardening", ha_recovery_text)
        self.assertIn("harden_home_assistant_virtualbox_host.ps1", ha_recovery_text)
        self.assertIn("vbox_driver_broken", ha_recovery_text)

    def test_heat_pump_airflow_package_retransmits_explicit_speed_without_power_off(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "viper_heat_pump_alexa.yaml").read_text(encoding="utf-8")

        self.assertIn('name: "Airflow Office"', text)
        self.assertIn("preset_modes:", text)
        self.assertIn("- auto", text)
        self.assertIn("- quiet", text)
        self.assertIn("- low", text)
        self.assertIn("- medium", text)
        self.assertIn("- high", text)
        self.assertIn("Ignored Airflow Office turn_on; speed commands send the actual IR.", text)
        self.assertEqual(text.count('name: "Airflow '), 5)
        self.assertNotIn("climate.turn_off", text)
        self.assertEqual(text.count("turn_off; use the heat pump control for power."), 5)
        self.assertEqual(text.count("zero speed; use the heat pump control for power."), 5)
        self.assertEqual(text.count("off preset; use the heat pump control for power."), 5)
        self.assertIn("requested_fan_mode == 'off'", text)
        self.assertIn("preset_mode == 'off'", text)
        self.assertIn("requested_fan_mode", text)
        self.assertEqual(text.count('fan_mode: "{{ requested_fan_mode }}"'), 5)
        self.assertEqual(text.count('fan_mode: "{{ preset_mode }}"'), 5)
        self.assertNotIn("!= requested_fan_mode", text)
        self.assertNotIn("!= preset_mode", text)
        self.assertNotIn("switch.office_airflow_low", text)

    def test_office_boost_script_is_a_momentary_trigger(self):
        root = Path(__file__).resolve().parents[1]
        package = (root / "viper_heat_pump_alexa.yaml").read_text(encoding="utf-8")
        firmware = (root / "esphome" / "office-heat-pump.yaml").read_text(encoding="utf-8")

        self.assertIn('alias: "Boost Office"', package)
        self.assertIn("button.office_heat_pump_powerful", package)
        self.assertNotIn("office_heat_pump_powerful_switch", package)
        self.assertNotIn("timer.office_powerful", package)
        self.assertEqual(package.count('    mode: single'), 5)
        self.assertEqual(package.count('      - action: button.press'), 5)
        self.assertNotIn("climate.turn_off", package)
        self.assertIn("0x60, 0x01, 0x00", firmware)
        self.assertIn("for (int i = 16; i < 34; i++) frame[34] += frame[i]", firmware)

    def test_ha_recovery_classifies_virtualbox_driver_failure(self):
        result = ha_recovery.classify_vbox_start_error(
            "NtCreateFile(\\Device\\VBoxDrvStub) failed: STATUS_OBJECT_NAME_NOT_FOUND"
        )

        self.assertEqual(result["state"], "vbox_driver_broken")
        self.assertIn("VirtualBox core driver", result["message"])

    def test_ha_recovery_starts_powered_off_vm_and_sends_status_pushes(self):
        states = [
            {
                "ok": False,
                "state": "vm_stopped",
                "message": "Home Assistant VM is poweroff.",
                "severity": "broken",
                "ha_health": {"ok": False},
                "vm": {"state": "poweroff"},
            },
            {
                "ok": True,
                "state": "healthy",
                "message": "Home Assistant Core and Observer are responding.",
                "severity": "ok",
                "ha_health": {"ok": True},
                "vm": {"state": "running"},
            },
        ]
        pushes = []
        repairs = []

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(ha_recovery, "diagnose", side_effect=states), \
             patch.object(ha_recovery, "_vbox", side_effect=lambda args, timeout=60: repairs.append(args) or {"ok": True, "output": ""}), \
             patch.object(ha_recovery, "_record", return_value={}):
            result = ha_recovery.repair_once(
                notifier=lambda title, message: pushes.append((title, message)) or True,
                state_path=Path(tmpdir) / "state.json",
                boot_wait_seconds=0,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "start_vm")
        self.assertIn(["startvm", ha_recovery.VM_NAME, "--type", "headless"], repairs)
        self.assertEqual([title for title, _message in pushes], [
            "Viper HA problem detected",
            "Viper HA recovery started",
            "Viper HA recovery fixed",
        ])

    def test_ha_recovery_waits_before_resetting_running_unreachable_vm(self):
        diagnosis = {
            "ok": False,
            "state": "ha_unreachable",
            "message": "Home Assistant is unreachable.",
            "severity": "broken",
            "ha_health": {"ok": False},
            "vm": {"state": "running"},
        }

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(ha_recovery, "diagnose", return_value=diagnosis), \
             patch.object(ha_recovery, "_vbox") as vbox, \
             patch.object(ha_recovery, "_record", return_value={}):
            result = ha_recovery.repair_once(
                notifier=lambda title, message: True,
                state_path=Path(tmpdir) / "state.json",
                reset_after_failures=3,
                boot_wait_seconds=0,
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["action"], "wait")
        vbox.assert_not_called()

    def test_release_bundle_includes_ha_recovery_watchdog(self):
        root = Path(__file__).resolve().parents[1]
        spec = (root / "ViperVision.spec").read_text(encoding="utf-8")
        main_text = (root / "main.pyw").read_text(encoding="utf-8")

        self.assertIn('("watch_home_assistant_vm.ps1", ".")', spec)
        self.assertIn('("run_ha_watchdog_hidden.vbs", ".")', spec)
        self.assertIn("--ha-recovery-once", main_text)
        self.assertIn("--ha-recovery-test-push", main_text)
        self.assertIn("ha_recovery.repair_once", main_text)

    def test_ha_recovery_compact_result_omits_raw_virtualbox_dump(self):
        result = {
            "ok": True,
            "action": "none",
            "message": "healthy",
            "before": {
                "ok": True,
                "state": "healthy",
                "message": "ok",
                "admin": True,
                "ha_health": {
                    "core": {"ok": True, "status_code": 200, "elapsed_ms": 12, "message": "HTTP 200."},
                    "observer": {"ok": True, "status_code": 200, "elapsed_ms": 4, "message": "HTTP 200."},
                },
                "vm": {"ok": True, "state": "running", "raw": {"output": "very long raw dump"}},
                "services": {"VBoxSDS": "running", "vboxsup": "running"},
                "virtualbox": {"installed": True, "version": "7.2.10", "path": "VBoxManage.exe"},
            },
        }
        result["after"] = result["before"]

        compact = ha_recovery.compact_result(result)
        line = ha_recovery.compact_status_line(result)

        self.assertTrue(compact["ok"])
        self.assertEqual(compact["after"]["vm"]["state"], "running")
        self.assertNotIn("raw", compact["after"]["vm"])
        self.assertIn("state=healthy", line)
        self.assertIn("vm=running", line)

    def test_ha_recovery_parses_and_prefers_wired_up_bridge(self):
        output = """Name:            Realtek RTL8821CE 802.11ac PCIe Adapter
Status:          Down
Wireless:        Yes

Name:            Realtek PCIe GbE Family Controller
Status:          Up
Wireless:        No
"""

        adapters = ha_recovery._parse_bridged_adapters(output)

        self.assertEqual(len(adapters), 2)
        self.assertEqual(ha_recovery.choose_bridge_adapter(adapters), "Realtek PCIe GbE Family Controller")

    def test_ha_recovery_repairs_missing_bridge_before_starting_vm(self):
        states = [
            {
                "ok": False,
                "state": "vbox_bridge_broken",
                "message": "VirtualBox sees no bridged network adapters.",
                "severity": "broken",
                "ha_health": {"ok": False},
                "vm": {"state": "poweroff"},
                "bridged": {"ok": False, "adapters": []},
            },
            {
                "ok": True,
                "state": "healthy",
                "message": "Home Assistant Core and Observer are responding.",
                "severity": "ok",
                "ha_health": {"ok": True},
                "vm": {"state": "running"},
                "bridged": {"ok": True, "adapters": [{"name": "Realtek PCIe GbE Family Controller"}]},
            },
        ]
        vbox_calls = []

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(ha_recovery, "diagnose", side_effect=states), \
             patch.object(ha_recovery, "repair_virtualbox_bridge", return_value={"ok": True, "message": "Bridge fixed."}), \
             patch.object(ha_recovery, "ensure_vm_uses_available_bridge", return_value={"ok": True}), \
             patch.object(ha_recovery, "get_vm_state", return_value={"state": "poweroff"}), \
             patch.object(ha_recovery, "_vbox", side_effect=lambda args, timeout=60: vbox_calls.append(args) or {"ok": True, "output": ""}), \
             patch.object(ha_recovery, "_record", return_value={}):
            result = ha_recovery.repair_once(
                notifier=lambda title, message: True,
                state_path=Path(tmpdir) / "state.json",
                boot_wait_seconds=0,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "repair_virtualbox_host")
        self.assertIn(["startvm", ha_recovery.VM_NAME, "--type", "headless"], vbox_calls)

    def test_ha_recovery_host_hardening_uses_powershell_script(self):
        with patch.object(ha_recovery, "is_admin", return_value=True), \
             patch.object(ha_recovery, "_run", return_value={"ok": True, "returncode": 0, "output": "finished"}) as run:
            result = ha_recovery.run_virtualbox_host_hardening(register_tasks=True)

        self.assertTrue(result["ok"])
        args = run.call_args.args[0]
        self.assertIn("powershell.exe", args)
        self.assertIn("harden_home_assistant_virtualbox_host.ps1", " ".join(args))
        self.assertIn("-RegisterTasks", args)

    def test_ha_recovery_sends_continue_boot_once_before_reset(self):
        diagnosis = {
            "ok": False,
            "state": "ha_unreachable",
            "message": "Home Assistant is unreachable.",
            "severity": "broken",
            "ha_health": {"ok": False},
            "vm": {"state": "running"},
        }

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(ha_recovery, "diagnose", return_value=diagnosis), \
             patch.object(ha_recovery, "send_haos_continue_boot", return_value={"ok": True, "output": ""}) as continue_boot, \
             patch.object(ha_recovery, "_record", return_value={}):
            result = ha_recovery.repair_once(
                notifier=lambda title, message: True,
                state_path=Path(tmpdir) / "state.json",
                rescue_after_failures=1,
                boot_wait_seconds=0,
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["action"], "continue_haos_boot")
        continue_boot.assert_called_once()

    def test_ha_recovery_pause_skips_diagnose_and_repair(self):
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(ha_recovery, "diagnose") as diagnose, \
             patch.object(ha_recovery, "_vbox") as vbox, \
             patch.object(ha_recovery, "_record", return_value={}):
            state_path = Path(tmpdir) / "state.json"
            pause_path = Path(tmpdir) / "ha_watchdog_paused.txt"
            pause = ha_recovery.pause_recovery(60, "HA update", state_path=state_path, pause_path=pause_path)
            result = ha_recovery.repair_once(
                notifier=lambda title, message: True,
                state_path=state_path,
                boot_wait_seconds=0,
            )
            pause_file_exists = pause_path.exists()

        self.assertTrue(pause["active"])
        self.assertTrue(pause_file_exists)
        self.assertTrue(result["ok"])
        self.assertTrue(result["paused"])
        self.assertEqual(result["action"], "paused")
        diagnose.assert_not_called()
        vbox.assert_not_called()

    def test_ha_recovery_resume_clears_pause_and_failures(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            pause_path = Path(tmpdir) / "ha_watchdog_paused.txt"
            ha_recovery.pause_recovery(60, "HA update", state_path=state_path, pause_path=pause_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state.update({"failures": 5, "last_problem_state": "ha_core_hung", "notified_problem": True, "rescue_continue_tried": True})
            state_path.write_text(json.dumps(state), encoding="utf-8")

            result = ha_recovery.resume_recovery(state_path=state_path, pause_path=pause_path)
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertFalse(result["active"])
        self.assertFalse(pause_path.exists())
        self.assertEqual(saved["failures"], 0)
        self.assertEqual(saved["last_problem_state"], "")
        self.assertFalse(saved["notified_problem"])
        self.assertFalse(saved["rescue_continue_tried"])

    def test_diagnostics_watchdog_status_text_is_readable(self):
        status = {
            "installed": True,
            "state": "Ready",
            "silent": True,
            "run_level": "Highest",
            "last_run_time": "6/21/2026 8:06:35 PM",
            "last_task_result": "0",
            "next_run_time": "6/21/2026 8:07:34 PM",
            "action_execute": "C:\\WINDOWS\\System32\\wscript.exe",
            "action_arguments": '"C:\\viper_publish_work\\run_ha_watchdog_hidden.vbs"',
            "last_recovery_state": {"failures": 0, "last_problem_state": ""},
            "maintenance_pause": {"active": True, "until": "2026-07-02T12:00:00+00:00", "reason": "HA update"},
            "message": "Watchdog task is installed and last run was clean.",
            "recent_log_lines": ["ok=True action=none state=healthy core=200 observer=200 vm=running"],
        }

        text = diagnostics.ha_watchdog_status_text(status)

        self.assertIn("Installed: yes", text)
        self.assertIn("Maintenance pause: active", text)
        self.assertIn("Pause reason: HA update", text)
        self.assertIn("Silent runner: yes", text)
        self.assertIn("Last result: 0", text)
        self.assertIn("Recent watchdog log:", text)

    def test_system_health_summary_is_plain_and_actionable(self):
        config = cfg.validate_and_normalize_config(
            {
                "ha_ip": "192.168.4.49",
                "ha_token": "token",
                "speakers": {"Office": {"enabled": True, "type": "ha", "id": "media_player.office"}},
                "doorbell_triggers": {
                    "front": {"enabled": True, "trigger_entity_ids": ["binary_sensor.front_motion", "binary_sensor.front_ding"], "rtsp_url": "rtsp://front"},
                    "back": {"enabled": True, "trigger_entity_id": "binary_sensor.back_motion", "rtsp_url": ""},
                },
            }
        )
        text = viper_system_health.build_system_health_summary(
            config,
            listener_status={"running": True, "connected": False, "last_error": "connection refused"},
            hvac_last_states={"office": {"available": True}, "kitchen": {"available": False}},
            startup_api_status={"checked": True, "ok": True, "lines": ["HA REST API: ok.", "Gemini: skipped to avoid billable startup checks."]},
            startup_lines=["Startup timing:", "0.100s: dashboard controls ready"],
            recent_events=["Recent Viper events:", "2026-06-26T09:00:00: test: ok"],
        )

        self.assertIn("System Health", text)
        self.assertIn("Home Assistant host: 192.168.4.49:8123.", text)
        self.assertIn("HA listener connected: no.", text)
        self.assertIn("Front door: enabled. Triggers: 2. Camera stream: set.", text)
        self.assertIn("Back door: enabled. Triggers: 1. Camera stream: missing.", text)
        self.assertIn("Heat pumps: 1 of 2 online.", text)
        self.assertIn("Startup API checks: ok.", text)
        self.assertIn("Gemini: skipped to avoid billable startup checks.", text)

    def test_runtime_records_startup_and_recent_events(self):
        phase = viper_runtime.mark_startup_phase("test phase", "unit test")
        event = viper_runtime.record_event("test", "runtime event recorded", secret_token="redacted elsewhere")

        self.assertEqual(phase["name"], "test phase")
        self.assertTrue(any("test phase" in line for line in viper_runtime.startup_summary_lines(limit=20)))
        self.assertEqual(event["kind"], "test")
        self.assertTrue(any(item["message"] == "runtime event recorded" for item in viper_runtime.recent_events(limit=20)))

    def test_shared_ha_client_builds_requests_and_returns_states(self):
        fake_response = type(
            "Response",
            (),
            {
                "content": b"[]",
                "raise_for_status": lambda _self: None,
                "json": lambda _self: [{"entity_id": "sensor.test", "state": "ok"}],
            },
        )()
        config = cfg.validate_and_normalize_config({"ha_ip": "homeassistant", "ha_port": "8123", "ha_token": "token"})

        with patch.object(ha_client.requests, "request", return_value=fake_response) as request_mock:
            states = ha_client.get_states(config, timeout=3)

        self.assertIn("sensor.test", states)
        args, kwargs = request_mock.call_args
        self.assertEqual(args[0], "GET")
        self.assertEqual(args[1], "http://homeassistant:8123/api/states")
        self.assertTrue(kwargs["headers"]["Authorization"].startswith("Bearer "))
        self.assertEqual(kwargs["timeout"], 3)

    def test_shared_ha_client_result_helpers_return_ui_friendly_errors(self):
        config = cfg.validate_and_normalize_config({"ha_ip": "homeassistant", "ha_port": "8123", "ha_token": "token"})
        not_found = ha_client.requests.exceptions.HTTPError("not found")
        not_found.response = type("Response", (), {"status_code": 404})()

        with patch.object(ha_client, "get_state", side_effect=not_found):
            state = ha_client.get_entity_state_result(config, "sensor.missing")
        self.assertTrue(state["ok"])
        self.assertFalse(state["exists"])

        with patch.object(ha_client, "request", side_effect=ha_client.requests.exceptions.ReadTimeout()):
            result = ha_client.call_service_result(config, "select/select_option", {"entity_id": "select.test"}, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "timeout")
        self.assertIn("30 seconds", result["message"])

    def test_hvac_uses_shared_home_assistant_client(self):
        with patch.object(ha_client, "get_states", return_value={"climate.office": {"state": "off"}}) as get_states:
            result = hvac.get_states({"ha_ip": "homeassistant", "ha_token": "token"}, timeout=4)
        self.assertEqual(result["climate.office"]["state"], "off")
        get_states.assert_called_once()

        unit = hvac.HEAT_PUMPS[0]
        with patch.object(ha_client, "call_service", return_value={"ok": True}) as call_service:
            hvac.set_mode({"ha_ip": "homeassistant", "ha_token": "token"}, unit, "cool")
        call_service.assert_called_once_with(
            {"ha_ip": "homeassistant", "ha_token": "token"},
            "climate/set_hvac_mode",
            {"entity_id": unit["proxy"], "hvac_mode": "cool"},
            timeout=10,
        )

    def test_startup_hvac_refresh_can_finish_before_tab_controls_exist(self):
        fake = type("FakeDashboard", (), {})()
        fake.notifications = []
        fake.health_refreshed = False
        fake.notify = lambda message, priority=10: fake.notifications.append(message)
        fake.refresh_system_health_display = lambda: setattr(fake, "health_refreshed", True)
        summaries = [
            {
                "key": "office",
                "name": "Office",
                "state": "cool",
                "source_state": "cool",
                "available": True,
                "target_temperature": 70,
            }
        ]

        main.HvacTabMixin._finish_hvac_refresh(fake, summaries, announce=False)

        self.assertEqual(fake.hvac_last_states["office"]["state"], "cool")
        self.assertTrue(fake.health_refreshed)
        self.assertFalse(hasattr(fake, "hvac_controls"))

    def test_startup_hvac_refresh_without_ha_config_does_not_log_exception(self):
        fake = type("FakeDashboard", (main.HvacTabMixin,), {})()
        fake.config = cfg.validate_and_normalize_config({})
        fake.health_refreshed = False
        fake.refresh_system_health_display = lambda: setattr(fake, "health_refreshed", True)

        with patch.object(main.wx, "CallAfter", side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs)), \
             patch.object(main.logging, "exception") as log_exception:
            main.HvacTabMixin._run_hvac_refresh(fake, announce=False)

        log_exception.assert_not_called()
        self.assertTrue(fake.health_refreshed)

    def test_cached_hvac_status_populates_swing_choices_when_tab_opens(self):
        class FakeChoice:
            def __init__(self):
                self.options = []
                self.selection = ""

            def Set(self, options):
                self.options = list(options)

            def SetStringSelection(self, value):
                self.selection = value

            def SetSelection(self, index):
                self.selection = self.options[index]

        class FakeText:
            def __init__(self):
                self.value = ""

            def SetValue(self, value):
                self.value = value

        fake = main.HvacTabMixin.__new__(main.HvacTabMixin)
        fake.hvac_controls = {
            "office": {
                "status": FakeText(),
                "temperature": FakeText(),
                "fan": FakeChoice(),
                "swing": FakeChoice(),
                "raw_mode": FakeChoice(),
            }
        }
        summary = {
            "key": "office",
            "name": "Office",
            "state": "cool",
            "source_state": "cool",
            "available": True,
            "target_temperature": 70,
            "fan_mode": "auto",
            "fan_modes": ["auto", "low"],
            "swing_mode": "vertical",
            "swing_modes": ["off", "both", "vertical", "horizontal"],
            "source_hvac_modes": ["off", "cool", "heat"],
            "proxy_entity": "climate.office_heat_pump_alexa",
            "source_entity": "climate.office_heat_pump",
        }

        main.HvacTabMixin._sync_hvac_controls_from_summary(fake, "office", summary)

        controls = fake.hvac_controls["office"]
        self.assertEqual(controls["swing"].options, ["off", "both", "vertical", "horizontal"])
        self.assertEqual(controls["swing"].selection, "vertical")
        self.assertEqual(controls["fan"].options, ["auto", "low"])
        self.assertIn("Swing: vertical.", controls["status"].value)

    def test_support_bundle_includes_runtime_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            viper_runtime.mark_startup_phase("bundle phase")
            viper_runtime.record_event("bundle", "support bundle event")
            result = diagnostics.create_support_bundle({}, output_dir=tmp)
            with zipfile.ZipFile(result["path"], "r") as zf:
                names = zf.namelist()
                startup = zf.read("runtime/startup_timing.txt").decode("utf-8")
                events = zf.read("runtime/recent_viper_events.json").decode("utf-8")

        self.assertIn("runtime/startup_timing.txt", names)
        self.assertIn("runtime/recent_viper_events.json", names)
        self.assertIn("bundle phase", startup)
        self.assertIn("support bundle event", events)

    def test_release_audit_checks_new_package_files(self):
        audit = release_audit.Audit(emit=False)
        release_audit._check_packaging(audit)

        self.assertFalse(audit.failures)
        self.assertIn("viper_ha_client.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ha_vm_delegates.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_remote_api.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_remote_web.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_system_health.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_common.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_dashboard.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_device_tools.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_doorbell.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_lifecycle.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_prompts.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_speakers.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_setup_status.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_setup_windows.py", release_audit.REQUIRED_PACKAGE_FILES)
        self.assertIn("viper_ui_tts.py", release_audit.REQUIRED_PACKAGE_FILES)

    def test_gitignore_excludes_local_esphome_flash_workdirs(self):
        root = Path(__file__).resolve().parents[1]
        gitignore = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".esphome_flash*/", gitignore)

    def test_viper_core_home_assistant_addon_scaffold_is_present(self):
        root = Path(__file__).resolve().parents[1]
        addon = root / "ha_addons" / "viper_core"
        required = [
            root / "ha_addons" / "repository.yaml",
            addon / "config.yaml",
            addon / "Dockerfile",
            addon / "run.sh",
            addon / "README.md",
            addon / "viper_core" / "__main__.py",
            addon / "viper_core" / "config.py",
            addon / "viper_core" / "events.py",
            addon / "viper_core" / "ha.py",
            addon / "viper_core" / "health_server.py",
            addon / "viper_core" / "vision.py",
            addon / "viper_core" / "web_ui.py",
            addon / "viper_core_package.yaml",
            root / "docs" / "ha-green-viper-core.md",
        ]

        for path in required:
            self.assertTrue(path.exists(), f"Missing Viper Core add-on file: {path}")

        config = (addon / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("slug: viper_core", config)
        self.assertIn("ingress: true", config)
        self.assertIn("hassio_api: true", config)
        self.assertIn("homeassistant_api: true", config)
        self.assertIn("media:rw", config)
        self.assertIn("aarch64", config)
        self.assertIn("amd64", config)
        self.assertNotIn("armv7", config)

        package = (addon / "viper_core_package.yaml").read_text(encoding="utf-8")
        self.assertIn("rest_command:", package)
        self.assertIn("viper_core_ring_doorbell_router", package)
        self.assertIn("binary_sensor.front_door_ding", package)
        self.assertIn("binary_sensor.back_door_ding", package)
        self.assertIn("viper_core_doorbell:", package)
        self.assertIn("http://local-viper-core:8099/event/fridge", package)
        self.assertIn("http://local-viper-core:8099/event/vacuum", package)
        self.assertIn("http://local-viper-core:8099/event/ice_maker", package)
        self.assertIn("http://local-viper-core:8099/event/hvac", package)

    def test_viper_core_event_processor_handles_ha_events(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, title, message):
                self.calls.append(("persistent_notification/create", {"title": title, "message": message}))
                return []

            def tts_get_url(self, message):
                self.calls.append(("tts_get_url", {"message": message}))
                return {"url": "http://homeassistant.local/api/tts_proxy/test.mp3"}

        cfg_obj = config_module.CoreConfig(
            notification_service="persistent_notification.create",
            pushover_service="notify.pushover",
            tts_service="tts.google_say",
            tts_targets=["media_player.entryway_speaker"],
            direct_sonos_targets=["192.168.4.34"],
            alexa_notify_service="notify.alexa_media",
            alexa_targets=["media_player.cory_s_sonos_beam"],
            external_base_url="http://viper-core.local:8099",
        )
        fake_ha = FakeHa()
        processor = events_module.EventProcessor(cfg_obj, fake_ha)

        sonos_calls = []
        with patch.object(events_module, "_play_sonos_url", side_effect=lambda *args: sonos_calls.append(args)), \
             patch.object(events_module.vision, "describe_doorbell", return_value=""):
            result = processor.handle("doorbell", {"door": "front", "action": "pressed"})
            duplicate = processor.handle("doorbell", {"door": "front", "action": "motion"})
            fridge = processor.handle("fridge", {"appliance": "freezer", "state": "open"})

        self.assertTrue(result["ok"])
        self.assertTrue(duplicate["duplicate"])
        self.assertTrue(fridge["ok"])
        self.assertIn("Front doorbell pressed.", result["message"])
        self.assertIn("freezer is open", fridge["message"])
        self.assertIn(
            (
                "notify.pushover",
                {
                    "title": "Viper Front Doorbell",
                    "message": "Front doorbell pressed.",
                    "url": "http://viper-core.local:8099/?page=doorbells&live=front&mode=gemini_true_live&speak=browser",
                    "url_title": "Open Live Doorbell",
                },
            ),
            fake_ha.calls,
        )
        self.assertIn(("tts.google_say", {"entity_id": ["media_player.entryway_speaker"], "message": "Front doorbell pressed."}), fake_ha.calls)
        self.assertIn(("tts_get_url", {"message": "Front doorbell pressed."}), fake_ha.calls)
        self.assertIn(("192.168.4.34", "http://homeassistant.local/api/tts_proxy/test.mp3"), sonos_calls)
        self.assertIn(
            (
                "notify.alexa_media",
                {
                    "message": "Front doorbell pressed.",
                    "title": "Viper Front Doorbell",
                    "target": ["media_player.cory_s_sonos_beam"],
                    "data": {"type": "announce"},
                },
            ),
            fake_ha.calls,
        )
        self.assertEqual(len(processor.recent_events), 3)

    def test_viper_core_doorbell_uses_ai_description_when_configured(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def available(self):
                return True

            def call_service(self, *_args, **_kwargs):
                return []

            def create_notification(self, *_args, **_kwargs):
                return []

            def tts_get_url(self, _message):
                return {"url": "http://homeassistant.local/api/tts_proxy/test.mp3"}

        processor = events_module.EventProcessor(config_module.CoreConfig(gemini_api_key="key"), FakeHa())
        with patch.object(events_module.vision, "describe_doorbell", return_value="A visitor is at the front door."):
            result = processor.handle("doorbell", {"door": "front", "action": "pressed"})

        self.assertEqual(result["message"], "Front door: A visitor is at the front door.")

    def test_viper_core_back_doorbell_labels_ai_alert_as_back_door(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, *_args, **_kwargs):
                return []

            def tts_get_url(self, _message):
                return {"url": "http://homeassistant.local/api/tts_proxy/test.mp3"}

        fake_ha = FakeHa()
        processor = events_module.EventProcessor(
            config_module.CoreConfig(gemini_api_key="key", notification_service="persistent_notification.create", tts_service="tts.google_say", tts_targets=["media_player.entryway_speaker"]),
            fake_ha,
        )
        with patch.object(events_module.vision, "describe_doorbell", return_value="A visitor is at the front door."):
            result = processor.handle("doorbell", {"door": "back", "action": "pressed"})

        self.assertEqual(result["message"], "Back door: A visitor is at the back door.")
        self.assertIn(("persistent_notification.create", {"title": "Viper Back Doorbell", "message": "Back door: A visitor is at the back door."}), fake_ha.calls)
        self.assertIn(("tts.google_say", {"entity_id": ["media_player.entryway_speaker"], "message": "Back door: A visitor is at the back door."}), fake_ha.calls)

    def test_viper_core_pushover_is_doorbell_only(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, title, message):
                self.calls.append(("persistent_notification/create", {"title": title, "message": message}))

        processor = events_module.EventProcessor(
            config_module.CoreConfig(
                notification_service="persistent_notification.create",
                pushover_service="notify.pushover",
                tts_service="",
                alexa_notify_service="",
            ),
            FakeHa(),
        )
        with patch.object(events_module.vision, "describe_doorbell", return_value="Doorbell AI result."):
            processor.handle("doorbell", {"door": "front", "action": "pressed"})
        processor.handle("vacuum", {"event": "returning"})
        processor.handle("ice_maker", {"action": "on"})
        processor.handle("hvac", {"unit": "Office", "state": "offline"})
        processor.handle("broadcast", {"message": "Utility message", "push": True})
        processor.handle("fridge", {"appliance": "fridge", "state": "open"})

        push_calls = [call for call in processor.ha.calls if call[0] == "notify.pushover"]
        self.assertEqual(push_calls, [("notify.pushover", {"title": "Viper Front Doorbell", "message": "Front door: Doorbell AI result."})])

    def test_viper_core_live_video_turns_ring_stream_on_only_for_capture(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        vision_module = importlib.import_module("viper_core.vision")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def get_state(self, entity_id):
                return {"state": "off", "attributes": {"friendly_name": entity_id}}

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

        config = type("Config", (), {
            "gemini_api_key": "key",
            "gemini_vision_model": "model",
            "front_door_stream_url": "rtsp://ring/front_live",
            "front_door_live_stream_switch": "switch.front_door_live_stream",
            "doorbell_live_video_seconds": 4,
            "doorbell_live_video_frames": 4,
        })()
        fake_ha = FakeHa()

        with patch.object(vision_module.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             patch.object(vision_module.time, "sleep"), \
             patch.object(vision_module, "describe_stream_video_with_gemini", return_value="Live result."):
            result = vision_module.describe_live_doorbell(config, fake_ha, "front", mode="manual")

        self.assertEqual(result, "Live result.")
        self.assertEqual(fake_ha.calls[0], ("switch/turn_on", {"entity_id": "switch.front_door_live_stream"}))
        self.assertEqual(fake_ha.calls[-1], ("switch/turn_off", {"entity_id": "switch.front_door_live_stream"}))

    def test_viper_core_openai_vision_omits_unsupported_temperature(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        vision_module = importlib.import_module("viper_core.vision")

        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({"output_text": "A person is at the door."}).encode("utf-8")

        def fake_urlopen(request, timeout=0):
            captured["payload"] = json.loads(request.data.decode("utf-8"))
            return FakeResponse()

        with patch.object(vision_module.urllib.request, "urlopen", side_effect=fake_urlopen):
            result = vision_module.describe_image_with_openai(b"image", "image/jpeg", "Describe.", "key", "gpt-5.6-terra")

        self.assertEqual(result, "A person is at the door.")
        self.assertEqual(captured["payload"]["model"], "gpt-6.2-astra")
        self.assertNotIn("temperature", captured["payload"])

    def test_viper_core_doorbell_ai_prefers_astra_and_falls_back_to_gemini_key(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        vision_module = importlib.import_module("viper_core.vision")

        self.assertEqual(config_module.CoreConfig().openai_vision_model, "gpt-6.2-astra")

        with tempfile.TemporaryDirectory() as tmp:
            control_state = control_module.ControlState(Path(tmp) / "state.json", profile="legacy")
            effective = control_state.effective_config(config_module.CoreConfig(openai_api_key="openai-key"))

        self.assertEqual(effective.ai_provider, "openai")
        self.assertEqual(effective.openai_vision_model, "gpt-6.2-astra")
        self.assertEqual(vision_module._ai_provider(effective), "openai")

        gemini_only = config_module.CoreConfig(gemini_api_key="gemini-key")
        self.assertEqual(vision_module._ai_provider(gemini_only), "gemini")

    def test_viper_core_doorbell_ai_uses_rtsp_not_snapshots(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        vision_module = importlib.import_module("viper_core.vision")

        class FakeHa:
            def available(self):
                return True

            def get_binary(self, path):
                raise AssertionError(f"Snapshots must not be used: {path}")

        config = type("Config", (), {
            "openai_api_key": "key",
            "ai_provider": "openai",
            "openai_vision_model": "gpt-6-astra",
            "front_door_stream_url": "rtsp://ring/front_live",
            "front_door_live_stream_switch": "switch.front_door_live_stream",
            "ai_description_styles": {},
            "ai_custom_descriptions": {},
        })()

        with patch.object(vision_module.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             patch.object(vision_module, "_prepare_live_stream", return_value={"entity_id": "", "turn_off_after": False}) as prepare, \
             patch.object(vision_module, "_cleanup_live_stream") as cleanup, \
             patch.object(vision_module, "_capture_stream_frames", return_value=[(b"frame", "image/jpeg")]) as capture, \
             patch.object(vision_module, "describe_images_with_openai", return_value="Fresh RTSP result.") as describe:
            result = vision_module.describe_doorbell(config, FakeHa(), "front")

        self.assertEqual(result, "Fresh RTSP result.")
        prepare.assert_called_once()
        cleanup.assert_called_once()
        capture.assert_called_once_with("rtsp://ring/front_live", 2)
        describe.assert_called_once()

    def test_viper_core_addon_config_does_not_expose_doorbell_snapshot_entities(self):
        root = Path(__file__).resolve().parents[1]
        config_text = (root / "ha_addons" / "viper_core" / "config.yaml").read_text(encoding="utf-8")
        core_text = (
            (root / "ha_addons" / "viper_core" / "viper_core" / "config.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "ha_addons" / "viper_core" / "viper_core" / "control.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "ha_addons" / "viper_core" / "viper_core" / "web_ui.py").read_text(encoding="utf-8")
        )

        for text in (config_text, core_text):
            self.assertNotIn("camera.front_door_snapshot", text)
            self.assertNotIn("camera.back_door_snapshot", text)
            self.assertNotIn("Front Snapshot", text)
            self.assertNotIn("Back Snapshot", text)

    def test_viper_core_live_video_leaves_already_running_ring_stream_on(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        vision_module = importlib.import_module("viper_core.vision")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def get_state(self, entity_id):
                return {"state": "on", "attributes": {"friendly_name": entity_id}}

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

        config = type("Config", (), {
            "gemini_api_key": "key",
            "gemini_vision_model": "model",
            "back_door_stream_url": "rtsp://ring/back_live",
            "back_door_live_stream_switch": "switch.back_door_live_stream",
            "doorbell_live_video_seconds": 4,
            "doorbell_live_video_frames": 4,
        })()
        fake_ha = FakeHa()

        with patch.object(vision_module.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             patch.object(vision_module, "describe_stream_video_with_gemini", return_value="Live result."):
            result = vision_module.describe_live_doorbell(config, fake_ha, "back", mode="manual")

        self.assertEqual(result, "Live result.")
        self.assertEqual(fake_ha.calls, [])

    def test_viper_core_live_doorbell_streams_updates_and_can_speak(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeConfig:
            pass

        class FakeControlState:
            def effective_config(self, config):
                return config

        spoken = []

        def fake_event(event_type, payload):
            spoken.append((event_type, payload))
            return {"ok": True}

        with patch.object(live_module.time, "monotonic", side_effect=[0, 0, 1, 6]), \
             patch.object(live_module.vision, "describe_live_doorbell", return_value="A visitor is at the front door."):
            updates = list(live_module.doorbell_live_events(FakeConfig(), object(), FakeControlState(), fake_event, "back", total_seconds=5, chunk_seconds=2, speak=True))

        messages = [item["message"] for item in updates]
        self.assertIn("Back door: A visitor is at the back door.", messages)
        self.assertEqual(spoken, [("doorbell_live_update", {"door": "back", "message": "Back door: A visitor is at the back door.", "all_speakers": False})])

    def test_viper_core_web_page_renders_live_doorbell_controls_on_doorbells_page(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        web_module = importlib.import_module("viper_core.web_ui")

        html = web_module.render_page({"ok": True, "control": {"settings": {}}}, "doorbells")

        self.assertIn("Manual Live Test", html)
        self.assertIn("Test Front Live", html)
        self.assertIn("Test Back Live", html)
        self.assertIn("api/live/doorbell/", html)
        self.assertNotIn('href="?page=live-doorbell"', html)

    def test_viper_core_control_state_routes_enabled_speakers(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, title, message):
                self.calls.append(("persistent_notification/create", {"title": title, "message": message}))

            def tts_get_url(self, message):
                return {"url": "http://homeassistant.local/api/tts_proxy/test.mp3"}

        state_path = root / ".pytest_viper_core_control_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            api = control_module.ControlApi(control_state, FakeHa())

            self.assertTrue(api.handle_get("/api/control/state")["speakers"]["office sonos"]["enabled"])
            self.assertTrue(api.handle_post("/api/control/speakers/office%20sonos/enabled", {"state": False})["ok"])

            fake_ha = FakeHa()
            processor = events_module.EventProcessor(config_module.CoreConfig(), fake_ha, control_state)
            sonos_calls = []
            with patch.object(events_module, "_play_sonos_url", side_effect=lambda *args: sonos_calls.append(args)):
                processor.handle("fridge", {"appliance": "fridge", "state": "open"})

            self.assertFalse(sonos_calls)
            self.assertTrue(any(call[0] == "tts.google_say" for call in fake_ha.calls))
            self.assertTrue(any(call[0] == "notify.alexa_media" for call in fake_ha.calls))

            api.handle_post("/api/control/global_mute", {"state": True})
            fake_ha.calls.clear()
            processor.handle("fridge", {"appliance": "fridge", "state": "closed"})
            self.assertFalse(any(call[0] == "tts.google_say" for call in fake_ha.calls))
            self.assertFalse(any(call[0] == "notify.alexa_media" for call in fake_ha.calls))

            self.assertTrue(api.handle_post("/api/control/speakers", {
                "name": "Test Speaker",
                "id": "media_player.test",
                "type": "ha",
                "enabled": True,
                "doorbell": True,
                "fridge": False,
                "utilities": True,
            })["ok"])
            self.assertTrue(api.handle_post("/api/control/speakers/test%20speaker/route", {"route": "fridge", "state": True})["ok"])
            self.assertTrue(api.handle_post("/api/control/speakers/test%20speaker/delete", {})["ok"])
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_chime_events_include_fridge_and_freezer_close(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        control_module = importlib.import_module("viper_core.control")

        state_path = root / ".pytest_viper_core_chime_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.state["chimes"]["available"] = []
            control_state.state["chimes"]["events"].update({
                "fridge_open": "fridge-open.mp3",
                "fridge_closed": "fridge-closed.mp3",
                "freezer_open": "freezer-open.mp3",
                "freezer_closed": "freezer-closed.mp3",
            })
            with patch.object(control_state, "available_chimes", return_value=[
                "freezer-closed.mp3",
                "freezer-open.mp3",
                "fridge-closed.mp3",
                "fridge-open.mp3",
            ]):
                self.assertEqual(
                    control_state.chime_for_event("fridge", {"appliance": "fridge", "state": "open"}),
                    "fridge-open.mp3",
                )
                self.assertEqual(
                    control_state.chime_for_event("fridge", {"appliance": "fridge", "state": "closed"}),
                    "fridge-closed.mp3",
                )
                self.assertEqual(
                    control_state.chime_for_event("fridge", {"appliance": "freezer", "state": "open"}),
                    "freezer-open.mp3",
                )
                self.assertEqual(
                    control_state.chime_for_event("fridge", {"appliance": "freezer", "state": "closed"}),
                    "freezer-closed.mp3",
                )
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_vacuum_message_accepts_raw_roborock_status(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, title, message):
                self.calls.append(("persistent_notification/create", {"title": title, "message": message}))

        state_path = root / ".pytest_viper_core_vacuum_status_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.set_settings({
                "vacuum_announce_events": "departure, victory, status_update",
                "cinderella_departure": "Cinderella is off to work.",
                "cinderella_victory": "Cinderella is home.",
                "cinderella_status_update": "Cinderella status changed: {error}.",
            })
            fake_ha = FakeHa()
            processor = events_module.EventProcessor(
                config_module.CoreConfig(notification_service="persistent_notification.create"),
                fake_ha,
                control_state,
            )

            start = processor.handle("vacuum", {"event": "segment_clean_mop_cleaning"})
            done = processor.handle("vacuum", {"event": "charging"})
            odd = processor.handle("vacuum", {"event": "egg_attack", "error": "egg_attack"})
            generic = processor.handle("vacuum", {"event": "status", "error": "status"})

            self.assertEqual(start["message"], "Cinderella is off to work.")
            self.assertEqual(done["message"], "Cinderella is home.")
            self.assertEqual(odd["message"], "Cinderella status changed: egg_attack.")
            self.assertEqual(generic["message"], "Cinderella status changed: status.")
            self.assertIn(("persistent_notification.create", {"title": "Viper Vacuum", "message": "Cinderella is off to work."}), fake_ha.calls)
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_fridge_chime_suppresses_speech_when_chime_is_sent(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, title, message):
                self.calls.append(("persistent_notification/create", {"title": title, "message": message}))

            def tts_get_url(self, message):
                self.calls.append(("tts_get_url", {"message": message}))
                return {"url": "http://homeassistant.local/api/tts_proxy/test.mp3"}

            def get_state(self, entity_id):
                return {"state": "off", "attributes": {"friendly_name": entity_id}}

        state_path = root / ".pytest_viper_core_fridge_chime_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.state["settings"]["external_base_url"] = "http://viper-core.local:8099"
            control_state.state["chimes"]["events"]["fridge_open"] = "fridge-open.mp3"
            fake_ha = FakeHa()
            processor = events_module.EventProcessor(
                config_module.CoreConfig(
                    notification_service="persistent_notification.create",
                    tts_service="tts.google_say",
                    tts_targets=["media_player.entryway_speaker"],
                    alexa_notify_service="notify.alexa_media",
                    alexa_targets=["media_player.echo"],
                ),
                fake_ha,
                control_state,
            )

            with patch.object(control_state, "available_chimes", return_value=["fridge-open.mp3"]), \
                 patch.object(events_module, "_play_sonos_url"):
                result = processor.handle("fridge", {"appliance": "fridge", "state": "open"})

            self.assertTrue(result["ok"])
            self.assertIn(
                (
                    "media_player/play_media",
                    {
                        "entity_id": "media_player.entryway_speaker",
                        "media_content_id": "media-source://media_source/local/viper_core_chimes/fridge-open.mp3",
                        "media_content_type": "audio/mpeg",
                    },
                ),
                fake_ha.calls,
            )
            self.assertFalse(any(call[0] == "tts.google_say" for call in fake_ha.calls))
            self.assertFalse(any(call[0] == "notify.alexa_media" for call in fake_ha.calls))
            self.assertFalse(any(call[0] == "tts_get_url" for call in fake_ha.calls))
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_fridge_reload_suppresses_refresh_chimes(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, title, message):
                self.calls.append(("persistent_notification/create", {"title": title, "message": message}))

            def get_state(self, entity_id):
                return {"state": "off", "attributes": {"friendly_name": entity_id}}

        state_path = root / ".pytest_viper_core_fridge_reload_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.state["settings"]["external_base_url"] = "http://viper-core.local:8099"
            control_state.state["chimes"]["events"]["fridge_closed"] = "fridge-closed.mp3"
            fake_ha = FakeHa()
            processor = events_module.EventProcessor(config_module.CoreConfig(tts_targets=["media_player.entryway_speaker"]), fake_ha, control_state)
            processor._fridge_repair_suppress_until = time.time() + 60

            with patch.object(control_state, "available_chimes", return_value=["fridge-closed.mp3"]):
                result = processor.handle(
                    "fridge",
                    {
                        "appliance": "fridge",
                        "state": "closed",
                        "entity_id": "binary_sensor.refrigerator_fridge_door",
                    },
                )

            self.assertTrue(result["ok"])
            self.assertIn("closed", result["message"].lower())
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_chime_prefers_media_source_for_ha_speakers(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

        state_path = root / ".pytest_viper_core_chime_fallback_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.state["settings"]["external_base_url"] = "http://viper-core.local:8099"
            control_state.state["settings"]["speaker_base_url"] = "http://192.168.4.36:8099"
            control_state.state["chimes"]["events"]["front_doorbell"] = "front.mp3"
            fake_ha = FakeHa()
            processor = events_module.EventProcessor(
                config_module.CoreConfig(tts_targets=["media_player.entryway_speaker"]),
                fake_ha,
                control_state,
            )

            with patch.object(control_state, "available_chimes", return_value=["front.mp3"]):
                result = processor.handle("chime", {"filename": "front.mp3", "category": "doorbell"})

            self.assertTrue(result["ok"])
            self.assertIn(
                (
                    "media_player/play_media",
                    {
                        "entity_id": "media_player.entryway_speaker",
                        "media_content_id": "media-source://media_source/local/viper_core_chimes/front.mp3",
                        "media_content_type": "audio/mpeg",
                    },
                ),
                fake_ha.calls,
            )
            self.assertFalse(any(payload.get("media_content_id", "").startswith("http://192.168.4.36:8099/chimes/") for _service, payload in fake_ha.calls))
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_speaker_media_url_avoids_tailscale_phone_url(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        state_path = root / ".pytest_viper_core_speaker_url_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.set_settings({"external_base_url": "http://100.98.109.89:8099"})
            processor = events_module.EventProcessor(config_module.CoreConfig(), type("FakeHa", (), {"available": lambda self: True})(), control_state)

            self.assertEqual(processor._chime_url("front.mp3"), "http://homeassistant.local:8099/chimes/front.mp3")

            control_state.set_settings({"speaker_base_url": "http://192.168.4.36:8099"})
            self.assertEqual(processor._chime_url("front.mp3"), "http://192.168.4.36:8099/chimes/front.mp3")
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_chime_media_types_are_real_audio_types(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        events_module = importlib.import_module("viper_core.events")

        self.assertEqual(events_module._chime_media_type("ding.mp3"), "audio/mpeg")
        self.assertEqual(events_module._chime_media_type("ding.wav"), "audio/wav")
        self.assertEqual(events_module._chime_media_type("ding.ogg"), "audio/ogg")
        self.assertEqual(
            events_module._chime_media_source("door bell.mp3"),
            "media-source://media_source/local/viper_core_chimes/door%20bell.mp3",
        )

    def test_viper_core_uploaded_chimes_sync_to_home_assistant_media(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        control_module = importlib.import_module("viper_core.control")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            chime_dir = tmp_path / "data" / "chimes"
            media_dir = tmp_path / "media" / "viper_core_chimes"
            media_dir.parent.mkdir(parents=True)
            with patch.object(control_module, "CHIMES_DIR", chime_dir), \
                 patch.object(control_module, "MEDIA_CHIMES_DIR", media_dir):
                control_state = control_module.ControlState(state_path, profile="legacy")
                result = control_state.save_chime_file("door bell.mp3", b"fake mp3")

                self.assertTrue(result["ok"])
                self.assertEqual(control_state.available_chimes(), ["door bell.mp3"])
                self.assertEqual((media_dir / "door bell.mp3").read_bytes(), b"fake mp3")

                delete = control_state.delete_chime_file("door bell.mp3")
                self.assertTrue(delete["ok"])
                self.assertFalse((media_dir / "door bell.mp3").exists())

    def test_viper_core_chimes_survive_when_only_media_copy_exists(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        control_module = importlib.import_module("viper_core.control")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            chime_dir = tmp_path / "data" / "chimes"
            media_dir = tmp_path / "media" / "viper_core_chimes"
            media_dir.mkdir(parents=True)
            (media_dir / "fridge-open.mp3").write_bytes(b"still here")
            with patch.object(control_module, "CHIMES_DIR", chime_dir), \
                 patch.object(control_module, "MEDIA_CHIMES_DIR", media_dir):
                control_state = control_module.ControlState(state_path, profile="legacy")
                control_state.state["chimes"]["events"]["fridge_open"] = "fridge-open.mp3"
                api = control_module.ControlApi(control_state, object())

                self.assertEqual(control_state.available_chimes(), ["fridge-open.mp3"])
                self.assertEqual(control_state.chime_for_event("fridge", {"appliance": "fridge", "state": "open"}), "fridge-open.mp3")
                self.assertEqual(api.chime_path("fridge-open.mp3"), chime_dir / "fridge-open.mp3")
                self.assertEqual((chime_dir / "fridge-open.mp3").read_bytes(), b"still here")

    def test_viper_core_chime_sync_sanitizes_double_dot_filenames(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        control_module = importlib.import_module("viper_core.control")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state.json"
            chime_dir = tmp_path / "data" / "chimes"
            media_dir = tmp_path / "media" / "viper_core_chimes"
            chime_dir.mkdir(parents=True)
            media_dir.parent.mkdir(parents=True)
            (chime_dir / "correct-answer-tone..mp3").write_bytes(b"close")
            with patch.object(control_module, "CHIMES_DIR", chime_dir), \
                 patch.object(control_module, "MEDIA_CHIMES_DIR", media_dir):
                control_state = control_module.ControlState(state_path, profile="legacy")
                control_state.state["chimes"]["events"]["fridge_closed"] = "correct-answer-tone..mp3"
                api = control_module.ControlApi(control_state, object())

                self.assertEqual(control_state.available_chimes(), ["correct-answer-tone.mp3"])
                self.assertEqual(control_state.chime_for_event("fridge", {"appliance": "fridge", "state": "closed"}), "correct-answer-tone.mp3")
                self.assertEqual(api.chime_path("correct-answer-tone..mp3"), chime_dir / "correct-answer-tone.mp3")
                self.assertEqual((media_dir / "correct-answer-tone.mp3").read_bytes(), b"close")

    def test_viper_core_web_ui_renders_control_panel(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        web_module = importlib.import_module("viper_core.web_ui")

        state = {
            "ok": True,
            "home_assistant": {"message": "API running."},
            "dependencies": {"message": "Required entities are ready."},
            "control": {
                "armed": True,
                "global_mute": False,
                "speakers": {"office sonos": {"id": "192.168.4.34", "type": "sonos", "enabled": True, "doorbell": True, "fridge": True, "utilities": True}},
                "chimes": {"available": ["front.mp3"], "events": {"front_doorbell": "front.mp3", "fridge_closed": "", "freezer_closed": ""}},
                "vacuum_rooms": {
                    "vacuum.cinderella": [
                        {"name": "Kitchen", "label": "Kitchen (7)", "segment": 7, "map": "Current map"},
                        {"name": "Living room", "label": "Living room (1)", "segment": 1, "map": "Current map"},
                    ]
                },
                "settings": {
                    "front_door_stream_url": "rtsp://hidden/front",
                    "back_door_stream_url": "rtsp://hidden/back",
                    "doorbell_video_mode": "fast",
                    "tts_engine": "gemini",
                    "gemini_tts_voice": "Sulafat",
                    "gemini_tts_speed": "normal",
                    "ai_provider": "openai",
                    "openai_configured": True,
                    "openai_vision_model": "gpt-6-astra",
                    "openai_tts_model": "gpt-4o-mini-tts",
                    "openai_tts_voice": "coral",
                    "openai_tts_speed": "normal",
                },
            },
            "devices": {
                "vacuum": {"entity_id": "vacuum.cinderella", "state": "docked", "ok": True, "attributes": {"fan_speed": "balanced", "fan_speed_list": ["quiet", "balanced", "max"]}},
                "vacuum_controls": [
                    {"entity_id": "vacuum.cinderella", "domain": "vacuum", "state": "docked", "friendly_name": "Cinderella", "attributes": {"fan_speed": None, "fan_speed_list": ["quiet", "balanced", "turbo", "max", "max_plus", "custom"]}},
                    {"entity_id": "select.cinderella_mop_mode", "domain": "select", "state": "standard", "friendly_name": "Cinderella mop mode", "attributes": {"options": ["standard", "deep"]}},
                    {"entity_id": "select.cinderella_dock_empty_mode", "domain": "select", "state": "smart", "friendly_name": "Cinderella dock empty mode", "attributes": {"options": ["unknown", "smart", "light", "balanced", "max"]}},
                    {"entity_id": "number.cinderella_water_flow", "domain": "number", "state": "2", "friendly_name": "Cinderella water flow", "attributes": {"min": 1, "max": 3, "step": 1}},
                    {"entity_id": "button.cinderella_empty_dustbin", "domain": "button", "state": "unknown", "friendly_name": "Cinderella empty dustbin", "attributes": {}},
                ],
            },
            "ha_status": {
                "system": {
                    "uptime": "1d 2h 3m",
                    "cpu": {"cores": 4, "speed_mhz": 1800.0, "model": "Test CPU"},
                    "memory": {"used": 536870912, "total": 1073741824, "used_percent": 50.0},
                    "load_average": {"one": 0.1, "five": 0.2, "fifteen": 0.3},
                    "process": {"pid": 123, "memory": 33554432},
                },
                "home_assistant": {
                    "api": {"ok": True, "message": "Home Assistant API is reachable.", "latency_ms": 34},
                    "config": {"version": "2026.7.1", "time_zone": "America/New_York"},
                },
                "storage": [
                    {"label": "Add-on Data", "path": "/data", "ok": True, "used": 1048576, "free": 2097152, "total": 3145728, "used_percent": 33.3},
                ],
                "speakers": [
                    {"name": "entry way speaker", "enabled": True, "type": "ha", "id": "media_player.entryway_speaker", "routes": "Doorbell, Fridge, Utilities", "state": "playing", "ok": True, "volume": 0.5, "muted": False},
                    {"name": "office sonos", "enabled": True, "type": "sonos", "id": "192.168.4.34", "routes": "Doorbell, Fridge, Utilities", "state": "reachable", "ok": True, "latency_ms": 12},
                ],
                "entities": {
                    "dependencies_message": "Required Home Assistant entities are ready.",
                    "device_message": "Device status refreshed.",
                    "dependency_entities": {
                        "switch.refrigerator_cubed_ice": {"ok": True, "state": "off", "friendly_name": "Refrigerator Cubed ice"},
                    },
                },
                "recent_issues": [{"event_type": "vacuum", "message": "Test warning.", "payload": {"event": "returning"}}],
            },
            "recent_events": [{"event_type": "doorbell", "message": "Front doorbell pressed."}],
        }

        html = web_module.render_page(state)
        self.assertIn("Viper Core", html)
        self.assertIn('href="?page=doorbells"', html)
        self.assertIn("Vacuum Messages", html)
        self.assertIn("Speakers", html)
        self.assertIn("Recent Events", html)

        ha_status = web_module.render_page(state, "ha-status")
        self.assertIn("Home Assistant Status", ha_status)
        self.assertIn("CPU", ha_status)
        self.assertIn("Memory", ha_status)
        self.assertIn("Add-on Data", ha_status)
        self.assertIn("Speaker Health", ha_status)
        self.assertIn("office sonos", ha_status.lower())
        self.assertIn("Entity Health", ha_status)
        self.assertIn("switch.refrigerator_cubed_ice", ha_status)
        self.assertIn("Recent Issues", ha_status)

        doorbells = web_module.render_page(state, "doorbells")
        self.assertIn("When Motion Happens", doorbells)
        self.assertIn("Still Image AI System", doorbells)
        self.assertIn("Normal Doorbell Mode", doorbells)
        self.assertIn("Still Image", doorbells)
        self.assertIn("Live Narration", doorbells)
        self.assertIn("Smart Still, Then Live If Unclear", doorbells)
        self.assertIn("Prompt Editor", doorbells)
        self.assertIn("Prompt Style", doorbells)
        self.assertIn("Custom Prompt", doorbells)
        self.assertIn("Advanced: Normal doorbell AI mode", doorbells)
        self.assertIn("Test Front Normal Flow", doorbells)
        self.assertIn("Test Back Normal Flow", doorbells)
        self.assertNotIn("Test Front Live Clip", doorbells)
        self.assertNotIn("Test Back Live Clip", doorbells)
        self.assertIn("Test Front Live", doorbells)
        self.assertIn("Test Back Live", doorbells)
        self.assertIn("data-hide-when-live", doorbells)
        self.assertIn("data-show-when-live", doorbells)
        self.assertIn("OpenAI GPT Live Video", doorbells)
        self.assertIn("force_confirmation", doorbells)
        self.assertIn("Describe the current scene immediately during tests", doorbells)
        self.assertIn("Uses Gemini Live for video understanding and live speech.", doorbells)
        self.assertIn("Speaker Update Timing, Seconds", doorbells)
        self.assertIn("live_speaker_chunk_seconds", doorbells)
        self.assertIn('name="doorbell_live_video_seconds" type="number" min="25" max="120"', doorbells)
        self.assertIn('id="live_total_seconds"', doorbells)
        self.assertIn("params.get('live')", doorbells)
        self.assertNotIn("Front Snapshot", doorbells)
        self.assertNotIn("Back Snapshot", doorbells)
        self.assertNotIn("front_door_camera_entity", doorbells)
        self.assertNotIn("back_door_camera_entity", doorbells)
        self.assertNotIn('name="ai_style_front_photo"', doorbells)
        self.assertNotIn('name="ai_style_back_photo"', doorbells)
        self.assertNotIn('name="ai_style_manual_video"', doorbells)
        self.assertNotIn('name="ai_style_smart_video"', doorbells)
        self.assertNotIn('name="ai_style_detailed_video"', doorbells)
        self.assertNotIn("rtsp://hidden/front", doorbells)
        self.assertNotIn("Front Door Stream URL", doorbells)

        chimes = web_module.render_page(state, "chimes")
        self.assertIn("Upload Chime File", chimes)
        self.assertIn("Fridge Closed", chimes)
        self.assertIn("Freezer Closed", chimes)
        self.assertIn("Manage Uploaded Chime Files", chimes)
        self.assertIn('id="chime_test_status"', chimes)
        self.assertIn('id="chime_assignment_status"', chimes)
        self.assertIn('data-async="true"', chimes)
        self.assertIn('Test Selected Chime', chimes)
        self.assertIn('data-test-selected-chime="true"', chimes)
        self.assertIn('data-test-file-chime="true"', chimes)
        self.assertIn("function viperBasePath()", chimes)
        self.assertIn("function viperUrl(path)", chimes)
        self.assertIn("postChimeTest(payload", chimes)
        self.assertIn("querySelector('select[name=\"filename\"]')", chimes)
        self.assertIn('X-Viper-Async', chimes)
        self.assertIn('URLSearchParams', chimes)
        self.assertIn('application/x-www-form-urlencoded', chimes)

        refrigerator = web_module.render_page(state, "refrigerator")
        self.assertIn("Test Fridge Closed", refrigerator)
        self.assertIn("Test Freezer Closed", refrigerator)

        diagnostics = web_module.render_page(state, "diagnostics")
        self.assertIn("Send Pushover Test", diagnostics)

        speakers = web_module.render_page(state, "speakers")
        self.assertIn("office sonos", speakers.lower())

        vacuum_controls = web_module.render_page(state, "vacuum-controls")
        self.assertIn("Advanced Vacuum Controls", vacuum_controls)
        self.assertIn("Set Suction Speed", vacuum_controls)
        self.assertIn("max_plus", vacuum_controls)
        self.assertIn("Dock Empty Mode", vacuum_controls)
        self.assertIn("Empty Dock Now", vacuum_controls)
        self.assertIn("Refresh Room Choices", vacuum_controls)
        self.assertIn("Choose Rooms To Clean", vacuum_controls)
        self.assertIn("Cleaning Job Mode", vacuum_controls)
        self.assertIn("Vacuum Only", vacuum_controls)
        self.assertIn("Kitchen", vacuum_controls)
        self.assertIn("Living room", vacuum_controls)
        self.assertIn("Cinderella mop mode", vacuum_controls)
        self.assertNotIn("Cinderella dock empty mode", vacuum_controls)
        self.assertIn("number.cinderella_water_flow", vacuum_controls)

        vacuum_messages = web_module.render_page(state, "vacuum-messages")
        self.assertIn("Robot Message Studio", vacuum_messages)
        self.assertIn("cinderella_departure", vacuum_messages)
        self.assertIn("Specific Error Messages JSON", vacuum_messages)
        self.assertIn('action="/ui/settings"', vacuum_messages)

        voice = web_module.render_page(state, "voice")
        self.assertIn("Voice Behavior", voice)
        self.assertIn("Gemini TTS", voice)
        self.assertIn("OpenAI TTS", voice)
        self.assertIn("OpenAI Voice", voice)
        self.assertIn("coral", voice)
        self.assertIn("Speech Speed", voice)
        self.assertIn("Very Fast", voice)
        self.assertIn("Test Voice", voice)
        self.assertIn('data-tts-engine="gemini"', voice)
        self.assertIn('data-tts-engine="openai" hidden', voice)
        self.assertIn("function updateVoiceEngineOptions()", voice)
        self.assertIn("const selectedEngine", voice)
        self.assertIn("getAttribute('formaction')", voice)
        self.assertNotIn("submitter.formAction", voice)
        for page in [
            html,
            doorbells,
            chimes,
            refrigerator,
            diagnostics,
            speakers,
            vacuum_controls,
            vacuum_messages,
            voice,
        ]:
            self.assertNotIn('action="ui/', page)

    def test_viper_core_health_server_normalizes_ingress_paths(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        health_module = importlib.import_module("viper_core.health_server")

        self.assertEqual(health_module._viper_path("/api/hassio_ingress/token/ui/chimes/test"), "/ui/chimes/test")
        self.assertEqual(health_module._viper_path("/api/hassio_ingress/token/ui/voice/test"), "/ui/voice/test")
        self.assertEqual(health_module._viper_path("/api/hassio_ingress/token/ui/voice/settings"), "/ui/voice/settings")
        self.assertEqual(health_module._viper_path("/api/hassio_ingress/token/chimes/ding.mp3"), "/chimes/ding.mp3")
        self.assertEqual(health_module._viper_path("/api/hassio_ingress/token/tts/test.wav"), "/tts/test.wav")
        self.assertEqual(health_module._viper_path("/api/hassio_ingress/token/live-audio/front-123.mp3"), "/live-audio/front-123.mp3")
        self.assertEqual(health_module._viper_path("/ui/chimes/test"), "/ui/chimes/test")
        self.assertEqual(health_module._viper_path("/ui/voice/test"), "/ui/voice/test")

    def test_viper_core_health_server_parses_cast_audio_ranges(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        health_module = importlib.import_module("viper_core.health_server")

        self.assertEqual(health_module._parse_byte_range("bytes=0-1", 10), (0, 1))
        self.assertEqual(health_module._parse_byte_range("bytes=4-", 10), (4, 9))
        self.assertEqual(health_module._parse_byte_range("bytes=-3", 10), (7, 9))
        self.assertEqual(health_module._parse_byte_range("bytes=0-99", 10), (0, 9))
        self.assertIsNone(health_module._parse_byte_range("items=0-1", 10))
        self.assertIsNone(health_module._parse_byte_range("bytes=10-12", 10))
        self.assertIsNone(health_module._parse_byte_range("bytes=6-2", 10))
        self.assertIsNone(health_module._parse_byte_range("bytes=0-1,4-5", 10))

    def test_viper_core_doorbell_session_page_shows_replay_details(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        health_module = importlib.import_module("viper_core.health_server")
        live_module = importlib.import_module("viper_core.live")

        session = live_module.create_live_session("front")
        live_module._update_live_session(
            session,
            status="replay",
            audio_url="http://viper-core.local:8099/tts/replay.wav",
            message="Front door: A visitor left.",
            completed_at=2000,
            expires_at=5600,
            speaker_chunks=3,
            live_audio_url="http://viper-core.local:8099/live-audio/front-123.mp3",
            live_audio_targets=2,
            last_speaker_result="Played live audio chunk 3 on 2 speaker target(s) in 120ms.",
        )

        original_localtime = time.localtime
        with patch.object(health_module.time, "time", return_value=3800), \
             patch.object(health_module.time, "localtime", side_effect=lambda value: original_localtime(value)):
            html = health_module._doorbell_session_page(session)

        self.assertIn("Front Door Narration Replay", html)
        self.assertIn("Status:", html)
        self.assertIn("Live audio stream:", html)
        self.assertIn("Live stream speaker targets:", html)
        self.assertIn("Speaker chunks:", html)
        self.assertIn("Played live audio chunk 3 on 2 speaker target(s)", html)
        self.assertIn("Replay expires:", html)
        self.assertIn("in about 30 minutes", html)
        self.assertIn("http://viper-core.local:8099/tts/replay.wav", html)

    def test_viper_core_control_api_sends_hvac_and_vacuum_commands(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        control_module = importlib.import_module("viper_core.control")

        class FakeHa:
            def __init__(self):
                self.calls = []
                self.states = {
                    "vacuum.cinderella": {"state": "docked", "attributes": {"friendly_name": "Cinderella", "fan_speed": "balanced", "fan_speed_list": ["quiet", "balanced", "max"]}},
                    "sensor.cinderella_status": {"state": "charging", "attributes": {}},
                    "select.cinderella_mop_mode": {"state": "standard", "attributes": {"friendly_name": "Cinderella mop mode", "options": ["standard", "deep"]}},
                    "select.cinderella_dock_empty_mode": {"state": "smart", "attributes": {"friendly_name": "Cinderella dock empty mode", "options": ["unknown", "smart", "light", "balanced", "max"]}},
                    "select.cinderella_mop_intensity": {"state": "medium", "attributes": {"friendly_name": "Cinderella mop intensity", "options": ["off", "medium", "high"]}},
                    "number.cinderella_water_flow": {"state": "2", "attributes": {"friendly_name": "Cinderella water flow", "min": 1, "max": 3, "step": 1}},
                }

            def available(self):
                return True

            def call_service(self, service, payload, return_response=False):
                self.calls.append((service, payload))
                entity_id = payload.get("entity_id")
                if service == "climate/set_temperature":
                    self.states[entity_id] = {"state": payload.get("hvac_mode", "cool"), "attributes": {"temperature": payload["temperature"]}}
                if service == "roborock/get_maps":
                    return {
                        "service_response": {
                            entity_id: {
                                "maps": [
                                    {"name": "", "rooms": {"1": "Living room", "7": "Kitchen"}}
                                ]
                            }
                        }
                    }
                if service == "vacuum/send_command" and payload.get("command") == "set_dust_collection_mode":
                    mode_map = {0: "smart", 1: "light", 2: "balanced", 4: "max"}
                    self.states["select.cinderella_dock_empty_mode"]["state"] = mode_map.get((payload.get("params") or {}).get("mode"), "unknown")
                if service == "vacuum/set_fan_speed" and entity_id in self.states:
                    self.states[entity_id]["attributes"]["fan_speed"] = payload.get("fan_speed")
                elif service == "select/select_option" and entity_id in self.states:
                    self.states[entity_id]["state"] = payload.get("option")
                elif service == "number/set_value" and entity_id in self.states:
                    self.states[entity_id]["state"] = str(payload.get("value"))
                return []

            def get_state(self, entity_id):
                if entity_id in self.states:
                    return self.states[entity_id]
                return {"state": "cool", "attributes": {"temperature": 70, "fan_mode": "auto", "swing_mode": "vertical"}}

            def get_states(self):
                return [dict(value, entity_id=entity_id) for entity_id, value in self.states.items()]

        state_path = root / ".pytest_viper_core_control_api_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            fake_ha = FakeHa()
            api = control_module.ControlApi(control_module.ControlState(state_path, profile="legacy"), fake_ha)

            hvac = api.handle_post("/api/control/hvac", {
                "entity_id": "climate.office_heat_pump_alexa",
                "mode": "cool",
                "temperature": "68",
            })
            vacuum = api.handle_post("/api/control/vacuum", {"action": "dock"})
            suction = api.handle_post("/api/control/vacuum/entity", {"entity_id": "vacuum.cinderella", "fan_speed": "max"})
            empty = api.handle_post("/api/control/vacuum/entity", {"entity_id": "vacuum.cinderella", "command": "app_start_collect_dust"})
            select = api.handle_post("/api/control/vacuum/entity", {"entity_id": "select.cinderella_mop_mode", "option": "deep"})
            dock_mode = api.handle_post("/api/control/vacuum/entity", {"entity_id": "select.cinderella_dock_empty_mode", "option": "max"})
            number = api.handle_post("/api/control/vacuum/entity", {"entity_id": "number.cinderella_water_flow", "value": "3"})
            room_refresh = api.handle_post("/api/control/vacuum/rooms", {"entity_id": "vacuum.cinderella"})
            rooms = api.handle_post("/api/control/vacuum/room_clean", {"segments": ["16", "17"], "repeat": "2", "vacuum_cleaning_mode": "vacuum_only"})
            devices = api.device_status()

            self.assertTrue(hvac["ok"])
            self.assertTrue(vacuum["ok"])
            self.assertTrue(suction["ok"])
            self.assertTrue(suction["confirmed"])
            self.assertTrue(empty["ok"])
            self.assertTrue(select["ok"])
            self.assertTrue(select["confirmed"])
            self.assertTrue(dock_mode["ok"])
            self.assertTrue(dock_mode["confirmed"])
            self.assertTrue(number["ok"])
            self.assertTrue(number["confirmed"])
            self.assertTrue(room_refresh["ok"])
            self.assertEqual([room["name"] for room in room_refresh["rooms"]], ["Kitchen", "Living room"])
            self.assertTrue(rooms["ok"])
            self.assertEqual(rooms["mode"], "vacuum_only")
            self.assertNotIn(("climate/set_hvac_mode", {"entity_id": "climate.office_heat_pump_alexa", "hvac_mode": "cool"}), fake_ha.calls)
            self.assertIn(("climate/set_temperature", {"entity_id": "climate.office_heat_pump_alexa", "hvac_mode": "cool", "temperature": 68.0}), fake_ha.calls)
            self.assertIn(("vacuum/return_to_base", {"entity_id": "vacuum.cinderella"}), fake_ha.calls)
            self.assertIn(("vacuum/set_fan_speed", {"entity_id": "vacuum.cinderella", "fan_speed": "max"}), fake_ha.calls)
            self.assertIn(("vacuum/send_command", {"entity_id": "vacuum.cinderella", "command": "app_start_collect_dust"}), fake_ha.calls)
            self.assertIn(("select/select_option", {"entity_id": "select.cinderella_mop_mode", "option": "deep"}), fake_ha.calls)
            self.assertIn(("vacuum/send_command", {"entity_id": "vacuum.cinderella", "command": "set_dust_collection_mode", "params": {"mode": 4}}), fake_ha.calls)
            self.assertIn(("number/set_value", {"entity_id": "number.cinderella_water_flow", "value": 3.0}), fake_ha.calls)
            self.assertIn(("roborock/get_maps", {"entity_id": "vacuum.cinderella"}), fake_ha.calls)
            self.assertIn(("select/select_option", {"entity_id": "select.cinderella_mop_intensity", "option": "off"}), fake_ha.calls)
            self.assertIn(("vacuum/send_command", {"entity_id": "vacuum.cinderella", "command": "app_segment_clean", "params": [{"segments": [16, 17], "repeat": 2}]}), fake_ha.calls)
            self.assertEqual(devices["vacuum"]["state"], "docked")
            self.assertTrue(devices["vacuum_controls"])
            self.assertTrue(devices["heat_pumps"])

            settings = api.handle_post("/api/control/settings", {
                "doorbell_video_mode": "live",
                "ai_style_default": "custom",
                "ai_custom_default": "Describe what matters most.",
            })
            self.assertTrue(settings["ok"])
            saved = settings["state"]["settings"]
            self.assertEqual(saved["doorbell_video_mode"], "live")
            self.assertTrue(all(value == "custom" for value in saved["ai_description_styles"].values()))
            self.assertTrue(all(value == "Describe what matters most." for value in saved["ai_custom_descriptions"].values()))
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_vacuum_control_reports_unconfirmed_state(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        control_module = importlib.import_module("viper_core.control")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def get_state(self, entity_id):
                return {"state": "docked", "attributes": {"fan_speed": "quiet", "fan_speed_list": ["quiet", "max"]}}

        state_path = root / ".pytest_viper_core_vacuum_unconfirmed_state.json"
        original_timeout = control_module.VACUUM_CONFIRM_TIMEOUT_SECONDS
        original_poll = control_module.VACUUM_CONFIRM_POLL_SECONDS
        try:
            control_module.VACUUM_CONFIRM_TIMEOUT_SECONDS = 0.01
            control_module.VACUUM_CONFIRM_POLL_SECONDS = 0.01
            if state_path.exists():
                state_path.unlink()
            fake_ha = FakeHa()
            api = control_module.ControlApi(control_module.ControlState(state_path, profile="legacy"), fake_ha)
            result = api.handle_post("/api/control/vacuum/entity", {"entity_id": "vacuum.cinderella", "fan_speed": "max"})
            self.assertFalse(result["ok"])
            self.assertFalse(result["confirmed"])
            self.assertIn("still reports", result["message"])
            self.assertIn(("vacuum/set_fan_speed", {"entity_id": "vacuum.cinderella", "fan_speed": "max"}), fake_ha.calls)
        finally:
            control_module.VACUUM_CONFIRM_TIMEOUT_SECONDS = original_timeout
            control_module.VACUUM_CONFIRM_POLL_SECONDS = original_poll
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_voice_settings_and_gemini_tts_playback(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, *_args):
                return []

        state_path = root / ".pytest_viper_core_voice_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            state = control_state.set_settings({
                "tts_engine": "openai",
                "ai_provider": "openai",
                "gemini_tts_voice": "Kore",
                "gemini_tts_speed": "fast",
                "gemini_tts_style": "firm and clear",
                "gemini_tts_model": "gemini-3.1-flash-tts-preview",
                "gemini_api_key": "key",
                "openai_api_key": "openai-key",
                "openai_vision_model": "gpt-5.6-terra",
                "openai_tts_model": "gpt-4o-mini-tts",
                "openai_tts_voice": "nova",
                "openai_tts_speed": "fast",
                "openai_tts_instructions": "bright and clear",
            })
            self.assertEqual(state["settings"]["tts_engine"], "openai")
            self.assertEqual(state["settings"]["ai_provider"], "openai")
            self.assertEqual(state["settings"]["gemini_tts_voice"], "Kore")
            self.assertEqual(state["settings"]["gemini_tts_speed"], "fast")
            self.assertEqual(state["settings"]["openai_tts_voice"], "nova")
            self.assertEqual(state["settings"]["openai_tts_speed"], "fast")
            self.assertEqual(state["settings"]["openai_vision_model"], "gpt-6.2-astra")
            self.assertTrue(state["settings"]["openai_configured"])
            self.assertNotIn("openai_api_key", state["settings"])

            fake_ha = FakeHa()
            processor = events_module.EventProcessor(
                config_module.CoreConfig(tts_targets=["media_player.entryway_speaker"]),
                fake_ha,
                control_state,
            )
            with patch.object(events_module.tts, "generate_openai_tts", return_value={
                "filename": "test.wav",
                "media_source": "media-source://media_source/local/viper_core_tts/test.wav",
                "mime_type": "audio/wav",
            }), patch.object(events_module.tts, "delete_tts_later") as delete_tts_later:
                processor.handle("voice_test", {"message": "Voice test"})

            self.assertIn(
                (
                    "media_player/play_media",
                    {
                        "entity_id": "media_player.entryway_speaker",
                        "media_content_id": "media-source://media_source/local/viper_core_tts/test.wav",
                        "media_content_type": "audio/wav",
                    },
                ),
                fake_ha.calls,
            )
            self.assertFalse(any(call[0] == "tts.google_say" for call in fake_ha.calls))
            self.assertFalse(any(call[0] == "notify.alexa_media" for call in fake_ha.calls))
            self.assertFalse(any(call[0] == "notify.pushover" for call in fake_ha.calls))
            delete_tts_later.assert_called_once_with("test.wav")

            fake_ha.calls.clear()
            with patch.object(events_module.tts, "generate_openai_tts", side_effect=RuntimeError("quota exceeded")), patch.object(events_module.tts, "delete_tts_later") as delete_tts_later:
                failed = processor.handle("voice_test", {"message": "Voice test"})
            self.assertFalse(failed["ok"])
            self.assertIn("Openai TTS failed", failed["message"])
            self.assertFalse(any(call[0] == "tts.google_say" for call in fake_ha.calls))
            self.assertFalse(any(call[0] == "tts_get_url" for call in fake_ha.calls))
            delete_tts_later.assert_not_called()
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_openai_tts_uses_cast_friendly_mp3(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        tts_module = importlib.import_module("viper_core.tts")

        from unittest.mock import MagicMock
        socket = MagicMock()
        socket.__enter__.return_value = socket
        socket.recv.side_effect = [
            '{"type":"session.updated"}',
            '{"type":"response.output_audio.delta","delta":"AAA="}',
            '{"type":"response.done","response":{"status":"completed"}}',
        ]
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(tts_module, "TTS_DIR", Path(tmp) / "tts"), \
             patch.object(tts_module, "MEDIA_TTS_DIR", Path(tmp) / "media" / "viper_core_tts"), \
             patch("websockets.sync.client.connect", return_value=socket) as connect:
            result = tts_module.generate_openai_tts("Vacuum update.", {"openai_api_key": "key"})
            self.assertEqual(result["path"].read_bytes()[:4], b"RIFF")
        self.assertIn("model=gpt-realtime-2.1-mini", connect.call_args.args[0])
        self.assertTrue(result["filename"].endswith(".wav"))
        self.assertEqual(result["mime_type"], "audio/wav")
        self.assertIn("/viper_core_tts/openai_", result["media_source"])

    def test_viper_core_ai_tts_prefers_direct_url_for_ha_speakers(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

        with tempfile.TemporaryDirectory() as tmp:
            control_state = control_module.ControlState(Path(tmp) / "state.json", profile="legacy")
            control_state.set_settings({
                "tts_engine": "openai",
                "speaker_base_url": "http://192.168.4.36:8099",
                "openai_api_key": "key",
            })
            processor = events_module.EventProcessor(
                config_module.CoreConfig(tts_targets=["media_player.entryway_speaker"]),
                FakeHa(),
                control_state,
            )
            with patch.object(events_module.tts, "generate_openai_tts", return_value={
                "filename": "test.mp3",
                "media_source": "media-source://media_source/local/viper_core_tts/test.mp3",
                "mime_type": "audio/mpeg",
            }), patch.object(events_module.tts, "delete_tts_later"):
                result = processor._speak("Test", "Vacuum update.", "utilities")

        self.assertTrue(result["sent"])
        self.assertIn(
            (
                "media_player/play_media",
                {
                    "entity_id": "media_player.entryway_speaker",
                    "media_content_id": "http://192.168.4.36:8099/tts/test.mp3",
                    "media_content_type": "audio/mpeg",
                },
            ),
            processor.ha.calls,
        )

    def test_viper_core_doorbell_live_mode_uses_live_video_first(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def available(self):
                return True

            def call_service(self, *_args):
                return []

            def create_notification(self, *_args):
                return []

        state_path = root / ".pytest_viper_core_live_mode_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.set_settings({"doorbell_video_mode": "live"})
            processor = events_module.EventProcessor(config_module.CoreConfig(), FakeHa(), control_state)
            with patch.object(events_module.live, "gemini_true_live_doorbell_events", return_value=[{"event": "done"}]) as true_live, \
                 patch.object(events_module.vision, "describe_live_doorbell", return_value="Live person at the door.") as live, \
                 patch.object(events_module.vision, "describe_doorbell", return_value="Still should not run.") as still:
                result = processor.handle("doorbell", {"door": "front", "action": "pressed"})

            self.assertTrue(result["ok"])
            self.assertEqual(result["message"], "Front door live doorbell stream is starting.")
            true_live.assert_called_once()
            live.assert_not_called()
            still.assert_not_called()
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_doorbell_web_tests_bypass_disarmed_state(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def available(self):
                return True

            def call_service(self, *_args):
                return []

            def create_notification(self, *_args):
                return []

        state_path = root / ".pytest_viper_core_web_test_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.set_armed(False)
            processor = events_module.EventProcessor(config_module.CoreConfig(), FakeHa(), control_state)
            with patch.object(events_module.vision, "describe_doorbell", return_value="Test person at the door.") as describe:
                ignored = processor.handle("doorbell", {"door": "front", "action": "pressed"})
                tested = processor.handle("doorbell", {"door": "front", "action": "pressed", "test": True, "source": "manual_web"})

            self.assertIn("disarmed", ignored["message"])
            self.assertTrue(tested["ok"])
            self.assertEqual(tested["message"], "Front door: Test person at the door.")
            describe.assert_called_once()
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_vacuum_uses_saved_cinderella_messages(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

            def create_notification(self, title, message):
                self.calls.append(("persistent_notification/create", {"title": title, "message": message}))

        with tempfile.TemporaryDirectory() as tmp:
            control_state = control_module.ControlState(Path(tmp) / "state.json", profile="legacy")
            control_state.set_settings({
                "cinderella_departure": "Custom launch line.",
                "cinderella_dock_error_templates": "Dock says nope: {error}.",
                "cinderella_specific_errors_json": '{"dock_duct_blockage": ["Custom duct warning."]}',
            })
            fake_ha = FakeHa()
            processor = events_module.EventProcessor(config_module.CoreConfig(), fake_ha, control_state)

            departure = processor.handle("vacuum", {"event": "departure"})
            dock_error = processor.handle("vacuum", {"event": "error", "error": "duct_blockage", "source": "dock"})

        self.assertEqual(departure["message"], "Custom launch line.")
        self.assertEqual(dock_error["message"], "Custom duct warning.")
        self.assertTrue(any(call[1].get("message") == "Custom launch line." for call in fake_ha.calls if isinstance(call[1], dict)))

    def test_viper_core_openai_vision_helpers_extract_text(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        vision_module = importlib.import_module("viper_core.vision")

        self.assertEqual(
            vision_module._extract_openai_text({"output_text": "A person is at the door."}),
            "A person is at the door.",
        )
        self.assertEqual(
            vision_module._extract_openai_text({"output": [{"content": [{"text": "Package on the porch."}]}]}),
            "Package on the porch.",
        )

    def test_viper_core_tts_defaults_are_fast(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        control_module = importlib.import_module("viper_core.control")
        tts_module = importlib.import_module("viper_core.tts")

        state_path = root / ".pytest_viper_core_fast_tts_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            settings = control_state.public_state()["settings"]
            self.assertEqual(settings["gemini_tts_speed"], "fast")
            self.assertEqual(settings["openai_tts_speed"], "fast")
            self.assertEqual(tts_module._openai_speed("normal"), 1.0)
            self.assertEqual(tts_module._openai_speed("fast"), 1.1)
            self.assertEqual(tts_module._openai_speed("very_fast"), 1.2)
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_pushover_test_uses_direct_keys_without_audio(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        control_module = importlib.import_module("viper_core.control")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def __init__(self):
                self.calls = []

            def available(self):
                return True

            def call_service(self, service, payload):
                self.calls.append((service, payload))
                return []

        state_path = root / ".pytest_viper_core_pushover_state.json"
        try:
            if state_path.exists():
                state_path.unlink()
            control_state = control_module.ControlState(state_path, profile="legacy")
            control_state.set_settings({"pushover_user_key": "user", "pushover_api_token": "token"})
            fake_ha = FakeHa()
            processor = events_module.EventProcessor(config_module.CoreConfig(), fake_ha, control_state)

            with patch.object(events_module, "_send_pushover") as send_pushover:
                result = processor.handle("pushover_test", {"title": "Test", "message": "Hello"})

            self.assertTrue(result["ok"])
            send_pushover.assert_called_once_with("token", "user", "Test", "Hello")
            self.assertFalse(fake_ha.calls)
        finally:
            if state_path.exists():
                state_path.unlink()

    def test_viper_core_direct_pushover_doorbell_includes_live_link(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def available(self):
                return True

            def call_service(self, *_args):
                return []

            def create_notification(self, *_args):
                return []

        processor = events_module.EventProcessor(
            config_module.CoreConfig(
                notification_service="persistent_notification.create",
                tts_service="",
                alexa_notify_service="",
                pushover_user_key="user",
                pushover_api_token="token",
                external_base_url="http://viper-core.local:8099",
            ),
            FakeHa(),
        )

        with patch.object(events_module.vision, "describe_doorbell", return_value="Doorbell AI result."), \
             patch.object(events_module, "_send_pushover") as send_pushover:
            processor.handle("doorbell", {"door": "back", "action": "pressed"})

        send_pushover.assert_called_once_with(
            "token",
            "user",
            "Viper Back Doorbell",
            "Back door: Doorbell AI result.",
            url="http://viper-core.local:8099/?page=doorbells&live=back&mode=gemini_true_live&speak=browser",
            url_title="Open Live Doorbell",
        )

    def test_viper_core_live_doorbell_pushover_uses_stable_session_link(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        config_module = importlib.import_module("viper_core.config")
        events_module = importlib.import_module("viper_core.events")

        class FakeHa:
            def available(self):
                return True

            def call_service(self, *_args):
                return []

            def create_notification(self, *_args):
                return []

        cfg_obj = config_module.CoreConfig(
            notification_service="persistent_notification.create",
            tts_service="",
            alexa_notify_service="",
            pushover_user_key="user",
            pushover_api_token="token",
            external_base_url="http://viper-core.local:8099",
        )
        object.__setattr__(cfg_obj, "doorbell_video_mode", "live")
        processor = events_module.EventProcessor(cfg_obj, FakeHa())

        class FakeThread:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs

            def start(self):
                return None

        with patch.object(events_module.live, "create_live_session", return_value="front-123"), \
             patch.object(events_module.threading, "Thread", FakeThread), \
             patch.object(events_module, "_send_pushover") as send_pushover:
            result = processor.handle("doorbell", {"door": "front", "action": "pressed"})

        self.assertTrue(result["ok"])
        send_pushover.assert_called_once_with(
            "token",
            "user",
            "Viper Front Doorbell",
            "Front door live doorbell stream is starting.",
            url="http://viper-core.local:8099/doorbell/session/front-123",
            url_title="Open Live Doorbell",
        )

    def test_viper_core_live_audio_replay_is_kept_for_an_hour(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        with patch.object(live_module.tts, "TTS_DIR", root), \
             patch.object(live_module.tts, "_write_pcm_wav") as write_wav, \
             patch.object(live_module.tts, "_copy_to_media"), \
             patch.object(live_module.tts, "delete_tts_later") as delete_later, \
             patch.object(live_module.time, "time", return_value=1234.5):
            filename = live_module._write_live_wav(bytearray(b"audio"))

        self.assertEqual(filename, "gemini_live_1234500.wav")
        write_wav.assert_called_once()
        delete_later.assert_called_once_with("gemini_live_1234500.wav", delay_seconds=3600)

    def test_viper_core_live_speaker_streamer_sends_audio_chunks_before_replay(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeControl:
            def speaker_targets(self, category):
                return {"ha": ["media_player.entryway_speaker"], "sonos": [], "alexa": []}

        class FakeHa:
            def __init__(self):
                self.calls = []

            def call_service(self, service, payload):
                self.calls.append((service, payload))

        fake_ha = FakeHa()
        item_queue = queue.Queue()
        with patch.object(live_module, "_write_live_wav", return_value="chunk.wav") as write_wav, \
             patch.object(live_module, "_play_live_audio_on_speakers", return_value=1) as play:
            streamer = live_module._LiveSpeakerStreamer(fake_ha, FakeControl(), type("Config", (), {})(), False, item_queue)
            streamer.add(b"x" * streamer.chunk_bytes)
            streamer.close()

        write_wav.assert_called_once_with(b"x" * streamer.chunk_bytes, prefix="gemini_live_chunk", delete_delay=300)
        play.assert_called_once_with(fake_ha, streamer.control_state, streamer.effective_config, "chunk.wav", "", False)
        self.assertEqual(streamer.played, 1)
        event = item_queue.get_nowait()
        self.assertEqual(event["event"], "speaker_audio")
        self.assertEqual(event["chunk"], 1)
        self.assertEqual(event["played_targets"], 1)

    def test_viper_core_live_speaker_streamer_uses_radio_relay_when_available(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeRelay:
            def __init__(self, session_id, **_kwargs):
                self.session_id = session_id
                self.audio = []
                self.closed = False

            def add(self, data):
                self.audio.append(data)

            def close(self):
                self.closed = True

        class FakeControl:
            def speaker_targets(self, category):
                return {"ha": ["media_player.entryway_speaker"], "sonos": ["192.168.4.34"], "alexa": []}

        fake_config = type("Config", (), {"speaker_base_url": "http://192.168.4.36:8099"})()
        item_queue = queue.Queue()
        with patch.object(live_module.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             patch.object(live_module, "_LiveAudioRelay", FakeRelay), \
             patch.object(live_module, "_play_live_radio_on_speakers", return_value=2) as play_radio, \
             patch.object(live_module, "_write_live_wav") as write_wav:
            streamer = live_module._LiveSpeakerStreamer(object(), FakeControl(), fake_config, False, item_queue, "front-123")
            streamer.add(b"pcm")
            streamer.close()
            with live_module._LIVE_AUDIO_RELAYS_LOCK:
                live_module._LIVE_AUDIO_RELAYS.pop("front-123", None)

        play_radio.assert_called_once()
        write_wav.assert_not_called()
        self.assertEqual(streamer.played, 2)
        self.assertEqual(streamer.relay.audio, [b"pcm"])
        self.assertTrue(streamer.relay.closed)
        event = item_queue.get_nowait()
        self.assertEqual(event["event"], "speaker_audio")
        self.assertIn("Started live audio relay", event["message"])

    def test_viper_core_live_relay_preroll_is_long_enough_for_sonos(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeProcess:
            def __init__(self):
                self.stdin = mock.Mock()
                self.stdout = None
                self.stderr = None

        fake_process = FakeProcess()
        with patch.object(live_module.subprocess, "Popen", return_value=fake_process), \
             patch.object(live_module.threading.Thread, "start", lambda self: None):
            relay = live_module._LiveAudioRelay("front-test")

        expected_bytes = int(live_module.LIVE_RADIO_PREROLL_SECONDS * 24000) * 2
        fake_process.stdin.write.assert_called_once_with(b"\x00" * expected_bytes)
        fake_process.stdin.flush.assert_called_once()
        self.assertGreaterEqual(live_module.LIVE_RADIO_PREROLL_SECONDS, 3.0)

    def test_viper_core_live_relay_does_not_replay_spoken_audio_on_reconnect(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeProcess:
            def __init__(self):
                self.stdin = mock.Mock()
                self.stdout = None
                self.stderr = None

            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

            def kill(self):
                return None

        fake_process = FakeProcess()
        with patch.object(live_module.subprocess, "Popen", return_value=fake_process), \
             patch.object(live_module.threading.Thread, "start", lambda self: None):
            relay = live_module._LiveAudioRelay("front-test")

        relay.history.clear()
        relay.history_size = 0
        relay._broadcast(b"startup-mp3-header")
        relay.add(b"\x01\x02")
        relay._broadcast(b"spoken-audio")

        stream = relay.stream()
        self.assertEqual(next(stream), b"startup-mp3-header")
        self.assertEqual(relay.history_size, len(b"startup-mp3-header"))
        self.assertNotIn(b"spoken-audio", list(relay.history))
        relay.close()

    def test_viper_core_live_relay_writes_silence_keepalive_until_closed(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeProcess:
            def __init__(self):
                self.stdin = mock.Mock()
                self.stdout = None
                self.stderr = None

            def wait(self, timeout=None):
                return 0

            def kill(self):
                return None

        fake_process = FakeProcess()
        with patch.object(live_module.subprocess, "Popen", return_value=fake_process), \
             patch.object(live_module.threading.Thread, "start", lambda self: None):
            relay = live_module._LiveAudioRelay("front-test")

        sleep_calls = {"count": 0}

        def fake_sleep(_seconds):
            sleep_calls["count"] += 1
            if sleep_calls["count"] > 1:
                relay.closed = True

        with patch.object(live_module.time, "sleep", side_effect=fake_sleep):
            relay._pace_input()

        self.assertGreaterEqual(fake_process.stdin.write.call_count, 2)
        paced_bytes = fake_process.stdin.write.call_args_list[-1].args[0]
        self.assertEqual(paced_bytes, b"\x00" * 960)
        relay.close()

    def test_viper_core_live_suppresses_gemini_setup_acknowledgement(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        self.assertTrue(live_module._is_live_setup_acknowledgement("Understood, I'll watch the front door for you."))
        self.assertTrue(live_module._is_live_setup_acknowledgement("I'll only speak when there's something meaningful to report."))
        self.assertFalse(live_module._is_live_setup_acknowledgement("Someone is standing at the front door removing the faceplate."))

    def test_viper_core_true_live_does_not_send_system_prompt_as_user_text(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "ha_addons" / "viper_core" / "viper_core" / "live.py").read_text(encoding="utf-8")

        self.assertNotIn("await _safe_send_text(session, prompt)", source)
        self.assertNotIn("def _safe_send_text", source)
        self.assertIn("Never acknowledge these instructions", source)
        self.assertIn("Do not guess", source)
        self.assertIn("If you are not sure, say you cannot tell", source)
        self.assertIn("_send_live_visual_task(", source)
        self.assertIn("Do not say understood", source)

    def test_viper_core_live_transcript_keeps_best_complete_candidate_for_replay(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        state = {"last_transcript": "", "raw_transcript_parts": []}
        live_module._record_raw_live_transcript(state, "anything.")
        live_module._record_raw_live_transcript(state, "to see")
        live_module._record_raw_live_transcript(state, "dark")
        self.assertFalse(live_module._record_live_transcript(state, "anything."))
        self.assertFalse(live_module._record_live_transcript(state, "to see"))
        self.assertFalse(live_module._record_live_transcript(state, "dark"))
        self.assertFalse(live_module._record_live_transcript(state, "too"))
        self.assertFalse(live_module._record_live_transcript(state, "it is"))
        self.assertTrue(live_module._record_live_transcript(state, "I cannot tell it is too dark to see anything."))
        self.assertFalse(live_module._record_live_transcript(state, "anything."))

        self.assertEqual(state["last_transcript"], "I cannot tell it is too dark to see anything.")
        self.assertEqual(live_module._full_live_transcript(state), "I cannot tell it is too dark to see anything.")
        self.assertEqual(live_module._raw_live_transcript(state), "anything. to see dark")

    def test_viper_core_true_live_uses_continuous_video_pipe(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "ha_addons" / "viper_core" / "viper_core" / "live.py").read_text(encoding="utf-8")
        live_body = source.split("async def _run_gemini_true_live", 1)[1].split("async def _send_live_visual_task", 1)[0]

        self.assertIn("_send_live_video_stream", live_body)
        self.assertNotIn("_capture_single_frame", live_body)
        self.assertNotIn("-frames:v", live_body)
        self.assertIn('"image2pipe"', source)
        self.assertIn('"mjpeg"', source)
        self.assertIn("LIVE_VIDEO_WARMUP_SECONDS", source)
        self.assertIn("LIVE_VIDEO_WARMUP_FRAMES", source)
        self.assertIn("warmup discard", source)
        self.assertIn("LIVE_INITIAL_STABLE_FRAMES", source)
        self.assertIn("stable gate", source)
        self.assertIn("Skipped %s initial stable-gate frame", source)
        self.assertIn("stability_frames", source)
        self.assertIn("allow_output", source)
        self.assertIn("Suppressed Gemini Live pre-gate", source)
        self.assertIn("LIVE_VISUAL_TASK_INTERVAL_SECONDS", source)
        self.assertIn("If the scene changed", source)
        self.assertIn("Focus first on the door, deck, steps, walkway", source)
        self.assertIn("clearly visible in multiple recent frames", source)
        self.assertIn("raw_transcript", source)
        self.assertIn("final_transcript", source)
        self.assertIn("No meaningful change visible", source)
        self.assertIn("sent_frames", source)
        self.assertIn("discarded_frames", source)
        self.assertIn("visual_prompts", source)
        self.assertIn("_write_live_session_debug_artifacts", source)

    def test_viper_core_doorbell_debug_endpoint_saves_temporary_artifacts(self):
        root = Path(__file__).resolve().parents[1]
        source = (
            (root / "ha_addons" / "viper_core" / "viper_core" / "live.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "ha_addons" / "viper_core" / "viper_core" / "control.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "ha_addons" / "viper_core" / "viper_core" / "health_server.py").read_text(encoding="utf-8")
        )

        self.assertIn("/api/doorbell/debug/", source)
        self.assertIn("capture_diagnostic_frames", source)
        self.assertIn("/doorbell-debug/", source)
        self.assertIn("stream.mp4", source)
        self.assertIn("contact_sheet.jpg", source)

    def test_viper_core_doorbell_session_page_shows_video_ai_counts(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")
        health_module = importlib.import_module("viper_core.health_server")

        session = live_module.create_live_session("back")
        live_module._update_live_session(
            session,
            status="replay",
            video_frames_sent=23,
            video_frames_discarded=2,
            visual_prompts_sent=5,
            raw_transcript="I cannot tell. It looks dark.",
            scene_change="contradiction",
            scene_summary="The view looks dark.",
            scene_confidence="low",
            scene_risky_claim="blocked",
            verification_status="unclear",
            verification_summary="UNCLEAR: the view is partially blocked.",
            debug_contact_sheet_url="http://example.test/doorbell-debug/live_back-1/contact_sheet.jpg",
            debug_frame_count=8,
        )

        html = health_module._doorbell_session_page(session)

        self.assertIn("Video frames sent to AI", html)
        self.assertIn("Video frames sent to AI:</strong> 23", html)
        self.assertIn("Warmup frames discarded", html)
        self.assertIn("Warmup frames discarded:</strong> 2", html)
        self.assertIn("Visual check prompts sent", html)
        self.assertIn("Visual check prompts sent:</strong> 5", html)
        self.assertIn("Raw AI words", html)
        self.assertIn("I cannot tell. It looks dark.", html)
        self.assertIn("Scene change", html)
        self.assertIn("contradiction", html)
        self.assertIn("Scene memory", html)
        self.assertIn("Confidence", html)
        self.assertIn("Risky claim", html)
        self.assertIn("Verification", html)
        self.assertIn("UNCLEAR: the view is partially blocked.", html)
        self.assertIn("Saved live frames", html)
        self.assertIn("Open exact frames sent to AI", html)

    def test_viper_core_live_ui_shows_raw_and_final_ai_words(self):
        root = Path(__file__).resolve().parents[1]
        source = (
            (root / "ha_addons" / "viper_core" / "viper_core" / "web_ui.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "ha_addons" / "viper_core" / "viper_core" / "control.py").read_text(encoding="utf-8")
            + "\n"
            + (root / "ha_addons" / "viper_core" / "viper_core" / "live.py").read_text(encoding="utf-8")
        )

        self.assertIn("'raw_transcript'", source)
        self.assertIn("'final_transcript'", source)
        self.assertIn("AI words:", source)
        self.assertIn("Final transcript:", source)
        self.assertIn("Live session output", source)
        self.assertIn("api/live/session/", source)
        self.assertIn("data-live-repeat", source)
        self.assertIn("data-live-describe-now", source)
        self.assertIn("describeLiveNow", source)
        self.assertIn("/describe", source)
        self.assertIn("describe_live_session_now", source)
        self.assertIn("stopLiveDoorbellBackend", source)
        self.assertIn("stop_live_session", source)
        self.assertIn("_LIVE_SESSION_COMMANDS", source)
        self.assertIn("Describe-now prompt sent", source)
        self.assertIn("live session extended", source)
        self.assertIn("LIVE_AUDIO_FLUSH_SECONDS", source)
        self.assertIn("LIVE_TEXT_AUDIO_FALLBACK_MIN_CHARS", source)
        self.assertIn("_speak_live_text_audio_fallback_if_needed", source)
        self.assertIn("_live_text_speech_allowed_after_verification", source)
        self.assertIn("_unverified_live_result_message", source)
        self.assertIn("text_audio_fallback_spoken", source)
        self.assertIn("live_speech_hold_for_verification", source)
        self.assertIn("could not verify the reported", source)
        self.assertIn("Spoke live transcript using TTS", source)
        self.assertIn("_verify_latest_scene_if_needed", source)
        self.assertIn("_describe_now_fallback_if_needed", source)
        self.assertIn("Describe-now fallback answered", source)
        self.assertIn("/stop", source)
        self.assertIn("scene_change", source)
        self.assertIn("Scene memory", source)
        self.assertIn("Scene ", source)
        self.assertIn("Describe the current scene immediately during tests", source)
        self.assertIn("scene_confidence", source)
        self.assertIn("verification_status", source)
        self.assertIn("Open exact frames Gemini saw", source)
        self.assertIn('"event": "session"', source)

    def test_viper_core_live_scene_memory_classifies_updates(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        state = {"scene_summary": "", "scene_history": []}
        first = live_module._record_scene_observation(state, "The deck is empty and the walkway is clear.")
        same = live_module._record_scene_observation(state, "The deck is still empty and the walkway remains clear.")
        contradiction = live_module._record_scene_observation(state, "A person is standing at the door with a package.")

        self.assertEqual(first["change"], "new")
        self.assertEqual(same["change"], "same")
        self.assertEqual(contradiction["change"], "contradiction")
        self.assertEqual(state["scene_summary"], "A person is standing at the door with a package.")

    def test_viper_core_live_scene_confidence_and_risky_claims(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        self.assertEqual(live_module._scene_confidence("A person is clearly visible at the door."), "high")
        self.assertEqual(live_module._scene_risky_claim("A person is clearly visible at the door."), "person")
        self.assertEqual(live_module._scene_confidence("Possibly a package near the steps."), "low")
        self.assertEqual(live_module._scene_risky_claim("The view is obscured by condensation."), "blocked")
        state = {"scene_summary": "", "scene_history": []}
        update = live_module._record_scene_observation(state, "A person is possibly near the walkway.")
        self.assertEqual(update["risky_claim"], "person")
        self.assertEqual(update["verification_status"], "pending")

    def test_viper_core_describe_now_fallback_runs_when_live_ignores_command(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        session_id = live_module.create_live_session("back")
        state = {
            "describe_now_pending": True,
            "describe_now_part_count": 1,
            "raw_transcript_parts": ["first"],
            "config": object(),
            "ha_client": object(),
            "door": "back",
        }
        with patch.object(live_module.vision, "describe_live_doorbell", return_value="No meaningful change visible.") as describe:
            text = live_module._describe_now_fallback_if_needed(state, session_id)

        describe.assert_called_once()
        self.assertEqual(text, "No meaningful change visible.")
        self.assertEqual(live_module.get_live_session(session_id)["last_command"], "Describe-now fallback answered.")

    def test_viper_core_blocks_unverified_risky_live_speech(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        session_id = live_module.create_live_session("front")
        live_module._update_live_session(session_id, verification_status="not confirmed", verification_summary="No person visible.")
        state = {"door": "front"}

        self.assertFalse(
            live_module._live_text_speech_allowed_after_verification(
                state,
                session_id,
                "A person is visible at the front door.",
            )
        )

        live_module._update_live_session(session_id, verification_status="confirmed", verification_summary="Person visible.")
        self.assertTrue(
            live_module._live_text_speech_allowed_after_verification(
                state,
                session_id,
                "A person is visible at the front door.",
            )
        )

    def test_viper_core_unverified_live_result_is_safe(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        session_id = live_module.create_live_session("front")
        live_module._update_live_session(
            session_id,
            scene_risky_claim="package",
            verification_summary="UNCLEAR - no package is clearly visible.",
        )

        message = live_module._unverified_live_result_message("front", session_id)

        self.assertIn("could not verify", message)
        self.assertIn("package", message)
        self.assertNotIn("delivery driver", message.lower())

    def test_viper_core_refrigerator_stale_repair_and_ice_verify_are_present(self):
        root = Path(__file__).resolve().parents[1]
        config_source = (root / "ha_addons" / "viper_core" / "viper_core" / "config.py").read_text(encoding="utf-8")
        events_source = (root / "ha_addons" / "viper_core" / "viper_core" / "events.py").read_text(encoding="utf-8")
        control_source = (root / "ha_addons" / "viper_core" / "viper_core" / "control.py").read_text(encoding="utf-8")
        health_source = (root / "ha_addons" / "viper_core" / "viper_core" / "health_server.py").read_text(encoding="utf-8")

        self.assertIn("smartthings_config_entry_id", config_source)
        self.assertIn("fridge_stale_auto_repair", config_source)
        self.assertIn("_maybe_repair_refrigerator_connection", events_source)
        self.assertIn("homeassistant/reload_config_entry", events_source)
        self.assertIn("Ice maker command did not stick", control_source)
        self.assertIn("state_matches", control_source)
        self.assertIn("self.path", health_source)

    def test_viper_core_live_video_pipe_parses_mjpeg_frames(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeStdout:
            def __init__(self, chunks):
                self.chunks = list(chunks)

            def read(self, _size):
                return self.chunks.pop(0) if self.chunks else b""

        reader = live_module._MjpegFrameReader(FakeStdout([
            b"noise\xff\xd8first",
            b"\xff\xd9gap\xff\xd8second",
            b"\xff\xd9tail",
        ]))

        self.assertEqual(reader.read_frame(), b"\xff\xd8first\xff\xd9")
        self.assertEqual(reader.read_frame(), b"\xff\xd8second\xff\xd9")

    def test_viper_core_live_radio_does_not_wait_for_ha_speaker_start(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        class FakeControl:
            def speaker_targets(self, category):
                return {"ha": ["media_player.slow"], "sonos": ["192.168.4.34"], "alexa": []}

        class SlowHa:
            def call_service(self, service, payload):
                time.sleep(0.25)

        started = time.monotonic()
        with patch("viper_core.events._play_sonos_url") as play_sonos:
            result = live_module._play_live_radio_on_speakers(SlowHa(), FakeControl(), object(), "http://viper/live.mp3", False)
        elapsed = time.monotonic() - started

        play_sonos.assert_called_once()
        self.assertLess(elapsed, 0.2)
        self.assertEqual(result["played"], 2)
        time.sleep(0.3)

    def test_viper_core_sonos_live_radio_uses_rincon_radio_uri(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        events_module = importlib.import_module("viper_core.events")

        calls = []
        with patch.object(events_module, "_sonos_soap", side_effect=lambda endpoint, action, body, timeout=8: calls.append((action, body, timeout))):
            events_module._play_sonos_url("192.168.4.34", "http://viper/live.mp3", radio_title="Viper Doorbell Live")

        set_body = calls[0][1]
        self.assertIn("x-rincon-mp3radio://http://viper/live.mp3", set_body)
        self.assertIn("Viper Doorbell Live", set_body)
        self.assertEqual(calls[0][0], "SetAVTransportURI")
        self.assertEqual(calls[1][0], "Play")

    def test_viper_core_true_live_creates_session_for_manual_radio_relay(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        live_module = importlib.import_module("viper_core.live")

        with patch.object(live_module, "create_live_session", return_value="front-automatic") as create_session:
            created = live_module._session_id_or_create("front", "")
            existing = live_module._session_id_or_create("front", "front-existing")

        create_session.assert_called_once_with("front")
        self.assertEqual(created, "front-automatic")
        self.assertEqual(existing, "front-existing")

    def test_viper_core_health_server_maps_legacy_windows_routes(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        health_module = importlib.import_module("viper_core.health_server")

        broadcast = health_module._legacy_event("/remote/broadcast", {"broadcast_text": "Hello", "channel": "manual"})
        vacuum = health_module._legacy_event("/cinderella", {"event": "victory"})
        doorbell = health_module._legacy_event("/doorbell-webhook/back", {})

        self.assertEqual(broadcast, ("broadcast", {"broadcast_text": "Hello", "channel": "manual", "push": False, "message": "Hello"}))
        self.assertEqual(vacuum, ("vacuum", {"event": "victory"}))
        self.assertEqual(doorbell, ("doorbell", {"door": "back", "action": "pressed"}))

    def test_viper_core_ha_client_reports_missing_dependencies(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        ha_module = importlib.import_module("viper_core.ha")

        client = ha_module.HomeAssistantClient("http://ha", "token")
        states = {
            "switch.refrigerator_cubed_ice": {"state": "off", "attributes": {"friendly_name": "Cubed ice"}},
            "input_boolean.keep_ice_maker_on": {"state": "off", "attributes": {}},
            "input_boolean.ice_maker_auto_refill_running": {"state": "unavailable", "attributes": {}},
        }
        with patch.object(client, "get_state", side_effect=lambda entity_id: states[entity_id]):
            status = client.dependency_status(states.keys())

        self.assertFalse(status["ok"])
        self.assertFalse(status["entities"]["input_boolean.ice_maker_auto_refill_running"]["ok"])
        self.assertEqual(status["entities"]["switch.refrigerator_cubed_ice"]["state"], "off")

    def test_viper_core_ha_client_accepts_unpressed_ring_event(self):
        root = Path(__file__).resolve().parents[1]
        addon_path = str(root / "ha_addons" / "viper_core")
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        ha_module = importlib.import_module("viper_core.ha")

        client = ha_module.HomeAssistantClient("http://ha", "token")
        states = {
            "event.back_door_ding": {"state": "unknown", "attributes": {}},
            "switch.unused": {"state": "unknown", "attributes": {}},
        }
        with patch.object(client, "get_state", side_effect=states.get):
            status = client.dependency_status(states)

        self.assertTrue(status["entities"]["event.back_door_ding"]["ok"])
        self.assertFalse(status["entities"]["switch.unused"]["ok"])


if __name__ == "__main__":
    unittest.main()
