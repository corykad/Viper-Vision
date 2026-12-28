import asyncio
import sys
import threading
import tempfile
import time
import unittest
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha_addons" / "viper_core"))

from viper_core.control import ControlState
from viper_core.events import EventProcessor
from viper_core.ring_camera import (_agent_idle_reason, _agent_limit_reason, _agent_no_visitor_timeout,
                                    _meaningful_agent_transcript, _visitor_is_ending_conversation,
                                    _wait_for_agent_talkback)


class AutoRingAgentTests(unittest.TestCase):
    def setUp(self):
        self.config = SimpleNamespace(doorbell_dedupe_seconds=30, doorbell_video_mode="fast",
                                      doorbell_speaker_service="speaker")
        self.settings = {
            "doorbell_listener_enabled": True,
            "front_door_video_source": "ring_native",
            "front_door_trigger": "event.front_door_ding",
            "front_door_agent_enabled": True,
        }
        self.controls = SimpleNamespace(
            state={"settings": self.settings}, feature_enabled=lambda _feature: True,
            effective_config=lambda _config: self.config,
            public_state=lambda: {"armed": False, "global_mute": False},
        )
        self.ha = Mock()
        self.ha.available.return_value = True
        self.processor = EventProcessor(self.config, self.ha, self.controls)
        self.processor._play_event_chime = Mock()
        self.processor._background_ring_agent_press = Mock()

    def _press(self, **changes):
        payload = {"door": "front", "action": "pressed", "source": "ha_listener",
                   "entity_id": "event.front_door_ding"}
        payload.update(changes)
        return self.processor.handle("doorbell", payload)

    def test_selected_press_starts_agent_even_when_disarmed_and_dedupes(self):
        def immediate_thread(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        with patch("viper_core.events.threading.Thread", side_effect=immediate_thread):
            first = self._press()
            second = self._press()
        self.assertTrue(first["ok"])
        self.assertTrue(second["duplicate"])
        self.processor._background_ring_agent_press.assert_called_once()
        self.processor._play_event_chime.assert_not_called()

    def test_distinct_native_presses_are_not_suppressed_for_thirty_seconds(self):
        first = datetime.now(timezone.utc).isoformat()
        second = datetime.fromtimestamp(time.time() + 1, timezone.utc).isoformat()

        def immediate_thread(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        with patch("viper_core.events.threading.Thread", side_effect=immediate_thread):
            self._press(press_id=first)
            duplicate = self._press(press_id=first)
            self._press(press_id=second)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(self.processor._background_ring_agent_press.call_count, 2)

    def test_motion_and_wrong_entity_do_not_start_agent(self):
        self.processor._notify = Mock()
        with patch("viper_core.events.vision.describe_doorbell", return_value="Person at door"):
            self._press(action="motion", entity_id="event.front_door_motion")
            self._press(entity_id="event.other_ding")
        self.processor._background_ring_agent_press.assert_not_called()

    def test_independent_motion_description_respects_disarmed_and_runs_when_armed(self):
        self.settings.update(front_door_motion_descriptions_enabled=True,
                             front_door_motion_trigger="event.front_door_motion")
        with patch("viper_core.events.threading.Thread") as thread:
            disarmed = self._press(action="motion", entity_id="event.front_door_motion")
        self.assertTrue(disarmed["ok"])
        self.assertIn("disarmed", disarmed["message"].lower())
        thread.assert_not_called()

        self.controls.public_state = lambda: {"armed": True, "global_mute": False}
        with patch("viper_core.events.threading.Thread") as thread:
            armed = self._press(action="motion", entity_id="event.front_door_motion")
        self.assertTrue(armed["ok"])
        self.assertIn("queued", armed["message"])
        thread.assert_called_once()
        self.processor._background_ring_agent_press.assert_not_called()

    def test_armed_viper_ignores_legacy_motion_when_native_visual_motion_owns_door(self):
        self.controls.public_state = lambda: {"armed": True, "global_mute": False}
        self.settings.update(doorbell_motion_enabled=True,
                             front_door_motion_descriptions_enabled=True,
                             front_door_motion_trigger="event.front_door_motion")
        with patch.object(self.processor, "_notify") as notify, \
                patch("viper_core.events.threading.Thread") as thread:
            legacy = self._press(action="motion", source="legacy_router",
                                 entity_id="binary_sensor.front_door_motion")
            native = self._press(action="motion", entity_id="event.front_door_motion")
            press = self._press(press_id=datetime.now(timezone.utc).isoformat())
        self.assertTrue(legacy["duplicate"])
        self.assertIn("legacy Ring router", legacy["message"])
        self.assertFalse(native.get("duplicate", False))
        self.assertTrue(press["ok"])
        self.assertEqual(thread.call_count, 2)
        notify.assert_not_called()

    def test_press_cancels_motion_capture(self):
        self.settings.update(front_door_motion_descriptions_enabled=True,
                             front_door_motion_trigger="event.front_door_motion")
        with patch("viper_core.events.threading.Thread"):
            self._press(action="motion", entity_id="event.front_door_motion")
            stop_event = self.processor._motion_capture_stop["front"]
            self._press(press_id=datetime.now(timezone.utc).isoformat())
        self.assertTrue(stop_event.is_set())
        with patch("viper_core.events.vision.capture_doorbell_frames") as capture:
            EventProcessor._background_motion_description(self.processor, "front", stop_event)
        capture.assert_not_called()

    def test_motion_observation_is_cached_briefly(self):
        stop_event = threading.Event()
        self.processor._notify_visual_owner = Mock()
        with patch.object(stop_event, "wait", return_value=False), \
                patch("viper_core.events.vision.capture_doorbell_frames", return_value=[(b"frame", "image/jpeg")]), \
                patch("viper_core.events.vision.describe_doorbell_frames", return_value="One person carrying a box."):
            EventProcessor._background_motion_description(self.processor, "front", stop_event)
        self.assertEqual(self.processor._agent_visual_context("front")[1], "One person carrying a box.")
        self.processor._notify_visual_owner.assert_called_once()
        self.processor._visual_context["front"] = (time.time() - 46, "Stale person")
        self.assertIsNone(self.processor._agent_visual_context("front"))

    def test_global_mute_suppresses_chime(self):
        self.controls.public_state = lambda: {"armed": False, "global_mute": True}
        with patch("viper_core.events.threading.Thread") as thread:
            self._press()
        self.assertEqual(thread.call_count, 1)
        self.processor._play_event_chime.assert_not_called()

    def test_agent_failure_announces_fallback(self):
        self.processor._handle_ring_eleven_agent_test = Mock(return_value={"ok": False, "message": "Camera unavailable"})
        self.processor._notify = Mock()
        EventProcessor._background_ring_agent_press(self.processor, "front", time.monotonic())
        self.assertEqual(self.processor.recent_events[-1]["event_type"], "ring_eleven_agent_press")
        self.assertFalse(self.processor.recent_events[-1]["ok"])
        self.assertFalse(self.processor._notify.call_args.kwargs["play_chime"])
        self.ha.create_notification.assert_called_once()

    def test_agent_success_reports_actual_visitor_turns(self):
        self.processor._handle_ring_eleven_agent_test = Mock(return_value={
            "ok": True, "turns": [{"transcript": "Just testing."}],
            "end_reason": "visitor_left", "incoming_audio_frames": 100,
        })
        with patch.object(self.processor, "_ring_press_confirmed", return_value=True), \
                patch("viper_core.events.threading.Thread"):
            EventProcessor._background_ring_agent_press(self.processor, "front", time.monotonic())
        record = self.processor.recent_events[-1]
        self.assertEqual(record["payload"]["turn_count"], 1)
        self.assertIn("1 visitor turns", record["message"])

    def test_old_confirmation_does_not_reopen_agent(self):
        self.settings["front_door_agent_confirm_entity"] = "binary_sensor.front_door_ding"
        self.ha.get_state.return_value = {
            "state": "on", "last_changed": "2026-10-25T21:48:56+00:00",
            "last_updated": "2026-10-25T21:48:56+00:00",
        }
        with patch("viper_core.events.time.sleep"):
            self.assertFalse(self.processor._ring_press_confirmed("front", 1792965070.677))
        self.processor._handle_ring_eleven_agent_test = Mock()
        with patch.object(self.processor, "_ring_press_confirmed", return_value=False):
            EventProcessor._background_ring_agent_press(self.processor, "front", time.monotonic(), 1792965070.677)
        self.processor._handle_ring_eleven_agent_test.assert_not_called()
        self.processor._play_event_chime.assert_not_called()

    def test_fresh_confirmation_allows_agent(self):
        self.settings["front_door_agent_confirm_entity"] = "binary_sensor.front_door_ding"
        self.ha.get_state.return_value = {
            "state": "on", "last_changed": "2026-10-25T21:48:56+00:00",
            "last_updated": "2026-10-25T21:48:56+00:00",
        }
        self.assertTrue(self.processor._ring_press_confirmed("front", 1792964936.316))

    def test_native_event_confirms_even_when_binary_sensor_is_latched_on(self):
        pressed_at = time.time()
        press_id = datetime.fromtimestamp(pressed_at, timezone.utc).isoformat()
        self.assertTrue(self.processor._ring_press_confirmed("front", pressed_at, press_id))
        self.ha.get_state.assert_not_called()
        old_id = datetime.fromtimestamp(pressed_at - 60, timezone.utc).isoformat()
        self.assertFalse(self.processor._ring_press_confirmed("front", pressed_at, old_id))

    def test_per_door_setting_defaults_off_and_requires_native_listener(self):
        with tempfile.TemporaryDirectory() as folder:
            state = ControlState(Path(folder) / "state.json")
            self.assertFalse(state.state["settings"]["front_door_agent_enabled"])
            with self.assertRaisesRegex(ValueError, "press listener"):
                state.set_settings({"front_door_agent_enabled": "true"})

    def test_agent_idle_waits_for_visitor_to_finish_speaking(self):
        self.assertIsNone(_agent_idle_reason(True, 100, 119, [], 120))
        self.assertIsNone(_agent_idle_reason(False, 100, 101, [], 140))
        self.assertEqual(_agent_idle_reason(True, 100, None, [], 116), "no_visitor_reply")
        self.assertEqual(_agent_idle_reason(True, 100, 110, [{"transcript": "Hello"}], 129),
                         "visitor_left")

    def test_agent_stops_without_transcribed_visitor_even_if_audio_keeps_arriving(self):
        self.assertFalse(_agent_no_visitor_timeout(100, 114, [], 115))
        self.assertTrue(_agent_no_visitor_timeout(100, None, [], 115))
        self.assertFalse(_agent_no_visitor_timeout(100, 119, [], 120))
        self.assertTrue(_agent_no_visitor_timeout(100, 129, [], 130))
        self.assertFalse(_agent_no_visitor_timeout(100, None, [{"transcript": "Hello"}], 140))

    def test_absolute_limit_is_not_extended_by_audio(self):
        stop_event = threading.Event()
        self.assertIsNone(_agent_limit_reason(stop_event, 100, 269.9))
        self.assertEqual(_agent_limit_reason(stop_event, 100, 270), "duration_limit")
        stop_event.set()
        self.assertEqual(_agent_limit_reason(stop_event, 100, 101), "stopped_by_user")

    def test_agent_waits_for_ring_talkback_after_microphone_is_ready(self):
        async def check():
            microphone = asyncio.Event()
            talkback = asyncio.Event()
            task = asyncio.create_task(_wait_for_agent_talkback(microphone, talkback, settle_seconds=.02))
            microphone.set()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            talkback.set()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            await asyncio.wait_for(task, 1)

        asyncio.run(check())

    def test_disabled_agent_does_not_start_after_press_confirmation(self):
        self.settings["front_door_agent_enabled"] = False
        self.processor._handle_ring_eleven_agent_test = Mock()
        with patch.object(self.processor, "_ring_press_confirmed", return_value=True):
            EventProcessor._background_ring_agent_press(self.processor, "front", time.monotonic())
        self.processor._handle_ring_eleven_agent_test.assert_not_called()
        self.processor._play_event_chime.assert_not_called()

    def test_punctuation_only_transcript_is_not_a_visitor_turn(self):
        self.assertFalse(_meaningful_agent_transcript("..."))
        self.assertFalse(_meaningful_agent_transcript(" ?! "))
        self.assertTrue(_meaningful_agent_transcript("Hello?"))

    def test_explicit_visitor_farewells(self):
        for phrase in ("Goodbye", "Good bye!", "Okay, bye.", "That's all, thanks.",
                       "Nothing else, thank you.", "Have a good day.", "Thanks, have a nice night.",
                       "I have to go.", "Tell Cory I love him. Goodbye."):
            with self.subTest(phrase=phrase):
                self.assertTrue(_visitor_is_ending_conversation(phrase))

    def test_ambiguous_or_quoted_farewells_do_not_disconnect(self):
        for phrase in ("Thanks", "Thank you", "Have a good day? I have a question.",
                       "Tell Cory I said goodbye", "I have to go but first, where is the package?",
                       "Goodbye? Can you hear me?", "No, thank you"):
            with self.subTest(phrase=phrase):
                self.assertFalse(_visitor_is_ending_conversation(phrase))


if __name__ == "__main__":
    unittest.main()
