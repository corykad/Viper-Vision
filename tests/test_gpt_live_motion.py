import asyncio
import json
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ha_addons" / "viper_core"))

from viper_core import live, openai_live
from viper_core.control import ControlApi, ControlState
from viper_core.doorbell_listener import doorbell_transition
from viper_core.events import EventProcessor
from viper_core.web_ui import render_page


class GptLiveMotionTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.controls = ControlState(Path(self.tempdir.name) / "state.json")
        self.controls.set_settings({
            "doorbell_listener_enabled": True,
            "back_door_enabled": True,
            "front_door_video_source": "ring_native",
            "back_door_video_source": "ring_native",
            "front_door_camera_entity": "camera.front_door_live_view",
            "back_door_camera_entity": "camera.back_door_live_view",
            "front_door_trigger": "event.front_door_ding",
            "back_door_trigger": "event.back_door_ding",
            "front_door_motion_trigger": "event.front_door_motion",
            "back_door_motion_trigger": "event.back_door_motion",
            "back_door_gpt_live_motion_enabled": True,
            "openai_live_motion_voice": "cedar",
            "openai_live_motion_cooldown_seconds": 90,
            "tts_engine": "elevenlabs",
            "openai_api_key": "sk-test-secret-key-do-not-log",
        })
        self.controls.set_armed(True)
        self.controls.upsert_speaker(
            "entry way speaker",
            "media_player.entryway_speaker",
            "ha",
            enabled=True,
            routes={"doorbell": True, "fridge": True, "utilities": True},
        )
        self.config = SimpleNamespace(
            doorbell_dedupe_seconds=30,
            doorbell_video_mode="fast",
            doorbell_speaker_service="speaker",
            openai_api_key="",
        )
        self.ha = Mock()
        self.ha.available.return_value = True
        self.ha.websocket_url.return_value = "ws://homeassistant.local:8123/api/websocket"
        self.ha.token = "ha-test-secret-token"
        self.processor = EventProcessor(self.config, self.ha, self.controls)
        self.processor._play_event_chime = Mock()
        self.processor._background_ring_agent_press = Mock()

    def tearDown(self):
        self.tempdir.cleanup()

    def _motion(self, door="back", motion_id="2026-12-27T16:10:00+00:00", **extra):
        payload = {
            "door": door,
            "action": "motion",
            "source": "ha_listener",
            "entity_id": f"event.{door}_door_motion",
            "motion_id": motion_id,
        }
        payload.update(extra)
        return self.processor.handle("doorbell", payload)

    def test_settings_default_off_and_independent_of_visitor_agent(self):
        with tempfile.TemporaryDirectory() as folder:
            state = ControlState(Path(folder) / "state.json")
            self.assertFalse(state.state["settings"]["front_door_gpt_live_motion_enabled"])
            self.assertFalse(state.state["settings"]["back_door_gpt_live_motion_enabled"])
            with self.assertRaisesRegex(ValueError, "Ring camera and motion event"):
                state.set_settings({"front_door_gpt_live_motion_enabled": "true"})
            state.set_settings({
                "doorbell_listener_enabled": True,
                "front_door_camera_entity": "camera.front_door_live_view",
                "front_door_trigger": "event.front_door_ding",
                "back_door_enabled": True,
                "back_door_video_source": "ring_native",
                "back_door_camera_entity": "camera.back_door_live_view",
                "back_door_trigger": "event.back_door_ding",
                "back_door_motion_trigger": "event.back_door_motion",
                "back_door_gpt_live_motion_enabled": True,
                "tts_engine": "elevenlabs",
            })
            self.assertTrue(state.state["settings"]["back_door_gpt_live_motion_enabled"])
            self.assertFalse(state.state["settings"]["back_door_agent_enabled"])
            self.assertEqual(state.state["settings"]["tts_engine"], "elevenlabs")

    def test_listener_emits_motion_with_id_when_only_gpt_live_motion_enabled(self):
        settings = {
            "back_door_enabled": True,
            "doorbell_motion_enabled": False,
            "back_door_motion_descriptions_enabled": False,
            "back_door_gpt_live_motion_enabled": True,
            "back_door_motion_trigger": "event.back_door_motion",
        }
        event = doorbell_transition({
            "entity_id": "event.back_door_motion",
            "old_state": {"state": "2026-12-27T16:00:00+00:00"},
            "new_state": {"state": "2026-12-27T16:05:00+00:00"},
        }, settings)
        self.assertEqual(event, {
            "door": "back",
            "action": "motion",
            "entity_id": "event.back_door_motion",
            "source": "ha_listener",
            "motion_id": "2026-12-27T16:05:00+00:00",
        })

    def test_listener_supports_binary_sensor_motion_trigger(self):
        self.controls.set_settings({"front_door_motion_trigger": "binary_sensor.front_door_motion"})
        self.assertEqual(
            self.controls.state["settings"]["front_door_motion_trigger"],
            "binary_sensor.front_door_motion",
        )
        settings = {
            "front_door_motion_mode": "gpt_live",
            "front_door_gpt_live_motion_enabled": True,
            "front_door_motion_trigger": "binary_sensor.front_door_motion",
        }
        on_event = doorbell_transition({
            "entity_id": "binary_sensor.front_door_motion",
            "old_state": {"state": "off"},
            "new_state": {"state": "on", "last_changed": "2026-12-28T18:31:14+00:00"},
        }, settings)
        self.assertEqual(on_event, {
            "door": "front",
            "action": "motion",
            "entity_id": "binary_sensor.front_door_motion",
            "source": "ha_listener",
            "motion_id": "2026-12-28T18:31:14+00:00",
        })
        off_event = doorbell_transition({
            "entity_id": "binary_sensor.front_door_motion",
            "old_state": {"state": "on"},
            "new_state": {"state": "off", "last_changed": "2026-12-28T18:34:17+00:00"},
        }, settings)
        self.assertIsNone(off_event)

    def test_disabled_door_does_not_start_gpt_live_motion(self):
        self.controls.set_armed(False)
        with patch("viper_core.events.threading.Thread") as thread_mock:
            result = self._motion(door="front")
        self.assertTrue(result["ok"])
        self.assertIn("disarmed", result["message"].lower())
        thread_mock.assert_not_called()
        self.processor._background_ring_agent_press.assert_not_called()

    def test_disarmed_skips_gpt_live_and_still_photo_motion_with_zero_ai_calls(self):
        self.controls.set_armed(False)
        with patch("viper_core.events.threading.Thread") as thread_mock, \
                patch("viper_core.openai_live_parent.run") as parent_mock:
            gpt_result = self._motion(door="back", motion_id="disarmed-gpt")
        self.assertTrue(gpt_result["ok"])
        self.assertIn("disarmed", gpt_result["message"].lower())
        self.assertEqual(self.processor.gpt_live_motion_status()["back"]["reason"], "disarmed")
        thread_mock.assert_not_called()
        parent_mock.assert_not_called()

        self.controls.set_settings({"back_door_motion_mode": "still_photo_announce"})
        with patch("viper_core.events.threading.Thread") as thread_mock, \
                patch("viper_core.events.vision.capture_doorbell_frames") as cap_mock:
            still_result = self._motion(door="back", motion_id="disarmed-still")
        self.assertTrue(still_result["ok"])
        self.assertIn("disarmed", still_result["message"].lower())
        thread_mock.assert_not_called()
        cap_mock.assert_not_called()

    def test_motion_starts_15s_bounded_gpt_live_with_chime_and_doorbell_speakers(self):
        captured = {}

        def fake_parent_run(config, ha_client, control_state, door, seconds, speak, all_speakers,
                            force_confirmation, voice, session_id, item_queue, command_queue, live_mod,
                            *, first_frame_timeout=None, max_session_seconds=None, **_kwargs):
            captured.update(
                door=door, seconds=seconds, speak=speak, all_speakers=all_speakers,
                force_confirmation=force_confirmation, voice=voice,
                first_frame_timeout=first_frame_timeout, max_session_seconds=max_session_seconds,
            )
            live_mod._update_live_session(
                session_id,
                video_frames_sent=30,
                video_packets_sent=120,
                video_duration_seconds=15.0,
                session_duration_seconds=18.2,
                remote_session_created=True,
                openai_close_confirmed=True,
                raw_transcript="A delivery driver set a brown box near the back door.",
                end_reason="duration_limit",
            )
            return {"openai_close_confirmed": True}

        def run_inline(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        with patch("viper_core.openai_live_parent.run", side_effect=fake_parent_run), \
                patch("viper_core.events.threading.Thread", side_effect=run_inline):
            result = self._motion(door="back")

        self.assertTrue(result["ok"])
        self.assertEqual(captured["door"], "back")
        self.assertEqual(captured["seconds"], 15)
        self.assertTrue(captured["speak"])
        self.assertFalse(captured["all_speakers"])
        self.assertFalse(captured["force_confirmation"])
        self.assertEqual(captured["voice"], "cedar")
        self.assertEqual(captured["first_frame_timeout"], 15)
        self.assertEqual(captured["max_session_seconds"], 40)
        self.processor._play_event_chime.assert_called_once()
        self.processor._background_ring_agent_press.assert_not_called()
        status = self.processor.gpt_live_motion_status()["back"]
        self.assertFalse(status["active"])
        self.assertEqual(status["outcome"], "completed")
        self.assertTrue(status["openai_close_confirmed"])
        self.assertEqual(status["video_duration_seconds"], 15.0)
        self.assertEqual(status["session_duration_seconds"], 18.2)
        self.assertIn("closure confirmed", status["message"].lower())
        self.assertNotIn("sk-test-secret", json.dumps(status))

    def test_deduplication_and_per_door_cooldown_prevent_repeated_sessions(self):
        with patch("viper_core.events.threading.Thread"):
            first = self._motion(door="back", motion_id="2026-12-27T16:10:00+00:00")
            dup = self._motion(door="back", motion_id="2026-12-27T16:10:00+00:00")
            overlap = self._motion(door="back", motion_id="2026-12-27T16:10:05+00:00")
            # Simulate first session finishing so active guard clears, leaving cooldown active
            with self.processor._gpt_live_motion_lock:
                self.processor._gpt_live_motion_active.clear()
            cooled = self._motion(door="back", motion_id="2026-12-27T16:10:20+00:00")
        self.assertFalse(first.get("duplicate", False))
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["payload"]["reason"], "duplicate_motion_event")
        self.assertTrue(overlap["duplicate"])
        self.assertEqual(overlap["payload"]["reason"], "already_running")
        self.assertTrue(cooled["duplicate"])
        self.assertEqual(cooled["payload"]["reason"], "cooldown_active")

    def test_button_press_interrupts_active_gpt_live_motion(self):
        self.processor._notify = Mock()
        with patch("viper_core.events.threading.Thread"), \
                patch("viper_core.events.vision.describe_doorbell", return_value="Back doorbell pressed."):
            self._motion(door="back", motion_id="2026-12-27T16:10:00+00:00")
            active = self.processor._gpt_live_motion_active["back"]
            self.assertFalse(active["stop_event"].is_set())
            self.processor.handle("doorbell", {
                "door": "back",
                "action": "pressed",
                "source": "ha_listener",
                "entity_id": "event.back_door_ding",
            })
        self.assertTrue(active["stop_event"].is_set())
        cmd = active["command_queue"].get_nowait()
        self.assertEqual(cmd["command"], "stop")
        self.assertEqual(cmd["reason"], "interrupted_by_button_press")

    def test_motion_skipped_while_visitor_agent_active(self):
        with self.processor._ring_agent_lock:
            self.processor._ring_agent_sessions["back"] = {"stop_event": threading.Event(), "started_at": int(time.time())}
        result = self._motion(door="back")
        self.assertTrue(result["duplicate"])
        self.assertEqual(result["payload"]["reason"], "visitor_agent_active")
        self.processor._play_event_chime.assert_not_called()

    def test_global_mute_and_speaker_routing_skip_paid_motion_session(self):
        self.controls.set_global_mute(True)
        muted = self._motion(door="back", motion_id="m1")
        self.assertEqual(muted["payload"]["reason"], "global_mute")
        self.processor._play_event_chime.assert_not_called()

        self.controls.set_global_mute(False)
        for name in list(self.controls.state["speakers"]):
            self.controls.set_speaker_route(name, "doorbell", False)
        no_speakers = self._motion(door="back", motion_id="m2")
        self.assertEqual(no_speakers["payload"]["reason"], "no_live_speakers")
        self.processor._play_event_chime.assert_not_called()

    def test_failure_cleanup_and_honest_unconfirmed_closure_reporting(self):
        def failing_parent_run(config, ha_client, control_state, door, seconds, speak, all_speakers,
                               force_confirmation, voice, session_id, item_queue, command_queue, live_mod,
                               *, first_frame_timeout=None, max_session_seconds=None, **_kwargs):
            live_mod._update_live_session(
                session_id,
                remote_session_created=True,
                openai_close_confirmed=False,
                session_duration_seconds=16.5,
                video_duration_seconds=0.0,
                end_reason="camera_timeout",
            )
            raise RuntimeError("Ring live video did not produce frames.")

        def run_inline(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        with patch("viper_core.openai_live_parent.run", side_effect=failing_parent_run), \
                patch("viper_core.events.threading.Thread", side_effect=run_inline):
            self._motion(door="back")

        status = self.processor.gpt_live_motion_status()["back"]
        self.assertFalse(status["active"])
        self.assertEqual(status["outcome"], "failed")
        self.assertFalse(status["openai_close_confirmed"])
        self.assertIn("not confirmed", status["message"].lower())
        # Camera lock must be released after failure
        self.assertTrue(self.processor._ring_talk_probe_lock.acquire(blocking=False))
        self.processor._ring_talk_probe_lock.release()

    def test_openai_live_run_enforces_15s_limit_and_reports_timing(self):
        class Track:
            def __init__(self):
                pass

        class Channel:
            readyState = "open"

            def __init__(self):
                self.callbacks = {}
                self.sent = []

            def on(self, name):
                return lambda fn: self.callbacks.setdefault(name, fn)

            def send(self, value):
                event = json.loads(value)
                self.sent.append(event)
                if event["type"] == "session.close":
                    self.callbacks["message"]('{"type":"session.closed"}')

        class Peer:
            connectionState = "connected"
            iceConnectionState = "completed"

            def __init__(self, *_args, **_kwargs):
                self.channel = Channel()
                self.localDescription = SimpleNamespace(sdp="offer")
                self.closed = False

            def addTrack(self, _track):
                pass

            def createDataChannel(self, *_args):
                return self.channel

            def on(self, _name):
                return lambda fn: fn

            async def createOffer(self):
                return object()

            async def setLocalDescription(self, _offer):
                pass

            async def setRemoteDescription(self, _answer):
                self.channel.callbacks["message"]('{"type":"session.started"}')

            async def getStats(self):
                return {"video": SimpleNamespace(type="outbound-rtp", kind="video", packetsSent=4)}

            async def close(self):
                self.closed = True

        class Description:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        captured_seconds = {}

        async def fake_stream(_url, _token, _camera, seconds, on_video, _stop):
            captured_seconds["seconds"] = seconds
            await on_video(object())

        state = {}
        live_proxy = SimpleNamespace(
            _update_live_session=lambda _id, **kw: state.update(kw),
            _event=lambda kind, message: {"event": kind, "message": message},
        )
        config = SimpleNamespace(
            openai_api_key="private",
            back_door_camera_entity="camera.back_door_live_view",
            back_door_video_source="ring_native",
        )
        ha = SimpleNamespace(token="private", available=lambda: True, websocket_url=lambda: "ws://ha")
        with patch.dict(sys.modules, {
            "aiortc": SimpleNamespace(
                MediaStreamTrack=Track,
                AudioStreamTrack=Track,
                RTCBundlePolicy=SimpleNamespace(BALANCED="balanced"),
                RTCConfiguration=Description,
                RTCPeerConnection=Peer,
                RTCSessionDescription=Description,
            ),
            "av": SimpleNamespace(),
            "av.audio": SimpleNamespace(),
            "av.audio.resampler": SimpleNamespace(AudioResampler=object),
        }), patch.object(openai_live.ring_camera, "stream_video_track", side_effect=fake_stream), \
                patch.object(openai_live, "create_session", return_value=("live_15s", "answer")):
            asyncio.run(openai_live.run(
                config, ha, None, "back", 15, False, False, False, "cedar",
                "session-15s", queue.Queue(), queue.Queue(), live_proxy,
                first_frame_timeout=15, max_session_seconds=40,
            ))

        self.assertEqual(captured_seconds["seconds"], 25)
        self.assertTrue(state["openai_close_confirmed"])
        self.assertTrue(state["remote_session_created"])
        self.assertGreaterEqual(state["session_duration_seconds"], 0.0)
        self.assertGreaterEqual(state["video_duration_seconds"], 0.0)

    def test_still_photo_announce_motion_mode_speaks_and_chimes_without_starting_agent(self):
        self.controls.set_settings({"back_door_motion_mode": "still_photo_announce"})
        self.assertEqual(self.controls.state["settings"]["back_door_motion_mode"], "still_photo_announce")
        self.assertFalse(self.controls.state["settings"]["back_door_gpt_live_motion_enabled"])
        self.assertFalse(self.controls.state["settings"]["back_door_motion_descriptions_enabled"])
        self.processor._notify = Mock()

        def run_inline(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        with patch("viper_core.events.threading.Thread", side_effect=run_inline), \
                patch("viper_core.events.threading.Event.wait", return_value=False), \
                patch("viper_core.events.vision.capture_doorbell_frames", return_value=[(b"img", "image/jpeg")]), \
                patch("viper_core.events.vision.describe_doorbell_frames", return_value="A person is walking up the back steps."):
            result = self._motion(door="back", motion_id="still-1")

        self.assertTrue(result["ok"])
        self.assertIn("spoken still-photo", result["message"].lower())
        self.processor._play_event_chime.assert_called_once()
        self.processor._notify.assert_called_once()
        self.assertTrue(self.processor._notify.call_args.kwargs["speak"])
        self.assertFalse(self.processor._notify.call_args.kwargs["play_chime"])
        self.processor._background_ring_agent_press.assert_not_called()
        self.assertIn("back steps", self.processor._agent_visual_context("back")[1])

    def test_live_audio_relay_paces_steady_pcm_and_uses_cast_friendly_mp3(self):
        written = []

        class FakeStdin:
            def write(self, data):
                written.append(data)

            def flush(self):
                pass

            def close(self):
                pass

        class FakeStdout:
            def read1(self, _size):
                return b""

        class FakeProc:
            def __init__(self, cmd, **_kwargs):
                self.cmd = cmd
                self.stdin = FakeStdin()
                self.stdout = FakeStdout()

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        created = []
        with patch("viper_core.live.subprocess.Popen", side_effect=lambda cmd, **kw: created.append(FakeProc(cmd, **kw)) or created[-1]):
            relay = live._LiveAudioRelay("test-pacer", preroll_seconds=0.0)
            try:
                self.assertIn("44100", created[0].cmd)
                self.assertIn("2", created[0].cmd)
                self.assertIn("320k", created[0].cmd)
                # Feed >= 250ms (12000 bytes) to engage playout jitter buffer
                relay.add(b"\x01\x02" * 6400, startup=False)
                time.sleep(0.08)
                self.assertTrue(any(len(chunk) == 960 for chunk in written))
                self.assertTrue(any(b"\x01\x02" in chunk for chunk in written))
            finally:
                relay.close()

    def test_utterance_speaker_player_flushes_complete_wav_after_silence(self):
        played_files = []
        item_q = queue.Queue()
        with patch.object(live, "_write_live_wav", side_effect=lambda pcm, **_kw: f"turn_{len(pcm)}.wav"), \
                patch.object(live, "_play_live_audio_on_speakers", side_effect=lambda _ha, _cs, _cfg, fn, _t, _all: played_files.append(fn) or 1):
            player = live._UtteranceSpeakerPlayer(self.ha, self.controls, self.config, False, item_q, "utt-1")
            # Feed 50ms silence, 300ms loud speech, then 500ms trailing silence
            loud = (b"\x00\x10" * 1200)  # 50ms loud PCM
            quiet = (b"\x00\x00" * 1200)  # 50ms silence
            player.add(quiet)
            for _ in range(6):
                player.add(loud)
            for _ in range(10):
                player.add(quiet)
            player.close()
        self.assertEqual(len(played_files), 1)
        self.assertTrue(played_files[0].startswith("turn_"))

    def test_zero_cost_live_audio_relay_test_respects_mute_and_streams_locally(self):
        self.controls.set_global_mute(True)
        muted = self.processor.handle("live_audio_relay_test", {})
        self.assertFalse(muted["ok"])
        self.assertIn("global mute", muted["message"].lower())

        self.controls.set_global_mute(False)
        fake_streamer = Mock()
        fake_streamer.relay = object()
        fake_streamer.played = 1
        with patch("viper_core.live._LiveSpeakerStreamer", return_value=fake_streamer), \
                patch("viper_core.live.threading.Thread"):
            started = self.processor.handle("live_audio_relay_test", {})
        live._LIVE_RELAY_TEST_LOCK.release()
        self.assertTrue(started["ok"])
        self.assertIn("zero ai cost", started["message"].lower())

    def test_gpt_live_motion_duration_configurable_15_to_60_seconds(self):
        self.assertEqual(self.controls.state["settings"]["openai_live_motion_seconds"], 15)
        self.controls.set_settings({"openai_live_motion_seconds": 5})
        self.assertEqual(self.controls.state["settings"]["openai_live_motion_seconds"], 15)
        self.controls.set_settings({"openai_live_motion_seconds": 120})
        self.assertEqual(self.controls.state["settings"]["openai_live_motion_seconds"], 60)
        self.controls.set_settings({"openai_live_motion_seconds": 45})
        self.assertEqual(self.controls.state["settings"]["openai_live_motion_seconds"], 45)

        captured = {}

        def fake_parent_run(_config, _ha, _controls, _door, seconds, *_args, max_session_seconds=None, **_kwargs):
            captured["seconds"] = seconds
            captured["max_session_seconds"] = max_session_seconds
            return {"openai_close_confirmed": True}

        def run_inline(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        with patch("viper_core.openai_live_parent.run", side_effect=fake_parent_run), \
                patch("viper_core.events.threading.Thread", side_effect=run_inline):
            result = self._motion(door="back", motion_id="dur-45")

        self.assertTrue(result["ok"])
        self.assertEqual(captured["seconds"], 45)
        self.assertEqual(captured["max_session_seconds"], 70)

    def test_gpt_live_pushover_summary_setting_and_delivery(self):
        self.assertFalse(self.controls.state["settings"]["openai_live_pushover_summary_enabled"])
        self.controls.set_settings({"openai_live_pushover_summary_enabled": ["false", "true"]})
        self.assertTrue(self.controls.state["settings"]["openai_live_pushover_summary_enabled"])

        self.processor._notify_visual_owner = Mock()

        def fake_parent_run(_config, _ha, _controls, _door, _seconds, _speak, _all, _force, _voice,
                            session_id, _item_q, _cmd_q, live_mod, **_kwargs):
            live_mod._update_live_session(
                session_id,
                raw_transcript="A neighbor walked across the back porch and left a bag.",
                openai_close_confirmed=True,
                remote_session_created=True,
            )
            return {"openai_close_confirmed": True}

        def run_inline(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        with patch("viper_core.openai_live_parent.run", side_effect=fake_parent_run), \
                patch("viper_core.events.threading.Thread", side_effect=run_inline):
            result = self._motion(door="back", motion_id="pushover-on")

        self.assertTrue(result["ok"])
        self.processor._notify_visual_owner.assert_called_once()
        title = self.processor._notify_visual_owner.call_args.args[1]
        body = self.processor._notify_visual_owner.call_args.args[2]
        self.assertIn("Live Summary", title)
        self.assertIn("neighbor walked across the back porch", body)

        # Turning it off via unchecked hidden-field payload suppresses Pushover
        self.processor._notify_visual_owner.reset_mock()
        self.controls.set_settings({"openai_live_pushover_summary_enabled": "false"})
        self.assertFalse(self.controls.state["settings"]["openai_live_pushover_summary_enabled"])
        with self.processor._gpt_live_motion_lock:
            self.processor._gpt_live_motion_last_started.clear()
        with patch("viper_core.openai_live_parent.run", side_effect=fake_parent_run), \
                patch("viper_core.events.threading.Thread", side_effect=run_inline):
            self._motion(door="back", motion_id="pushover-off")
        self.processor._notify_visual_owner.assert_not_called()

    def test_focus_early_stop_quiet_hours_and_pushover_snapshot(self):
        from viper_core.events import _in_quiet_hours, _send_pushover

        # Quiet hours wraparound across midnight
        self.assertTrue(_in_quiet_hours(22, 7, now_hour=23))
        self.assertTrue(_in_quiet_hours(22, 7, now_hour=3))
        self.assertFalse(_in_quiet_hours(22, 7, now_hour=12))
        self.assertFalse(_in_quiet_hours(22, 22, now_hour=22))

        self.controls.set_settings({
            "openai_live_focus": "people_packages",
            "openai_live_early_stop_seconds": 12,
            "motion_quiet_hours_enabled": True,
            "motion_quiet_start_hour": 22,
            "motion_quiet_end_hour": 7,
            "openai_live_pushover_summary_enabled": False,
        })
        self.assertEqual(self.controls.state["settings"]["openai_live_focus"], "people_packages")
        self.assertEqual(self.controls.state["settings"]["openai_live_early_stop_seconds"], 12)
        self.assertTrue(self.controls.state["settings"]["motion_quiet_hours_enabled"])

        captured = {}

        def fake_parent_run(_config, _ha, _controls, _door, _seconds, speak, _all, _force, _voice,
                            session_id, _item_q, _cmd_q, live_mod, *, focus=None, early_stop_seconds=None, **_kwargs):
            captured["speak"] = speak
            captured["focus"] = focus
            captured["early_stop_seconds"] = early_stop_seconds
            live_mod._update_live_session(
                session_id,
                raw_transcript="A raccoon walked across the patio.",
                snapshot_b64="ZmFrZWpwZWc=",
                openai_close_confirmed=True,
                remote_session_created=True,
            )
            return {"openai_close_confirmed": True}

        def run_inline(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))

        self.processor._notify_visual_owner = Mock()
        with patch.object(self.processor, "_is_motion_quiet_hours", return_value=True), \
                patch("viper_core.openai_live_parent.run", side_effect=fake_parent_run), \
                patch("viper_core.events.threading.Thread", side_effect=run_inline):
            result = self._motion(door="back", motion_id="quiet-hours-1")

        self.assertTrue(result["ok"])
        self.assertIn("quiet hours", result["message"].lower())
        self.assertFalse(captured["speak"])
        self.assertEqual(captured["focus"], "people_packages")
        self.assertEqual(captured["early_stop_seconds"], 12)
        self.processor._play_event_chime.assert_not_called()
        self.processor._notify_visual_owner.assert_called_once()
        self.assertEqual(self.processor._notify_visual_owner.call_args.kwargs["attachment_b64"], "ZmFrZWpwZWc=")

        # Verify _send_pushover attaches attachment_base64
        sent = {}

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *_a): pass
            def read(self): return b'{"status":1}'

        def fake_urlopen(req, timeout=10):
            sent["body"] = req.data.decode("utf-8")
            return FakeResp()

        with patch("viper_core.events.urllib.request.urlopen", side_effect=fake_urlopen):
            _send_pushover("tok", "usr", "Back Door | Live Summary", "A person arrived.", attachment_b64="ZmFrZWpwZWc=")
        self.assertIn("attachment_base64=ZmFrZWpwZWc", sent["body"])
        self.assertIn("attachment_type=image%2Fjpeg", sent["body"])

    def test_doorbell_self_check_detects_stale_motion_and_low_battery(self):
        self.controls.set_settings({
            "front_door_motion_mode": "gpt_live",
            "front_door_motion_trigger": "event.front_door_motion",
            "back_door_motion_trigger": "binary_sensor.back_door_motion",
        })
        self.ha.get_states.return_value = [
            {"entity_id": "camera.front_door_live_view", "state": "idle"},
            {"entity_id": "camera.back_door_live_view", "state": "idle"},
            {"entity_id": "sensor.front_door_battery", "state": "5"},
            {"entity_id": "sensor.back_door_battery", "state": "98"},
            {"entity_id": "event.front_door_motion", "state": "2026-10-28T18:27:04+00:00"},
            {"entity_id": "binary_sensor.back_door_motion", "state": "off"},
            {"entity_id": "event.front_door_ding", "state": "2026-12-28T18:00:00+00:00"},
            {"entity_id": "event.back_door_ding", "state": "2026-12-28T18:00:00+00:00"},
        ]
        res = self.processor.handle("doorbell_self_check", {})
        self.assertFalse(res["ok"])
        self.assertIn("low (5%)", res["message"])
        self.assertIn("has not updated in", res["message"])

        # Switch to healthy battery + Ring-MQTT binary_sensor -> passes cleanly
        self.controls.set_settings({"front_door_motion_trigger": "binary_sensor.front_door_motion"})
        self.ha.get_states.return_value = [
            {"entity_id": "camera.front_door_live_view", "state": "idle"},
            {"entity_id": "camera.back_door_live_view", "state": "idle"},
            {"entity_id": "sensor.front_door_battery", "state": "99"},
            {"entity_id": "sensor.back_door_battery", "state": "100"},
            {"entity_id": "binary_sensor.front_door_motion", "state": "off"},
            {"entity_id": "binary_sensor.back_door_motion", "state": "off"},
            {"entity_id": "event.front_door_ding", "state": "2026-12-28T18:00:00+00:00"},
            {"entity_id": "event.back_door_ding", "state": "2026-12-28T18:00:00+00:00"},
        ]
        ok_res = self.processor.handle("doorbell_self_check", {})
        self.assertTrue(ok_res["ok"])
        self.assertIn("Setup check passed", ok_res["message"])

    def test_doorbells_ui_exposes_accessible_gpt_live_motion_controls(self):
        api = ControlApi(self.controls, self.ha)
        api.events = self.processor
        public = api.public_state()
        html = render_page({"control": public, "recent_events": []}, "doorbells")
        self.assertEqual(html.count("<h1"), 1)
        self.assertIn("<h2>When Motion Happens</h2>", html)
        self.assertIn("<h2>When Someone Presses the Button</h2>", html)
        self.assertIn("Save Motion Settings", html)
        self.assertIn("Save Button Press Settings", html)
        self.assertIn("<summary>Live Session Technical Details</summary>", html)
        self.assertIn("More pages (Voice, Settings, Diagnostics, Setup)", html)
        self.assertIn('for="front_door_motion_mode"', html)
        self.assertIn('for="back_door_motion_mode"', html)
        self.assertIn("Still photo — Spoken announcement", html)
        self.assertIn("Still photo — Pushover and visitor-agent context only", html)
        self.assertIn("GPT Live — Live video narration", html)
        self.assertIn('for="openai_live_motion_voice"', html)
        self.assertIn('for="openai_live_motion_seconds"', html)
        self.assertIn('id="openai_live_motion_seconds"', html)
        self.assertIn('for="openai_live_focus"', html)
        self.assertIn('for="openai_live_custom_prompt"', html)
        self.assertIn('Detailed &amp; Clear (Recommended)', html)
        self.assertIn('for="openai_live_early_stop_seconds"', html)
        self.assertIn('for="openai_live_motion_cooldown_seconds"', html)
        self.assertIn('for="openai_live_pushover_summary_enabled"', html)
        self.assertIn('id="openai_live_pushover_summary_enabled"', html)
        self.assertIn('for="motion_quiet_hours_enabled"', html)
        self.assertIn('for="motion_quiet_start_hour"', html)
        self.assertIn('for="motion_quiet_end_hour"', html)
        self.assertNotIn("Rolling AI Updates", html)
        self.assertIn("ElevenLabs remains the default", html)
        self.assertIn('role="status" aria-live="polite"', html)


if __name__ == "__main__":
    unittest.main()
