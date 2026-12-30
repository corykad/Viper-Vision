# Handoff

## One-Button "Check My Setup" Self-Check & Plug-and-Play Defaults (`0.4.61`)

- **Changes (`0.4.61`):**
  - Added **Check My Setup** button on Doorbells (`POST /ui/doorbell/self-check`, `GET /api/doorbell/self-check` in `events.py`, `health_server.py`, `web_ui.py`) that checks Home Assistant connectivity, camera availability, Ring battery levels (`< 15%` warning), stale `event.*_motion` triggers (`>= 14` days warning), enabled doorbell speakers, and required AI/Pushover keys (without exposing any secrets) and announces results in plain English.
  - Updated fresh-install default `openai_live_focus` to **`detailed_blind`** (`control.py`, alongside `gemini_vision_model = "gemini-4-hydrogen"`).
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_ring_auto_agent.py`: **53 passed, 16 subtests passed**. Deployed `0.4.61` to Home Assistant Green and live-verified `/ready` (`0.4.61`), `/?page=doorbells`, and `/api/doorbell/self-check`.

## Video Quality Upgrades: 10fps 1080p, Night Enhancement & Best-Frame Snapshots (`0.4.60`)

- **Changes (`0.4.60`):**
  1. **Higher per-frame bitrate (`10 FPS` at `1920 × 1080` on PC):** Lowered PC worker target FPS from `15` → **`10 FPS`** (`scripts/pc_live_worker.py`, `scripts/install_pc_live_worker.ps1`) so VP8 allocates ~1.5× more bits per 1080p frame for sharper motion clarity.
  2. **Automatic night-vision enhancement (PC worker only):** Added `_enhance_night_frame` (`openai_live.py`, enabled via `enhance_video=True` on PC worker only; disabled on Green) which applies `ImageOps.autocontrast` + gentle `UnsharpMask` automatically on dark/low-contrast frames while leaving bright daytime video untouched.
  3. **Best-frame Pushover snapshot scoring (PC + Green):** Added `_score_snapshot_frame` (`openai_live.py`), sampling candidates every ~1s and scoring sharpness (`FIND_EDGES`) + scene activity delta + speech bonus so Pushover always receives the clearest active frame from the session.
- **Verification:** `pytest -q tests/test_openai_live.py tests/test_gpt_live_motion.py`: **30 passed** (including `test_best_frame_snapshot_scoring_prefers_sharp_active_frame`). Deployed `0.4.60` to Home Assistant Green, restarted `ViperPCLiveWorker`, verified `/ready` (`200 OK`, `0.4.60`), `0.0.0.0:8767 Listen`, and `100.96.109.120:8767 open` from Green.

## GPT Live Prompt Editor & Natural Sighted-Friend Preset (`0.4.58`–`0.4.59`)

- **Change (`0.4.58`–`0.4.59`):** Added a **GPT Live Prompt Editor** inside **Doorbells → When Motion Happens → GPT Live Motion Options** matching the still-image Prompt Editor pattern (`control.py`, `openai_live.py`, `openai_live_parent.py`, `openai_live_worker.py`, `scripts/pc_live_worker.py`, `web_ui.py`):
  - Added and refined **`detailed_blind`** (*Detailed & Clear (Recommended)*) to speak like a natural sighted friend (1–2 natural sentences with headcount, adults/kids, clothing/items, what they're doing, summarizing speech naturally instead of quoting every word verbatim unless specific details like a name/company/message matter, updating on genuine changes, and describing light/dark tones honestly at night).
  - Added **`custom`** prompt style + collapsible accessible `<textarea id="openai_live_custom_prompt">` (up to 1200 chars, auto-shown when `Custom` is selected).
- **Verification:** `pytest -q tests/test_openai_live.py tests/test_gpt_live_motion.py`: **29 passed**. Deployed `0.4.59` to Home Assistant Green, restarted `ViperPCLiveWorker`, verified `/ready` (`200 OK`, `0.4.59`), and `openai_live_focus = detailed_blind` is active.

## Ring-MQTT `binary_sensor.*_motion` Trigger Support (`0.4.56`)

- **Root cause of missed 1:31 PM front-door motion:** Home Assistant's built-in Ring integration (`event.front_door_motion` / `event.back_door_motion`) stopped receiving FCM cloud push updates (`FcmPushClient`) back in October (`2026-10-28`), while Ring-MQTT (`binary_sensor.front_door_motion` / `binary_sensor.back_door_motion`) fired immediately at 1:31:14 PM.
- **Fix (`0.4.56`, preserving `0.4.55` JAWS recovery work):**
  - Updated `doorbell_listener.py::doorbell_transition` and `control.py` to support `binary_sensor.*_motion` (`off` → `on`, using `last_changed` as `motion_id`).
  - Added `test_listener_supports_binary_sensor_motion_trigger` in `tests/test_gpt_live_motion.py` (`42 passed, 16 subtests passed`).
  - Deployed `0.4.56` → `0.4.57` to Home Assistant Green (`/ready` `200 OK`, `doorbell_listener` `connected`) and switched all 4 live triggers to Ring-MQTT: `binary_sensor.front_door_motion`, `binary_sensor.back_door_motion`, `binary_sensor.front_door_ding`, and `binary_sensor.back_door_ding`.

## Zero-Buffer ffmpeg MP3 & 100ms Dispatch (`0.4.53`)

- **Change (`0.4.53`):** Eliminated ~2s of `ffmpeg` input/VBV buffering inside `_ProgressiveTurnMP3Stream` (`live.py`) by adding `-fflags nobuffer -flags low_delay -probesize 32 -analyzeduration 0`, removing `-minrate/-maxrate/-bufsize` VBV lookahead (keeping `-codec:a libmp3lame -b:a 320k -write_xing 0 -flush_packets 1`), and lowering `PRE_ROLL_BYTES` / `START_DISPATCH_BYTES` to `4800` (100ms each).
- **Verification:** `pytest -q tests/test_openai_live.py tests/test_gpt_live_motion.py`: **26 passed**. Deployed `0.4.53` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.53`). **Owner live-verified audible playback on BOTH Office Sonos and Entry Way Speaker** (`front-1798425639182`, `worker=pc (1920px/15fps)`, `offer_ready +0.03s`, `openai_started +0.90s`, `first_ring_frame +1.42s`, Sonos pulled audio **`0.76s`** after turn began, zero pauses, both targets dispatched in `275ms`).

## Fast 0.35s PC Fallback & 200ms Sonos Dispatch (`0.4.52`)

- **Changes (`0.4.52`):**
  - Tightened PC offload WebSocket connect timeout from `1.2s` → **`0.35s`** and added a **30-second offline memory** (`_PC_OFFLINE_UNTIL` in `openai_live_parent.py`) so fallback to Home Assistant Green is ~0.35s on the first attempt and 0ms on follow-ups while the PC is off.
  - Lowered `_StreamingTurnSpeakerPlayer.START_DISPATCH_BYTES` (`live.py`) from `19200` (400ms) → **`9600` (200ms)** to shave ~0.2s off Sonos time-to-first-word.
- **Verification:** `pytest -q tests/test_openai_live.py tests/test_gpt_live_motion.py`: **26 passed**. Deployed `0.4.52` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.52`).

## PC 1080p/15fps GPT Live Offload with Automatic Green Fallback (`0.4.51`)

- **Windows PC Worker (`corydesktop`, i9-10900 / 64 GB RAM, Tailscale `100.96.109.120:8767`):**
  - Created isolated Python 3.13 venv at `C:\ProgramData\ViperWorker\venv` (`aiortc==1.18.0`, `av==19.1.0`, `websockets==15.0.1`, `Pillow==11.3.0`).
  - Added `scripts/pc_live_worker.py` (authenticated Bearer WebSocket server running `openai_live.run` at **1920px / 15 FPS**, connecting directly to Home Assistant `ws://192.168.4.36:8123/api/websocket` using local `C:\ProgramData\ViperWorker\config.json` with strict ACLs).
  - Installed via `scripts/install_pc_live_worker.ps1`: registered `ViperPCLiveWorker` scheduled task (`S4U` logon at startup, auto-restart), restricted Windows Firewall rule `ViperPCLiveWorker` to TCP `8767` from Home Assistant Green (`192.168.4.36`, `100.98.109.89`) only, disabled conflicting automatic Python Inbound Block rules, and paired with Viper Core (`ws://100.96.109.120:8767/live`).
