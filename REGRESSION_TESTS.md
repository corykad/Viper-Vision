# Regression Tests

## ElevenLabs Ring Agent WebRTC
- With aiortc 1.18 and PyAV 19.1 installed: `python -m pytest -q tests/test_ring_camera.py tests/test_ring_eleven_agent.py tests/test_ring_agent.py tests/test_ring_auto_agent.py tests/test_ring_streaming.py tests/test_ring_talk_probe.py tests/test_ring_stt_compare.py tests/test_native_live.py tests/test_openai_live.py tests/test_core_setup.py tests/test_core_reliability.py tests/test_hatch_control.py tests/test_localthings_fridge.py` (148 passed, 25 subtests passed, 4 test-only VP8 warnings).
- With the owner present, use Ring Live View and start the existing manual ElevenLabs agent; verify its full greeting, visitor audio, reply, farewell and disconnect. Do not enable automatic agents without owner intent.

## GPT Live Video
- `python -m pytest -q tests/test_openai_live.py tests/test_native_live.py tests/test_ring_camera.py tests/test_core_setup.py tests/test_core_reliability.py tests/test_hatch_control.py tests/test_localthings_fridge.py` (95 passed, 5 skipped, 9 subtests passed; Windows lacks aiortc).
- With the owner present, open Viper Live Console, select OpenAI GPT Live Video and a voice, choose browser audio and/or speakers, and test Back Live. Confirm audible output, accurate scene changes, Stop, and session closure. Video is sent to OpenAI and incurs usage charges. Verify keyboard/screen-reader use separately. Microphone conversation is not implemented.

## LocalThings Refrigerator
- `python -m pytest -q tests/test_localthings_fridge.py tests/test_core_setup.py tests/test_core_feedback.py tests/test_core_reliability.py tests/test_hatch_control.py tests/test_hatch_probe.py` (87 passed, 9 subtests passed).
- With the owner present, open and close both doors and confirm each LocalThings transition produces the correct Viper chime. Independently confirm manual ice-maker on and off. To investigate legacy auto-off/counting, observe the LocalThings ice-maker switch while dispensing once from a confirmed off state; do not re-enable old automation until its semantics are verified.

## Hatch Routine Names And Schedule
- `python -m pytest -q tests/test_hatch_control.py tests/test_hatch_probe.py tests/test_core_feedback.py tests/test_core_reliability.py tests/test_core_setup.py tests/test_instantpot_web.py` (88 passed, 9 subtests passed on 2026-12-12).
- In the Hatch page, use Edit on a scheduled playlist, change Playlist name, and choose Rename playlist only; confirm the new name is announced and the schedule, enabled state, and steps remain unchanged. Test with JAWS/NVDA/VoiceOver. Confirm the requested light transitions at the real scheduled times; saved records alone do not prove physical playback.

## Instant Pot Recovery
- `python -m pytest -q tests/test_instantpot_network.py tests/test_instantpot_watchdog_restart.py tests/test_instantpot_bridge.py tests/test_instantpot_status_probe.py tests/test_instantpot_actions.py tests/test_instantpot_handoff.py tests/test_instantpot_web.py`. Restart decision tests require `sh` and `jq`; they skip if absent.
- With the cooker in standby and physical access available, check status, unplug the cooker, confirm the guarded AP and bridge remain running, reconnect power, and refresh status without sending a cooking command. A full watchdog fault-injection or Green reboot requires a separately planned, supervised test that preserves isolation.

## Automated Tests (`C:\viper_publish_work`)
Run the Viper Core regression suite from `C:\viper_publish_work`:
```powershell
python -m py_compile (Get-ChildItem "ha_addons\viper_core\viper_core\*.py" | Select-Object -ExpandProperty FullName)
python -m pytest tests/test_core_feedback.py tests/test_core_reliability.py tests/test_core_setup.py tests/test_elevenlabs_tts.py tests/test_hatch_control.py tests/test_hatch_probe.py tests/test_instantpot_web.py tests/test_instantpot_bridge.py tests/test_ring_agent.py tests/test_ring_auto_agent.py tests/test_ring_eleven_agent.py -q
```

Key regression coverage added in `0.4.16`–`0.4.19`:
- `tests/test_hatch_control.py`: dynamic and solid lights send `'series': None` (never a `series` array or `[]`) while preserving first-frame RGBW fallback; automatic stale `desired.current.color.series` cleanup before `off` (single atomic update) and other actions (`volume`, etc.); `_merge_shadow_doc` `None`-deletion semantics and `shadow_debug()` `datetime` serialization; off-callback `_refresh_devices_after_resume` recovery and reconnect fallback; `document_version` and `last_shadow_rejection` exposure in `status()`; shadow confirmation wait (`confirmed: True`) and rejection reporting; `summary()` endpoint and readable fields (`charging_label`, `sound_name`, `battery_low`); `'default'` device/favorite targeting; `toggle_routine` with `backup_routines()`; `reconnect`; and Hatch UI auto-load/nudge/reconnect HTML assertions.
- `tests/test_elevenlabs_tts.py`: zero-speaker short-circuit (no synthesis), Alexa-only short-circuit (no ElevenLabs synthesis), immediate cleanup of unused TTS file on playback failure.
- `tests/test_core_reliability.py`: `/api/control/state` and `/health` omit `cinderella_messages` while `/api/control/cinderella-messages` and `/?page=vacuum-messages` include it; lightweight `/ready`; concurrent `ControlState` updates under `RLock`; single `<h1>` per page and contextual table region `aria-label`s.

## Manual Verification (Home Assistant Green)
- Live HTTP checks after deploy: `/ready`, `/health`, `/api/control/state` payload size, `/api/hatch/status`, `ha apps info local_viper_core` (`version: 0.4.16`, `watchdog: true`), and `ha apps logs local_viper_core`.
- Screen-reader check (JAWS / NVDA / VoiceOver): verify heading navigation (`<h1>` page title -> `<h2>` sections -> `<h3>` subsections), contextual scrollable table region labels on HA Status / Speakers / Heat Pumps, and Hatch sound search filtering.
- Physical Hatch Rest+ check: confirm solid/dynamic light, sound, and volume commands update reported state and physical device.