- **Viper Core (`0.4.51`):**
  - Added `video_fps` / `video_max_width` parameters to `openai_live.py::run(...)` (defaults remain `5.0 FPS / 640px` on Green).
  - Added `openai_live_pc_worker_url` and masked secret `openai_live_pc_worker_token` in `control.py` and `web_ui.py` (**Settings → Advanced**).
  - Updated `openai_live_parent.py` with `_run_pc_worker_async` (1.2s connect timeout) and automatic instant fallback to the local Home Assistant Green worker (`worker=green_fallback (640px/5fps)`) whenever the PC is off, asleep, or unreachable before OpenAI starts.
- **Verification:**
  - `pytest -q tests/test_openai_live.py tests/test_gpt_live_motion.py`: **26 passed** (including `test_pc_worker_unavailable_falls_back_cleanly_to_green`).
  - Deployed `0.4.51` to Home Assistant Green: verified `/ready` (`200 OK`, `0.4.51`), `openai_live_pc_worker_configured=True` (token not exposed), and `nc -zv 100.96.109.120 8767` → **`open`** from Home Assistant Green.
  - **Live A/B verification (Front & Back doors):**
    - Confirmed **1920 × 1080** on PC vs **640 × 360** on Green fallback (automatic fallback verified live when `ViperPCLiveWorker` was stopped).
    - Fixed two PC worker issues found during live A/B testing: (1) `outgoing.put({"type": "finished"})` queue ordering in `scripts/pc_live_worker.py`, and (2) filtered 8 dead/non-routable Windows adapters (`169.254.*`, `192.168.56.*`, `100.*`, `fe80:`) from `aioice.ice.get_host_addresses`, cutting PC `first_ring_frame` from **`+6.72s` → `+2.10s`** (matching/beating Green's `+2.12s` while delivering full `1920 × 1080`, `session_duration_seconds=17.32s`, `openai_close_confirmed=True`).
    - Back door camera snapshot confirmed physical lens fog/condensation on the Ring dome.

## Cory Desktop Remote Recovery (RIM + Forced Reboot) (`0.4.50`)

- **Windows PC (`corydesktop`, Tailscale `100.96.109.120`):**
  - Ran elevated `scripts/setup_rim_recovery.ps1`: paired Home Assistant Green's dedicated ed25519 SSH public key (`/homeassistant/.ssh/corydesktop_recovery_key.pub`) in `C:\ProgramData\ssh\administrators_authorized_keys` with strict ACLs, enabled automatic Windows Service Recovery on `RIM Host` (`restart` at 5s / 10s / 30s), and installed `C:\ProgramData\ViperRecovery\restart_rim.ps1` and `reboot_pc.ps1` (`shutdown.exe /r /f /t 5` to force-close blocking apps).
  - Verified passwordless SSH from Home Assistant Green to `ckadl@100.96.109.120` (`hostname` returned `corydesktop`).
- **Home Assistant & Viper Core (`0.4.50`):**
  - Installed `/homeassistant/packages/viper_desktop_recovery.yaml` (`shell_command.cory_desktop_restart_rim`, `shell_command.cory_desktop_reboot`, `button.restart_rim_on_cory_desktop`, `button.reboot_cory_desktop`); `ha core check` passed and reloaded live.
  - Added **Desktop Remote Recovery (RIM)** section with both buttons to Viper Core's Dashboard (`/?page=dashboard`, `/ui/desktop/restart-rim`, `/ui/desktop/reboot` in `web_ui.py`, `health_server.py`, `events.py`).
  - Verified `25 passed` in focused pytest run and live `/ready` (`0.4.50`) + `/?page=dashboard` rendering both buttons. Live button press of Restart RIM / Reboot remains for owner to trigger when convenient.

## Smarter GPT Live Motion Options (`0.4.49`) & Legacy Clutter Cleanup

- **Doorbell upgrades (`0.4.49`):**
  1. **GPT Live Focus Presets (`openai_live_focus`):** Added 4 selectable focus modes (`balanced`, `people_packages`, `deliveries`, `security`) in `control.py`, `openai_live.py` (`FOCUS_PRESETS`), `openai_live_parent.py`, `openai_live_worker.py`, `events.py`, `live.py`, and `web_ui.py`.
  2. **Smart Early-Stop (`openai_live_early_stop_seconds`):** Added configurable quiet-silence early stop (`0`, `10`, `12`, `15` seconds, clamped `0..30`) in `openai_live.py` (`end_reason='early_stop_quiet'`) so 30–60s sessions close early once the scene has been quiet after speaking.
  3. **Quiet Hours for Motion (`motion_quiet_hours_enabled`, `motion_quiet_start_hour`, `motion_quiet_end_hour`):** Added `_in_quiet_hours` in `events.py` (handles midnight wraparound, default 10 PM–7 AM). During quiet hours, motion skips speaker chimes and audio and sends Pushover summaries silently while button presses still ring normally.
  4. **Pushover Snapshot Attachments:** `openai_live.py` captures one JPEG frame (via Pillow `frame.to_image()`) at frame ~5 and refreshes once after speech starts, attaching it to Pushover summaries via `attachment_base64` (`image/jpeg`) in `events.py::_send_pushover` and `live.py::_send_live_pushover_summary`.
- **Legacy clutter cleanup:**
  - Deleted 15 historical `.bak-*`, `.viper-before-*`, and `.disabled-*` files from `/homeassistant/packages/` on Home Assistant Green (leaving only the 5 active `.yaml` files).
  - Removed deprecated `ha_addons/viper_core/build.yaml` locally and on Green.
  - Updated 9 stale assertions in `tests/test_viper_release.py` (all 9 now pass; 389/389 release tests green).
- **Verification:**
  - `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py`: **25 passed** (full 151-test core suite green).
  - `pytest -q tests/test_viper_release.py` (9 updated tests): **9 passed**.
  - Deployed `0.4.49` to Home Assistant Green (`local_viper_core`): verified `/ready` (`200 OK`, `0.4.49`), `/api/control/state` (`openai_live_focus=balanced`, `openai_live_early_stop_seconds=0`, `motion_quiet_hours_enabled=False`), and `/?page=doorbells` (`ui_ok=True`).
- **Refrigerator ice-maker LocalThings migration (verified live):**
  - Owner confirmed physically dispensing ice flips `switch.samsung_refrigerator_tp2x_ref_20k_ice_maker_enabled` from `off` → `on` (`sensor.samsung_refrigerator_tp2x_ref_20k_ice_maker_making_status` → `icestatus_run`).
  - Migrated all 3 ice-maker automations (`viper_core_ice_maker_auto_off`, `viper_core_ice_maker_turn_on_when_empty`, `viper_core_ice_maker_fill_and_reset`) in `/homeassistant/packages/viper_core_package.yaml` and `ha_addons/viper_core/viper_core_package.yaml` from legacy `switch.refrigerator_cubed_ice` to `switch.samsung_refrigerator_tp2x_ref_20k_ice_maker_enabled`, reloaded HA automations, and turned all 3 back `on`.
  - Live-verified Alexa switch `switch.viper_ice_maker` both ways: `turn_on` sets `input_boolean.keep_ice_maker_on=on`, resets `counter.ice_usage_counter=0`, and keeps `switch.samsung_refrigerator_tp2x_ref_20k_ice_maker_enabled=on` past the 5s auto-off window; `turn_off` cleanly turns all three `off` so normal dispense auto-off and counting resumes.

## Gate All Ring Motion AI Modes Behind `Viper Armed` (`0.4.48`)

- **Change (`0.4.48`):** Updated `EventProcessor._handle_doorbell` (`events.py`) so that when **`Viper Armed`** (`switch.viper_armed` / `armed=False`) is off (disarmed), **all** automatic Ring motion modes (`gpt_live`, `still_photo_announce`, and `pushover_context`) are skipped immediately with zero Ring capture, zero OpenAI/Gemini calls, and zero AI credits spent (`gpt_live` records diagnostic `reason="disarmed"`). Manual tests (`is_test=True` and Manual Live Test) still work when disarmed, and explicit button-press `auto_agent` behavior is unchanged (both visitor-agent switches remain off).
- **Verification:**
  - `pytest -q tests/test_gpt_live_motion.py tests/test_ring_auto_agent.py`: **40 passed, 16 subtests passed** (including new `test_disarmed_skips_gpt_live_and_still_photo_motion_with_zero_ai_calls`; full 150-test suite passed).
  - Deployed `0.4.48` to Home Assistant Green (`local_viper_core`): verified `/ready` (`200 OK`, `0.4.48`), `/health`, and `/api/control/state` (`armed=False`, `global_mute=False`, `agent_front=False`, `agent_back=False`).

## Removed Rolling AI Updates & Added GPT Live Pushover Summary (`0.4.47`)

- **Changes (`0.4.47`):**
  1. Removed **Rolling AI Updates** and the `#live_mode` dropdown from **Manual Live Test** (`web_ui.py`), leaving a clean direct OpenAI GPT Live Video test form (Voice, Duration, checkboxes, buttons).
  2. Added an accessible **Send a Pushover summary when a GPT Live video ends** checkbox (`openai_live_pushover_summary_enabled`, default `False`) under **When Motion Happens → GPT Live Motion Options** (`control.py`, `web_ui.py`). Also hardened `_payload_bool` in `control.py` to unwrap list payloads from hidden+checkbox form inputs cleanly.
  3. Wired post-session Pushover summary delivery (`<Door> | Live Summary`, transcript up to 800 chars) for both motion-triggered GPT Live (`events.py::_background_gpt_live_motion`) and Manual Live Test (`live.py::openai_live_doorbell_events` via `_send_live_pushover_summary`). Skips empty transcripts and respects global mute on motion.
- **Verification:**
  - `py_compile` passed on all 5 modified Python files.
  - `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_ring_camera.py tests/test_ring_agent.py tests/test_ring_auto_agent.py tests/test_ring_eleven_agent.py tests/test_elevenlabs_tts.py tests/test_core_setup.py tests/test_core_feedback.py tests/test_core_reliability.py`: **149 passed, 8 skipped, 25 subtests passed**.
  - Deployed `0.4.47` to Home Assistant Green (`local_viper_core`): verified `/ready` (`200 OK`, `0.4.47`), `/health`, `/api/control/state` (`openai_live_pushover_summary_enabled=False`, `openai_live_motion_seconds=15`, `agent_front=False`, `agent_back=False`, `tts=elevenlabs`), `/api/hatch/status` (`ok=True`), and `/?page=doorbells` (`has_rolling=False`, `has_live_mode=False`, `has_pushover_cb=True`).
- **Remaining / Unverified:** Owner live test of the Pushover summary checkbox + mid-session movement narration, plus screen-reader review.

## Live Duration Selector (15–60s) & Removed Gemini True Live (`0.4.46`)

- Owner confirmed `0.4.45` eliminated the audio pauses/choppiness on speakers.
- **Changes (`0.4.46`):**
  1. Removed **Gemini True Live Audio** (`gemini_true_live`) from the Manual Live Test mode picker (`#live_mode` in `web_ui.py`), making **OpenAI GPT Live Video** the default option (with **Rolling AI Updates** as the second option).
  2. Replaced the Manual Live Test `#live_total_seconds` number box with an accessible `<select>` offering **15, 20, 30, 45, and 60 seconds** (`live.py` clamped to `15..60`, previously `25..120`).
  3. Added a configurable `openai_live_motion_seconds` setting (`control.py`, default `15`, clamped `15..60`), wired it into `_start_gpt_live_motion` / `_background_gpt_live_motion` (`events.py`, with `max_session_seconds = duration + 25`), and exposed an accessible `<select id="openai_live_motion_seconds">` (`15, 20, 30, 45, 60` seconds) under **When Motion Happens → GPT Live Motion Options** (`web_ui.py`).
- **Verification:**
  - `py_compile` passed on all 5 modified Python files.
  - `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_ring_camera.py tests/test_ring_agent.py tests/test_ring_auto_agent.py tests/test_ring_eleven_agent.py tests/test_elevenlabs_tts.py tests/test_core_setup.py tests/test_core_feedback.py tests/test_core_reliability.py`: **148 passed, 8 skipped, 25 subtests passed**.
  - Deployed `0.4.46` to Home Assistant Green (`local_viper_core`): verified `/ready` (`200 OK`, `0.4.46`), `/health`, `/api/control/state` (`openai_live_motion_seconds=15`, `agent_front=False`, `agent_back=False`, `tts=elevenlabs`), `/api/hatch/status` (`ok=True`), and `/?page=doorbells` (`Gemini True Live Audio` removed, `OpenAI GPT Live Video` default, `#openai_live_motion_seconds` and `60 seconds` present).
- **Remaining / Unverified:** Owner live test of a 30–60s session where someone enters the frame mid-session, plus screen-reader pass on the updated Doorbells duration dropdowns.

## Muse Sonos Optimizations (`0.4.45`)

- Applied Muse's Rank #1 Sonos progressive-streaming optimizations to `_ProgressiveTurnMP3Stream` / `_StreamingTurnSpeakerPlayer` (`live.py`):
  1. Switched `/live-turn/<id>.mp3` to strict **`320k` CBR `44.1 kHz` stereo MP3** (`-minrate 320k -maxrate 320k -bufsize 320k`) to fill Sonos's buffer ~2.5× faster.
  2. Preserved the initial spoken burst (~550ms: 150ms pre-roll + 400ms spoken audio) before dispatching speakers.
  3. Added a lightweight **120ms underrun silence guard** (`_guard_underrun`) that feeds 20ms silence frames if WebRTC stalls mid-turn instead of starving Sonos.
  4. Dispatched Sonos and Home Assistant speakers in **parallel threads** inside `_dispatch_turn` so neither waits on the other.
- Also opened port `8099` (`local_viper_core`) and started `core_ssh` (port `22`) on Tyler's Home Assistant Green (`100.68.41.85`, HA on port `80`), upgraded Tyler's Viper Core (`0.4.9-ringfix5`) from `gemini-3.5-flash-lite` / `fast` to `gemini-4-hydrogen` / `smart`, and verified a live night-vision detection on his front door (`18:25`).
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_elevenlabs_tts.py`: **36 passed**. Deployed `0.4.45` to your Home Assistant Green; `/ready` returned `200 OK` (`0.4.45`). Ready for owner live test on **Office Sonos** + **Entry Way Speaker**.

## Audio-Loop `public_state()` Bottleneck Fix (`0.4.44`)

- Found the root cause of `openai_live_parent.py` falling 8+ seconds behind real-time and stalling in `0.4.43` (and causing earlier live-stream choppiness): `control_state.public_state().get("global_mute")` was being called on **every 50ms audio chunk (20–40 times/sec)**, which `deepcopy`-cloned ~400 KB of `cinderella_messages` AND ran `_sync_media_chimes()` disk I/O on every single audio chunk!
- **Fix (`0.4.44`):** Added a fast O(1) `ControlState.is_muted()` helper (`control.py`) with zero `deepcopy` and zero disk I/O, and replaced all per-chunk `public_state().get("global_mute")` calls in `openai_live_parent.py` and `live.py`.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_core_reliability.py`: **38 passed, 5 subtests passed**. Deployed `0.4.44` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.44`). Ready for owner's live test of `/live-turn/` progressive MP3 streaming on Office Sonos + Entry Way Speaker.

## Per-Turn Progressive MP3 Streaming (`0.4.43`)

- Modeled OpenAI Live speaker playback directly on Viper's proven ElevenLabs `/tts-stream/` pattern (`radio=False`, `HEAD` + `GET` progressive MP3, no `x-rincon-mp3radio://` radio headers, no artificial 20ms silence pacer):
  - Added `_ProgressiveTurnMP3Stream` and `_StreamingTurnSpeakerPlayer` in `live.py`, `/live-turn/<turn_id>.mp3` (`HEAD` + `GET`) in `health_server.py`, and wired it into `openai_live_parent.py`.
  - Dispatches to Entryway Google Home and Office Sonos just **400ms** after OpenAI starts speaking word 1 (150ms pre-speech cushion), streams the entire spoken turn continuously in one unbroken HTTP MP3 stream (no mid-sentence pauses, no waiting for the full paragraph, no 3s Sonos radio timeout), and closes cleanly after 600ms of trailing silence.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_elevenlabs_tts.py tests/test_core_reliability.py`: **53 passed, 5 subtests passed**. Deployed `0.4.43` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.43`). Ready for owner live test on Office Sonos + Entry Way Speaker.

## Restored Fast-Clause Stutter-Free Speaker Playback (`0.4.42`)

- Tested continuous live HTTP streaming on `0.4.41` (`13:11`, `back-1798395104874`): Sonos UPnP live-radio `Play()` timed out for 3.03s and owner confirmed continuous HTTP streaming was choppy again due to WebRTC arrival clock drift vs. local relay pacing.
- **Fix (`0.4.42`):** Switched `openai_live_parent.py` back to `_UtteranceSpeakerPlayer` with `0.4.40`'s fast clause flushing (`150ms` pause, `100ms` dip after `1.5s`, `3.0s` max)—combining the proven 100% stutter-free, 180ms dual-speaker dispatch (Entryway Google Home + Office Sonos) with fast clause startup instead of the old 11.7s wait.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py`: **21 passed**. Deployed `0.4.42` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.42`). Ready for owner test of fast-clause playback on Office Sonos + Entry Way Speaker.

## Continuous Pre-Warmed Live Stream on Sonos (`0.4.41`)

- Switched `openai_live_parent.py` back to pre-warmed `_LiveSpeakerStreamer` (`preroll_seconds=0.5`, started at `t=0` during Ring's 3s wake-up) now that `iceServers=[]` (no 36s STUN hang) and `5 FPS` video (no CPU starvation) are both in place, and removed the 250ms re-buffering halt in `_LiveAudioRelay._pace_input` (`150ms` initial cushion, single 20ms silence pad on any isolated tick underflow).
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py`: **21 passed**. Deployed `0.4.41` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.41`). Ready for owner live test on **Office Sonos** + **Entry Way Speaker**.

## Fast Clause Flushing for OpenAI Live Speakers (`0.4.40`)

- Owner enabled `office sonos` (`192.168.4.34`, now enabled alongside `entry way speaker`) and ran a live test (`13:03`, `back-1798394595603`): `offer_ready` **+0.11s**, `openai_started` **+1.17s**, `first_ring_frame` **+2.97s**, and both speakers accepted the WAV in **180ms**—but `_UtteranceSpeakerPlayer` had buffered **11.7s** (almost the full 12s max) before flushing the first clip, causing the ~11s delay before speech began.
- **Fix (`0.4.40`):** Tightened `_UtteranceSpeakerPlayer` in `live.py` to flush fast clauses: `150ms` pause (`7200` bytes), or `100ms` dip once `>= 1.5s` accumulated, with a `3.0s` hard cap (`MAX_UTTERANCE_BYTES = 48000 * 3`).
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py`: **21 passed**. Deployed `0.4.40` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.40`). Ready for owner live re-test on Entryway Google Home + Office Sonos.

## OpenAI Live ICE/STUN Startup Fix & Glitch-Free Utterance WAV Playback (`0.4.38`–`0.4.39`)

- Inspected `12:43` session (`back-1798393421922`): wall-clock runtime was **69s** (`started_at` to `completed_at`) while OpenAI `session_duration_seconds` was **32.12s**—showing ~36s spent outside the active OpenAI session (default `aiortc` STUN gathering on unreachable Green interfaces during `setLocalDescription`), and live HTTP streaming on Google Cast still buffered mid-sentence.
- **Fixes (`0.4.38` → `0.4.39`):**
  1. Set `RTCConfiguration(iceServers=[], bundlePolicy=RTCBundlePolicy.BALANCED)` in `openai_live.py` and added stage-timing logs. Confirmed live in `12:50` session (`back-1798393830216`): `offer_ready` **+0.12s**, `session_created` **+0.55s**, `openai_started` **+0.97s**, `first_ring_frame` **+2.44s**, total wall-clock **35s** (down from 69–107s), `openai_close_confirmed: true`.
  2. Added `_UtteranceSpeakerPlayer` in `live.py` and wired it into `openai_live_parent.py` so OpenAI Live spoken turns are buffered into complete local WAV files (200ms pre-speech cushion, 450ms end-of-utterance detection) and played via `_play_live_audio_on_speakers` (`media-source://` with known `Content-Length` for Google Cast and direct URL for Sonos).
  3. Fixed missing `nonlocal first_audio_logged` in `openai_live.py::receive_audio` (`0.4.39`) which had caused `receive_audio` to exit on the first audio chunk in `0.4.38`.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py`: **21 passed** (45 passed on `0.4.38` suite). Deployed `0.4.39` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.39`). Real back-door OpenAI Live audio test awaits owner verification.

## `audio/wav` Live Relay for Google Cast (`0.4.37`)

- Added uncompressed `audio/wav` (`44.1 kHz` 16-bit stereo PCM, 176.4 KB/sec) live relay support in `live.py` and `health_server.py` (`/live-audio/<session_id>.wav`), automatically selected when Home Assistant/Cast speakers are active without direct Sonos targets (keeps `320k` MP3 when Sonos is also enabled). Eliminates MP3 encoding overhead and fills Google Cast's startup byte buffer 4.4× faster.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py tests/test_core_reliability.py`: **61 passed, 5 subtests passed**. Deployed `0.4.37` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.37`). Ready for free startup-speed test via **Test Live Speaker Stream (No AI Cost)**.

## OpenAI Live 5 FPS / 640px Video Throttle (`0.4.35`–`0.4.36`)

- Deep investigation of the `12:28` live session (`back-1798392496466`) revealed why real OpenAI Live was choppy while the zero-cost audio relay test was smooth: `openai_live.py` was forwarding **713 full-resolution Ring frames in 30.1s (24 FPS!)** into software VP8 encoding (`aiortc`/PyAV) on Home Assistant Green's quad-core ARM Cortex-A55, pegging CPU (`video_packets_sent=675 < 713 frames`) and starving the live audio relay and WebRTC loop.
- **Fix (`0.4.35` → `0.4.36`):** Throttled `openai_live.py::on_video` to **5 FPS** (`OPENAI_LIVE_VIDEO_FPS = 5.0`, bumped from 2 FPS at owner's request) and downscaled frames wider than **640px** (`OPENAI_LIVE_VIDEO_MAX_WIDTH = 640`), cutting VP8 software-encoding CPU load dramatically while keeping live motion fluid for `gpt-live-1.2`.
- **Note on Google Cast startup:** Google Cast (`Default Media Receiver`) still buffers ~2–4s on unbounded `audio/mpeg` HTTP radio streams by design; if startup still feels slow after `0.4.36`, the next architectural option is `audio/wav` streaming or per-utterance MP3 delivery for Cast.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py`: **20 passed** (44 passed on `0.4.35` focused suite). Deployed `0.4.36` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.36`). Live OpenAI playback smoothness and startup speed await owner verification.

## Parallel Startup Speedup (`0.4.34`)

- Previously, OpenAI Live ran three slow startup steps sequentially: OpenAI WebRTC handshake (~2–4s) → Ring WebRTC camera connect + first frame (~2–4s) → speaker relay connect (~1–2s).
- **Fix (`0.4.34`):** Parallelized all three so they run at `t=0`:
  1. `openai_live.py` starts `ring_camera.stream_video_track` immediately alongside `create_session()` / OpenAI WebRTC negotiation (keeping the exact `seconds` video timer starting once both OpenAI is `started` and Ring has delivered its first frame, and cancelling `camera_task` cleanly on any setup error).
  2. `openai_live_parent.py` pre-warms `_LiveSpeakerStreamer` immediately at session start (when `speak=True` and not muted) so Google Cast connects and fills its startup buffer *during* WebRTC negotiation instead of after.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py`: **44 passed**. Deployed `0.4.34` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.34`). Live startup latency and playback smoothness await owner verification.

## WebRTC Playout Jitter Buffer (`0.4.33`)

- Owner confirmed the zero-cost local stream test played **smoothly without stuttering**, while real OpenAI Live was still choppy—isolating the cause to WebRTC/VP8 arrival jitter (±50–150ms) meeting `_LiveAudioRelay`'s 0ms playout buffer (any late WebRTC chunk caused `_pace_input` to emit silence mid-word).
- **Fix (`0.4.33`):** Added a **250ms playout jitter buffer** (`12,000` bytes at 24 kHz mono s16le) in `_LiveAudioRelay._pace_input` (`live.py`) so incoming speech builds a 250ms cushion before draining, and halved `openai_live.py` `receive_audio` batching from `4800` bytes (100ms) to `2400` bytes (50ms).
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py`: **44 passed**. Deployed `0.4.33` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.33`). Live OpenAI playback smoothness awaits owner verification.

## Faster Google Cast Startup (`0.4.32`)

- Owner confirmed `0.4.31` zero-cost live stream test played **without stuttering** on Google Cast (`media_player.entryway_speaker`), but took too long to start talking after Google Home's wake-up chime.
- **Fix (`0.4.32`):** Raised `_LiveAudioRelay` MP3 bitrate from `128k` to `320k` (40 KB/sec vs. 16 KB/sec so Cast hits its initial HTTP byte threshold 2.5× faster), reduced OpenAI Live + test `preroll_seconds` from `1.2s` to `0.5s`, and removed the `0.4s` artificial test start delay.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py`: **44 passed**. Deployed `0.4.32` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.32`). Ready for free re-test via **Test Live Speaker Stream (No AI Cost)**.

## Zero-Cost Live Speaker Stream Test (`0.4.31`)

- Added a **\$0.00** local live speaker stream test (`live.run_live_audio_relay_test`, `POST /api/test/live-audio-relay`, `POST /ui/test/live-audio-relay`, and **Test Live Speaker Stream (No AI Cost)** button on **Doorbells** and **Diagnostics**).
- Streams a locally generated offline 14.5-second 24 kHz mono spoken counting clip (`viper_core/live_stream_test.wav`, counting 1–12 with a brief pause, plus pure-Python tone fallback) through `_LiveSpeakerStreamer` / `_LiveAudioRelay` in 100ms chunks at 1x real-time—matching OpenAI Live's exact audio cadence with zero OpenAI/ElevenLabs/Gemini/Ring calls.
- Respects global mute, enabled doorbell speaker routing, and prevents overlapping relay tests.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py`: **44 passed**. Deployed `0.4.31` to Home Assistant Green; `/ready` (`0.4.31`) and `/?page=doorbells` verified `200 OK`. Ready for free speaker buffering/latency testing with the owner.

## Google Cast Steady PCM Pacer (`0.4.30`)

- Verified `media_player.entryway_speaker` runs Google Cast (`Default Media Receiver`). Even after `0.4.29`, Cast still waited to start and cut out every ~4 words because:
  1. `_LiveAudioRelay` encoded `24000 Hz` mono MPEG-2 MP3 (which Cast's Default Media Receiver buffers poorly) and only wrote bytes when OpenAI audio arrived or after a 400ms keepalive delay, causing Cast's buffer to drain during every natural 200–400ms pause between phrases.
  2. `0.3s` preroll was too small to satisfy Cast's initial HTTP buffer threshold, forcing Cast to wait for several seconds of real-time audio before starting.
- **Fix (`0.4.30`):** Replaced keepalive silence in `_LiveAudioRelay` with a steady **20ms real-time PCM clock** (`_pace_input`, 960 bytes/20ms from `_pcm_queue` or silence so `ffmpeg` never starves during speech pauses), switched `ffmpeg` output to standard **`44100 Hz` stereo `128k` MPEG-1 MP3**, raised OpenAI Live's pre-warmed startup burst to **`1.2s`** (~19 KB immediate Cast buffer fill while video connects), and guarded `process.stdin`/`stdout.close()` against `BrokenPipeError`.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py`: **43 passed**. Deployed `0.4.30` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.30`). Live audible Cast playback awaits owner re-test.

## Live Audio Speaker Latency Fix (`0.4.29`)

- Owner reported speaker time-to-speech was noticeably slower than computer playback.
- **Root causes:** `_LiveAudioRelay` queued `4.0s` of silent preroll before the first word, and `openai_live_parent.py` did not open `_LiveSpeakerStreamer` until after the first OpenAI audio chunk arrived (~1s speaker connect + 4s silence = ~5s lag).
- **Fix (`0.4.29`):** Added `preroll_seconds` parameter to `_LiveSpeakerStreamer` / `_LiveAudioRelay` (defaulting to `LIVE_RADIO_PREROLL_SECONDS` for legacy callers, `0.3s` for OpenAI Live) and pre-warmed `_LiveSpeakerStreamer` in `openai_live_parent.py` as soon as `status == 'live'` (when `speak=True` and not muted).
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py`: **43 passed**. Deployed `0.4.29` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.29`). Real speaker latency and smoothness await owner verification.

## Live Audio Relay Buffering Fix (`0.4.28`)

- Owner ran manual live tests on Front and Back (streaming to `media_player.entryway_speaker`, the only enabled live-streamable doorbell speaker; `office` is Alexa and `office sonos` is disabled) and reported that audio played but buffered/chopped heavily.
- **Root causes in `live.py::_LiveAudioRelay`:**
  1. `_keepalive_silence` had zero grace margin after real audio chunks (`speech_until`), so even minor 10–20ms WebRTC packet jitter allowed it to inject 500ms bursts of dead silence mid-sentence.
  2. `ffmpeg` encoded at `64k` MP3 while `_read_output` called blocking `stdout.read(4096)` (~512ms per chunk), starving the speaker's HTTP jitter buffer.
- **Fix (`0.4.28`):** Added a `0.4s` `last_audio_at` grace window before keepalive silence can inject, switched relay MP3 bitrate to `128k`, and switched `_read_output` to `read1(1024)` (~64ms flush cadence). Added regression test in `tests/test_gpt_live_motion.py`.
- **Verification:** `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_elevenlabs_tts.py`: **43 passed**. Deployed `0.4.28` to Home Assistant Green; `/ready` returned `200 OK` (`0.4.28`). Audible playback smoothness on `media_player.entryway_speaker` (and `office sonos` if enabled) awaits owner re-test.

## Unified Per-Door Motion Modes (`0.4.27`)

- Replaced the two separate per-door motion toggles on the Doorbells page with one unified per-door **Motion Response** dropdown (`front_door_motion_mode`, `back_door_motion_mode`) offering 4 mutually exclusive choices:
  1. `off` — **Off**
  2. `pushover_context` — **Still photo — Pushover and visitor-agent context only (silent)** (preserves existing `motion_descriptions_enabled` behavior)
  3. `still_photo_announce` — **Still photo — Spoken announcement (chime, speaker, and Pushover)** (uses Still Image AI + default ElevenLabs TTS + early motion chime; works while disarmed; never starts visitor agent; yields to button presses and skips while visitor agent is active)
  4. `gpt_live` — **GPT Live — 15-second live video narration (chime and OpenAI voice)**
- Kept legacy boolean keys (`*_door_motion_descriptions_enabled`, `*_door_gpt_live_motion_enabled`) bi-directionally synchronized in `control.py`, with automatic migration from existing saved `control_state.json` (verified live: both doors preserved `pushover_context` on upgrade).
- **Verification:** `py_compile` passed; `pytest -q` across 13 suites passed (**168 passed, 8 skipped, 25 subtests passed**). Deployed `0.4.27` to Home Assistant Green; `/ready` (`0.4.27`), `/health`, `/api/hatch/status`, `/api/control/state` (`front=pushover_context`, `back=pushover_context`, `tts=elevenlabs`), and `/?page=doorbells` all returned `200 OK`. Live spoken still-photo motion and GPT Live back-door motion tests await owner testing.

## Accessible Web UI Cleanup (`0.4.26`)

- Cleaned up `ha_addons/viper_core/viper_core/web_ui.py` for screen-reader clarity and reduced clutter:
  - **Streamlined navigation:** Daily pages (`Dashboard`, `Doorbells`, `Speakers`, `Chimes`, `Hatch Sleep`, `Instant Pot`, `Heat Pumps`, `Refrigerator`, `Vacuum`) stay in the main nav row; secondary pages (`Voice`, `Vacuum Controls`, `Vacuum Messages`, `Settings`, `HA Status`, `Diagnostics`, `Setup`) are tucked into a collapsible `<details>` disclosure (`More pages (Voice, Settings, Diagnostics, Setup)`) that auto-opens when viewing one of those pages. Added direct links to `Vacuum Controls` and `Vacuum Messages` on the `Vacuum` page.
  - **1-sentence page purpose intros:** Every page now has a plain-English `.page-intro` line right under its `<h1>` explaining what the page controls and where related settings live.
  - **Decluttered Doorbells page:** Split the old monolithic `Doorbell AI` form into two independent `<form>` sections with `<fieldset>`/`<legend>` groups: **When Motion Happens** (15s GPT Live motion controls + optional still-image Pushover alerts tucked in `<details>`, with `Save Motion Settings`) and **When Someone Presses the Button** (visitor agent toggle + advanced AI mode/prompts/confirmation sensors tucked in `<details>`, with `Save Button Press Settings`). In **Manual Live Test**, kept AI words, final transcript, speaker status, and live log in the main flow and moved the 13 technical debug fields (`Session`, `State`, `Frames sent`, etc.) into `<details><summary>Live Session Technical Details</summary>`.
  - **Decluttered Settings page:** Grouped alert timing windows in a `<fieldset>` and tucked advanced network URLs/vision model and API key/Pushover fields into labeled `<details>` disclosures showing configured status in the summary.
- **Verification:** `py_compile` passed; `pytest -q` across 13 suites passed (**167 passed, 8 skipped, 25 subtests passed**). Deployed `0.4.26` to Home Assistant Green while no visitor agent was active; `/ready` (`0.4.26`), `/health`, `/api/hatch/status`, and `/?page=doorbells` all returned `200 OK`. Screen-reader review by the owner remains to be confirmed.

## GPT Live Motion Narration (`0.4.25`)

- Implemented bounded 15-second OpenAI `gpt-live-1.2` video narration for Ring motion events, using OpenAI's built-in voice for this feature only while preserving ElevenLabs as the default for normal Viper speech and the existing Ring/ElevenLabs visitor agent.
- **Controls & defaults:** Added per-door toggles (`front_door_gpt_live_motion_enabled`, `back_door_gpt_live_motion_enabled`, both default off), selectable OpenAI motion voice (`openai_live_motion_voice`, default `marin`), per-door cooldown (`openai_live_motion_cooldown_seconds`, default `90s`, range `30–600s`), accessible Doorbells page controls + `aria-live="polite"` status lines, and a Stop action (`/api/doorbell/gpt-live-motion/stop` / `/ui/doorbell/gpt-live-motion/stop`). Works independently of the visitor agent and while Viper is disarmed (respecting global mute and enabled doorbell speakers).
- **15-second limit & safety bounds:** The 15-second active video timer starts when the first decoded Ring video frame arrives (`openai_live.py` + `ring_camera.stream_video_track`). Motion mode enforces a 15-second first-frame timeout, a 40-second hard session wall-clock cap in the worker, and a 60-second parent safety deadline in `openai_live_parent.py`. `force_confirmation=False` keeps the model quiet when nothing meaningful changes.
- **Coordination & priority:** Plays the existing early motion chime (unless muted or visitor agent is active). Replaces the separate still-image `_background_motion_description` camera capture for that door when enabled so the two paths do not fight over the Ring camera; any GPT Live transcript is cached in `_visual_context[door]` and sent to HA/Pushover if `motion_descriptions_enabled` is on. Doorbell button presses immediately stop any running GPT Live motion session (`interrupted_by_button_press`), and motion skips cleanly when the visitor agent is active, global mute is on, or no HA/Sonos doorbell speaker is enabled. Exact `motion_id` deduplication, active-session overlap blocking, and per-door cooldown prevent repeated paid sessions.
- **Diagnostics & closure:** Tracks per-door outcome (`idle`, `running`, `completed`, `skipped`, `interrupted`, `stopped`, `failed`), skip/end reason, `video_duration_seconds`, `session_duration_seconds`, frames/packets, and `openai_close_confirmed` (`True` confirmed, `False` unconfirmed warning, `None` no OpenAI session opened) in `/api/control/state` (`gpt_live_motion`), Doorbells page status, `recent_events`, and sanitized logs (no keys/tokens/URLs).
- **Live conditions checked:** `sensor.back_door_battery` = `98%` (freshly updated); `sensor.front_door_battery` = `3%` (stale from Dec 23/24). Enabled doorbell speakers currently: `entry way speaker` (`ha`) and `office` (`alexa`; Alexa cannot subscribe to live audio relay; `office sonos` is currently disabled). Both visitor agent switches and both GPT Live motion switches remain off after deployment.
- **Pricing estimate (verified Dec 2026):** OpenAI `gpt-live-1.2` bills active audio at \$0.05/min + video input at \$0.02/min (\$0.07/min total while video is active; \$0.02/min standby). Fifteen seconds of active video alone is ~\$0.0175, and including WebRTC setup/teardown (typically ~3–8s of active session time), a single motion narration is roughly \$0.02–\$0.03 (exact billed duration depends on OpenAI's session metering, not strictly 15.0s).
- **Verification:** `py_compile` passed on all modified files. `pytest -q tests/test_gpt_live_motion.py tests/test_openai_live.py tests/test_native_live.py tests/test_ring_camera.py tests/test_ring_agent.py tests/test_ring_auto_agent.py tests/test_ring_eleven_agent.py tests/test_elevenlabs_tts.py tests/test_core_setup.py tests/test_core_feedback.py tests/test_core_reliability.py`: **143 passed, 8 skipped, 25 subtests passed**. Deployed `0.4.25` to Home Assistant Green with verified 37-file SHA256 parity; `/ready` (`0.4.25`), `/health`, `/api/control/state`, `/api/hatch/status`, and `/?page=doorbells` all returned `200 OK`; container logs clean.
- **Awaiting manual verification:** Real back-door motion test with the owner (enable back-door GPT Live motion only, trigger motion without pressing the button, confirm chime, audible OpenAI voice on selected speaker, useful narration, and confirmed OpenAI session closure), plus screen-reader verification of the new Doorbells controls. Existing uncommitted changes in `C:\viper_publish_work` were preserved; no commit was made.

## Existing Ring Agent WebRTC Update

- Owner requested newer libraries for the existing ElevenLabs Ring agent. Deployed Viper `0.4.24` with main aiortc 1.18 and PyAV 19.1, retaining the separate GPT worker and existing ElevenLabs settings. Both automatic Ring agent switches remained off, with no session active during deployment.
- In a temporary Windows target with aiortc 1.18 and PyAV 19.1, 148 tests and 25 subtests passed. New end-to-end local WebRTC tests exercised simulated visitor audio to ElevenLabs, ElevenLabs reply audio to Ring, and a goodbye ending. Corrected an older stall fixture that sent two frames instead of one; aiortc 1.18 releases both whereas 1.14 had buffered one. Four test-only VP8 unused-option warnings were emitted. Temporary test dependency directory remains at `%TEMP%/viper-aiortc-118-verification` because cleanup was blocked by the execution policy.
- After deployment, `/ready`, `/health`, `/api/control/state`, `/api/hatch/status` returned 200; Viper, Pantry Reader, and the Instant Pot network were started. The real back-door Ring video and Gemini rolling analysis worked. GPT Live received 605 video frames and 2,731 video packets, returned 271 audio chunks, and confirmed session closure. TTS remained ElevenLabs and both agent switches remained off.
- A real visitor conversation on the updated ElevenLabs agent has not yet been tested. Ask the owner to open back-door Live View in Ring, then run a short manual agent test; confirm greeting, visitor transcript/reply, farewell and disconnect. Back camera was again described as blurry; its physical cause is unverified.

## GPT Live Video

- Owner requested native live doorbell video with GPT's own voices, keeping ElevenLabs for other speech. The existing Ring native back-door live stream connected and Gemini analyzed its frames, but described the image as blurry/obscured; visual quality was not independently verified.
- Deployed Viper `0.4.23`: separate manual GPT-Live video narrator and selectable OpenAI built-in voices. Ring frames flow over a real WebRTC video track; the Ring microphone is not forwarded in this first version. The normal ElevenLabs engine and Gemini live default remain unchanged. Secrets pass to the isolated worker through stdin, never command arguments.
- At the time of this GPT Live work, production `aiortc==1.14.0` stalled in DTLS after ICE; an isolated subprocess using `aiortc==1.18.0` under `/opt/viper-openai-webrtc` fixed it. The main runtime was subsequently upgraded to 1.18 in `0.4.24`; the worker remains separately installed. The temporary transport-probe source and endpoint were removed. A real back-door test delivered 606 video frames and 2,752 RTP packets, emitted 279 PCM chunks and a GPT transcript, and confirmed OpenAI session closure. An earlier Cedar test had peak PCM amplitude 14,873 and verified Stop with confirmed closure. Physical speaker playback has not yet been confirmed. Prior failed pre-sideband sessions did not have confirmed finalization.
- GPT and Gemini both described the back image as very blurry; the physical cause is unverified. Front capture timed out with zero frames and Home Assistant reported front battery 3%. Existing Gemini rolling capture of the back camera still worked after the isolated runtime was installed.
- Tests: `pytest -q tests/test_openai_live.py tests/test_native_live.py tests/test_ring_camera.py tests/test_core_setup.py tests/test_core_reliability.py tests/test_hatch_control.py tests/test_localthings_fridge.py`: 95 passed, 5 skipped, 9 subtests passed. `/ready`, `/health`, `/api/control/state`, `/api/hatch/status` returned 200. Next: owner selects OpenAI GPT Live Video in Viper's Live Console, chooses a voice and speaker playback, and verifies speech and camera scene; check camera image quality and recharge the front battery. Screen-reader and physical speaker playback remain unverified.

## LocalThings Refrigerator Migration

- The native SmartThings integration was already absent; removed its failing `viper_smartthings_guard` config entry at the owner's request. LocalThings exposes the fridge and freezer door sensors, temperatures, filter data, and an ice-maker-enabled switch.
- The old ice automations treated a switch transition as an ice-dispense event; LocalThings describes its switch as persistent ice-maker enable, not a verified dispenser event. Disabled all three legacy ice-usage/refill automations to avoid unintended maker shutoff or false counts; preserve their configuration for investigation. Manual Viper ice on/off is being migrated separately. Disabled old SmartThings auto-repair and cleared its stale entry ID in Viper's add-on options.
- Deployed Viper Core `0.4.21` with shared LocalThings entity references for door health, status, and manual ice-maker on/off, and updated the Home Assistant package door router and stale check. HA configuration check and automation reload succeeded. `/ready`, `/health`, `/api/control/state`, and `/api/hatch/status` returned 200. LocalThings is loaded, both door sensors report closed, the LocalThings ice-maker switch and Viper template switch agree it is on, and fridge health is non-stale. Pantry Reader and the Instant Pot network remain started. The temporary package rollback copy was removed after validation.
- `pytest -q tests/test_localthings_fridge.py tests/test_core_setup.py tests/test_core_feedback.py tests/test_core_reliability.py tests/test_hatch_control.py tests/test_hatch_probe.py`: 87 passed, 9 subtests passed. No physical ice-maker action or refrigerator door test was performed. The owner says dispensing ice may turn the ice maker on automatically. Next, with owner present, verify the new LocalThings switch's actual transition when dispensing from an off state; only then decide whether the legacy shutoff/count/refill automations can be remapped. Do not assume the ice-making-status sensor represents dispensing.
- LocalThings reports filter status `replace` and usage `100`; this is a device-reported reminder, not proof of filter age. Existing uncommitted changes were preserved and no commit was made.

## 2026-12-12 Hatch Morning Routines

- Jamison's M/W/F 5:00 routine was disabled; T/Th 6:00 routine is enabled but both steps have sound disabled. Owner requested no sound and Pure Red 5:00-6:00 followed by Purple 6:00-6:15 M/W/F. Saved and verified that schedule enabled and silent; the T/Th schedule was not modified. Hatch assigned a new routine and step IDs on save. Do not delete either routine.
- Added a labeled name field and separate rename-only operation, adapting rename and toggle verification to Hatch's replacement IDs. Deployed Viper Core `0.4.20`, with `/ready`, `/health`, `/api/control/state`, and `/api/hatch/status` returning 200 and both routines present after restart. Rename behavior is tested with a mock but has not been exercised against a real rename; actual scheduled playback and screen-reader use remain unverified. Existing workspace changes are uncommitted and must be preserved.
- `python -m pytest -q tests/test_hatch_control.py tests/test_hatch_probe.py tests/test_core_feedback.py tests/test_core_reliability.py tests/test_core_setup.py tests/test_instantpot_web.py`: 88 passed, 9 subtests passed. No real routine was deleted. Next verify M/W/F 5:00 red and 6:00 purple in use, and let the owner test renaming using the Edit control and Rename playlist only.

## 2026-12-12 Instant Pot Recovery

- The private-network add-on was stopped while Viper, Pantry Reader, and its watchdog remained started. Watchdog logs show stale-heartbeat recovery stopped the add-on and cleaned up but did not restart it. A prior profile-cleanup failure also appears in older logs; the latest precise heartbeat trigger is not yet established.
- Deployed network `0.1.4` and watchdog `0.1.1`. After successful watchdog stop and cleanup, the watchdog requests a restart only for automatic normal operation; transient start failures retry with backoff. The network supervisor restarts an exited bridge process at most every 30 seconds after verifying guard and isolation. Cleanup retains isolation when NetworkManager cannot confirm profile absence.
- Both add-ons started; logs show the isolated AP and bridge started. Viper and Pantry Reader remained started; Viper `/ready`, `/health`, `/api/control/state`, and `/api/hatch/status` returned 200. Viper status requests reached the bridge but the cooker did not return a status. Viper currently describes that condition as an unavailable bridge, which is misleading.
- Tests: 54 passed, 3 skipped, 54 subtests passed in the focused Instant Pot suite; 7 passed and 5 skipped for network and restart tests on Windows (sh/jq unavailable). An independent shell simulation on Green exercised normal restart, manual boot, one-shot provisioning, and already-running decisions. Shell syntax checks passed on Green. Live watchdog fault injection, bridge-child failure, unplug/replug reconnection, and a Green reboot were not tested. No cooking commands were sent. Existing uncommitted work remains untouched; no commit was made.
- Next: when the owner can plug in the cooker, refresh status and verify automatic rejoin, then unplug/replug and repeat without starting cooking. Investigate clearer offline-versus-bridge status; don't assume status failure proves the appliance is unplugged. Preserve isolation, credentials, and the kernel-matched driver.

**Date:** 2026-12-06
**Objective:** Evaluate Viper Core on Home Assistant Green, resolve Hatch command drops (`0.4.16`–`0.4.19`), upgrade Hatch Sleep (`0.4.17`), fix Instant Pot private network self-recovery (`0.1.3`), and verify live on Home Assistant Green.

## Completed Work
1. **Synced Dec 1 HA Green edits into `C:\viper_publish_work\ha_addons\viper_core`:**
   - Pulled `hatch_control.py`, `instantpot_bridge.py`, `web_ui.py`, `health_server.py` (preserving `MAX_REQUEST_BYTES` 413 protection), and `viper_core_package.yaml` (`wait_template` fix on `switch.refrigerator_cubed_ice`).
   - Removed unused root `/local_apps/local/viper_core/control.py` on the Green.
2. **Hatch reliability & diagnostics (`viper_core/hatch_control.py`, `viper_core/web_ui.py`):**
   - Fixed `resumed()` so shadow refresh runs off `awscrt`'s native MQTT callback thread with retries and full-reconnect fallback if `document_version` does not recover.
   - Subscribed to AWS IoT `update_shadow_rejected`, added credential-safe lifecycle & command logging, and exposed `document_version` + `last_shadow_rejection` in `/api/hatch/status`.
   - Switched `_hatch_controls()` JS to `viperBasePath()` and rebuilt `<option>` elements on sound search instead of relying on `option.hidden`.
3. **ElevenLabs / TTS fix (`viper_core/events.py`):**
   - Short-circuited `_speak()` when 0 speakers are enabled and `_speak_with_ai_tts()` when 0 HA/Sonos speakers are enabled.
   - Deleted unused TTS files immediately when playback fails instead of waiting 24 hours.
4. **Polling bloat & thread safety (`viper_core/control.py`, `viper_core/health_server.py`, `viper_core/__main__.py`, `viper_core/status.py`):**
   - Added `threading.RLock()` around `ControlState` reads, mutations, and atomic `_save()`.
   - Omitted ~386 KB `cinderella_messages` from `/api/control/state` (now `8.4 KB`, down from `454 KB`) and `/health` (`76.4 KB`, down from `560 KB`), added `/api/control/cinderella-messages`, and preserved `/?page=vacuum-messages`.
   - Made `/ready` lightweight (`83 B`, `6 ms`) without invoking `build_status_snapshot()`.
5. **Config, Watchdog, logs, and accessibility (`config.yaml`, `__init__.py`, `Dockerfile`, `__main__.py`, `web_ui.py`):**
   - Bumped `config.yaml` and `__init__.py` to `0.4.16`, added `watchdog: "http://[HOST]:[PORT:8099]/ready"`, changed `fallback_ha_token` to `password?`, pinned `google-genai==3.7.0`.
   - Downgraded steady-state 60s HA API heartbeats from `INFO` to `DEBUG`.
   - Updated `web_ui.py` to single `<h1>` per page and contextual table region `aria-label`s.
   - Deployed `0.4.16` to HA Green, enabled Supervisor Watchdog (`watchdog: true`), disabled redundant `automation.viper_core_ring_doorbell_router`, and removed the 7 orphaned `unavailable` legacy Viper automations via HA WebSocket API (`config/entity_registry/remove`).
6. **Hatch Sleep Upgrade & Home Assistant Integration (`0.4.17`):**
   - Added real AWS IoT shadow confirmation in `hatch_control.py` (`CallbacksMixin` + `threading.Condition`, 4s wait) returning `confirmed: true` with plain-English message + `device` snapshot (or immediate shadow rejection).
   - Added `GET /api/hatch/summary` (`861 B`), readable `charging_label` / `sound_name` / `favorite_name` / `battery_low`, `toggle_routine` + `backup_routines()` safety net, `reconnect`, and `'default'` device/favorite targeting.
   - Upgraded Hatch web UI (`web_ui.py`) to auto-load on page open, update device state in place without losing focus, add `Volume -5%` / `+5%`, `Reconnect Hatch`, and per-routine `Enable` / `Disable` buttons.
   - Added `ha_addons/viper_core/viper_hatch_package.yaml` and installed it at `/homeassistant/packages/viper_hatch_controls.yaml`.
   - Deployed `0.4.17` and verified live silent confirmation (`volume` `38 -> 39 -> 38`, `confirmed: true`).
7. **Instant Pot Private Network Self-Recovery Fix (`local_viper_instantpot_network` `0.1.3`):**
   - Diagnosed why Instant Pot was offline: `local_viper_instantpot_network` had been permanently stopped by `local_viper_instantpot_watchdog` because `network.sh` `cleanup()` treated an already-deleted `viper-instantpot-private` profile as an error and left `/share/viper-instantpot-network-owner` behind during the 30s retry pause.
   - Patched `cleanup()` in `ha_addons/viper_instantpot_network/network.sh` to check profile presence before deleting and fail-closed re-verify absence, added regression test in `tests/test_instantpot_network.py`, and deployed `0.1.3` to HA Green.
8. **Hatch Shadow `series` Poisoning Root Cause & Fix (`0.4.18` -> `0.4.19`):**
   - Added read-only `GET /api/hatch/shadow` (`0.4.18`) and captured the exact live AWS IoT shadow failure on Jamie's Sleep 5000 (`riotPlus`, firmware `7.1.650`): `set_dynamic_light` (`Goodnight Starlight`, `id: 331`) wrote a 7-frame `current.color.series` array into `state.desired`, which Rest+ 2nd Gen firmware never echoes in `state.reported`. Because `delta = desired - reported`, the 7-frame `series` array stayed permanently stuck in `desired` and `delta`, causing subsequent `sound`/`off` commands to fail and triggering repeated firmware watchdog resets (`ResetButt_OtherWDT` at `18:36:58` and `18:45:59`).
   - Fixed `catalog_light_color()`, `set_dynamic_light()`, and `set_solid_light()` in `hatch_control.py` (`0.4.19`) to never write `series` arrays (`[...]` or `[]`) to AWS IoT shadow (retaining first-frame RGBW fallback for dynamic effects and sending `'series': None` to delete any leftover key).
   - Added `_merge_shadow_doc()`, `_shadow_has_stale_series()`, and automatic stale-`series` cleanup inside `action()` (atomic single-update purge on `off`, pre-command purge on other actions).
   - Deployed `0.4.19` and verified live: `off` purged the poisoned `series` key and confirmed in `0.7s` (`doc_version 4836 -> 4838`), then `dynamic_light` (`Goodnight Starlight`, `id: 331`) confirmed in `0.5s` (`4838 -> 4840`) and `off` confirmed in `1.5s` (`4840 -> 4842`) with `stale_series: false`.

## Modified Files
- `ha_addons/viper_core/config.yaml`
- `ha_addons/viper_core/Dockerfile`
- `ha_addons/viper_core/viper_core_package.yaml`
- `ha_addons/viper_core/viper_core/__init__.py`
- `ha_addons/viper_core/viper_core/__main__.py`
- `ha_addons/viper_core/viper_core/control.py`
- `ha_addons/viper_core/viper_core/events.py`
- `ha_addons/viper_core/viper_core/hatch_control.py`
- `ha_addons/viper_core/viper_core/health_server.py`
- `ha_addons/viper_core/viper_core/instantpot_bridge.py`
- `ha_addons/viper_core/viper_core/status.py`
- `ha_addons/viper_core/viper_core/web_ui.py`
- `tests/test_core_reliability.py`, `tests/test_elevenlabs_tts.py`, `tests/test_hatch_control.py`
- Project docs: `AGENTS.md`, `ARCHITECTURE.md`, `CHANGELOG.md`, `DECISIONS.md`, `HANDOFF.md`, `KNOWN_ISSUES.md`, `PROJECT_STATUS.md`, `REGRESSION_TESTS.md`

## Tests & Live Verification
- `py_compile` passed on modified `ha_addons/viper_core/viper_core/*.py`.
- `pytest -q tests/test_hatch_control.py tests/test_hatch_probe.py tests/test_core_reliability.py tests/test_elevenlabs_tts.py tests/test_core_feedback.py`: **59 passed, 5 subtests passed** (including new regression tests for `series: None`, stale `series` auto-purge on `off`/`volume`, `_merge_shadow_doc`, and `shadow_debug` `datetime` serialization).
- Earlier full Viper Core test run (`11` test files): **169 passed** (note one transient Windows loopback `WinError 10053` flake in `test_instantpot_web.py::test_direct_port_cannot_send_cooker_commands` that passed on immediate re-run).
- `pytest tests/test_viper_release.py -k viper_core`: **69 passed**, 3 pre-existing failures from earlier repo drift (`live.py`, `_openai_speed`, `gpt-6-astra`).
- Live HA Green verification passed for `0.4.19` (`watchdog: true`, `/ready`, `/api/hatch/shadow`, live `off` recovery + `dynamic_light` -> `off` cycle) and `local_viper_instantpot_network` `0.1.3`.

## Awaiting Manual Verification
- Screen-reader verification (JAWS/NVDA/VoiceOver) of heading levels, table region labels, and Hatch Sleep page controls in the live Viper Core web UI.
- Physical check of dynamic light visuals and sound playback on Jamie's Sleep 5000 when convenient.

## Recommended Next Steps
1. Have the owner verify the updated web UI with JAWS/NVDA/VoiceOver and physically test Hatch dynamic light + sound playback.
2. Clean up old `.bak` files in `/homeassistant/packages/` if desired.
3. Review uncommitted changes in `C:\viper_publish_work` and create a commit when ready.
