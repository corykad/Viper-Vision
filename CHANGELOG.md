# Changelog

## 0.4.61 (2026-12-30) — One-Button "Check My Setup" Self-Check & Plug-and-Play Defaults
- Added **Check My Setup** (`POST /ui/doorbell/self-check`, `GET /api/doorbell/self-check` in `events.py`, `health_server.py`, `web_ui.py`) checking camera health, low battery, stale Ring `event.*` motion triggers, enabled speakers, and required API keys in plain English, plus defaulted new installs to `openai_live_focus = detailed_blind` (`control.py`). Deployed `0.4.61`.

## 0.4.60 (2026-12-29) — 10fps 1080p Video, Night Enhancement & Best-Frame Pushover Snapshots
- Tuned PC offload worker to `10 FPS` at `1920 × 1080` for higher per-frame VP8 sharpness (`scripts/pc_live_worker.py`, `scripts/install_pc_live_worker.ps1`).
- Added automatic night-vision auto-contrast + gentle sharpening (`_enhance_night_frame`, PC worker only) and sharpness/activity-scored best-frame Pushover snapshots (`_score_snapshot_frame`) in `openai_live.py`. Deployed `0.4.60`.

## 0.4.58 (2026-12-29) — GPT Live Prompt Editor & Detailed & Clear Preset
- Added **GPT Live Prompt Style** (`detailed_blind`, `balanced`, `people_packages`, `deliveries`, `security`, `custom`) and collapsible **GPT Live Custom Prompt** textarea in Doorbells (`control.py`, `openai_live.py`, `openai_live_parent.py`, `openai_live_worker.py`, `scripts/pc_live_worker.py`, `web_ui.py`), mirroring the still-image Prompt Editor. Deployed `0.4.58` and restarted PC offload worker.

## 0.4.56–0.4.57 (2026-12-28) — Ring-MQTT `binary_sensor.*` Motion & Ding Trigger Support
- Added `binary_sensor.*_motion` and `binary_sensor.*_ding` support in `doorbell_listener.py` and `control.py` and switched all 4 live triggers from stale built-in Ring `event.*` entities to live Ring-MQTT binary sensors. Deployed `0.4.57`.

## 0.4.53 (2026-12-27) — Zero-Buffer ffmpeg MP3 & 100ms Sonos Dispatch
- Added `-fflags nobuffer -flags low_delay -probesize 32 -analyzeduration 0` and removed `-bufsize 320k` VBV lookahead in `_ProgressiveTurnMP3Stream` (`live.py`), plus lowered `PRE_ROLL_BYTES` and `START_DISPATCH_BYTES` to `100ms` to eliminate ~2s of ffmpeg startup buffering. Deployed `0.4.53`.

## 0.4.52 (2026-12-27) — Fast 0.35s PC Fallback & 200ms Sonos Dispatch
- Lowered PC offload WebSocket timeout to `0.35s` with a 30-second offline cache (`openai_live_parent.py`) and lowered `_StreamingTurnSpeakerPlayer.START_DISPATCH_BYTES` from `400ms` to `200ms` (`live.py`). Deployed `0.4.52`.

## 0.4.51 (2026-12-27) — PC 1080p/15fps GPT Live Video Offload with Automatic Green Fallback
- Added desktop GPT Live WebRTC offload worker (`scripts/pc_live_worker.py`, `scripts/install_pc_live_worker.ps1`) running on `corydesktop` (`ws://100.96.109.120:8767/live`) at **1920px / 15 FPS**.
- Updated `openai_live.py`, `openai_live_parent.py`, `control.py`, and `web_ui.py` to try the PC worker with a 1.2s timeout and automatically fall back to Home Assistant Green (`640px / 5 FPS`) whenever the PC is off or unreachable. Deployed `0.4.51`.

## 0.4.50 (2026-12-27) — Cory Desktop Remote Recovery (RIM + Forced Reboot)
- Added **Desktop Remote Recovery (RIM)** buttons (`Restart RIM on Cory Desktop` and `Reboot Cory Desktop (Force)`) on Viper Core's Dashboard (`web_ui.py`, `health_server.py`, `events.py`) backed by Home Assistant `/homeassistant/packages/viper_desktop_recovery.yaml` over Tailscale SSH, plus Windows `RIM Host` automatic crash recovery (`scripts/setup_rim_recovery.ps1`). Deployed `0.4.50`.

## 0.4.49 (2026-12-27) — GPT Live Focus Presets, Smart Early-Stop, Quiet Hours, Pushover Snapshots & Cleanup
- Added GPT Live focus presets (`openai_live_focus`), smart early-stop after quiet (`openai_live_early_stop_seconds`), motion quiet hours (`motion_quiet_hours_enabled` / start & end hours), and JPEG snapshot attachments (`attachment_base64`) on Pushover summaries (`control.py`, `openai_live.py`, `openai_live_parent.py`, `openai_live_worker.py`, `events.py`, `live.py`, `web_ui.py`). Deployed `0.4.49`.
- Removed 15 historical backup files in `/homeassistant/packages/` on Green, removed deprecated `build.yaml`, and fixed 9 stale assertions in `tests/test_viper_release.py`.

## 0.4.48 (2026-12-27) — Gate All Ring Motion AI Modes Behind `Viper Armed`
- Updated `_handle_doorbell` (`events.py`) so that when `Viper Armed` is off (disarmed), all automatic Ring motion modes (`gpt_live`, `still_photo_announce`, and `pushover_context`) are skipped immediately with zero OpenAI/Gemini calls and zero credits spent. Deployed `0.4.48`.

## 0.4.47 (2026-12-27) — Removed Rolling AI Updates & Added GPT Live Pushover Summaries
- Removed `Rolling AI Updates` and the redundant `#live_mode` dropdown from Manual Live Test (`web_ui.py`), leaving a clean OpenAI GPT Live Video test form.
- Added `openai_live_pushover_summary_enabled` checkbox in Doorbells **GPT Live Motion Options** (`control.py`, `web_ui.py`) and wired post-session Pushover summary delivery for both motion-triggered and manual GPT Live sessions (`events.py`, `live.py`). Deployed `0.4.47`.

## 0.4.46 (2026-12-27) — 15–60s Live Duration Selectors & Removed Gemini True Live
- Removed `Gemini True Live Audio` from the Manual Live Test mode picker (`web_ui.py`), making `OpenAI GPT Live Video` the default.
- Added accessible `15 / 20 / 30 / 45 / 60 seconds` duration `<select>` pickers for both Manual Live Test (`live.py`, `web_ui.py`) and GPT Live Ring motion narration (`openai_live_motion_seconds` in `control.py`, `events.py`, `web_ui.py`). Deployed `0.4.46`.

## 0.4.45 (2026-12-27) — Muse Sonos Progressive MP3 Optimizations
- Upgraded `_ProgressiveTurnMP3Stream` (`live.py`) to `320k` CBR `44.1 kHz` stereo MP3, added a 120ms WebRTC underrun silence guard, and parallelized Sonos + Home Assistant speaker dispatch inside `_StreamingTurnSpeakerPlayer`. Deployed `0.4.45`.

## 0.4.44 (2026-12-27) — Fixed Per-Chunk `public_state()` Bottleneck in Live Audio Loop
- Added O(1) `ControlState.is_muted()` (`control.py`) and replaced per-audio-chunk `control_state.public_state().get("global_mute")` calls in `openai_live_parent.py` and `live.py` (which previously deep-copied ~400 KB of `cinderella_messages` and synced chimes on disk 20–40×/sec during live audio). Deployed `0.4.44`.

## 0.4.43 (2026-12-27) — Per-Turn Progressive MP3 Streaming for OpenAI Live
- Added `_StreamingTurnSpeakerPlayer` / `_ProgressiveTurnMP3Stream` (`live.py`, `health_server.py`, `openai_live_parent.py`) using `/live-turn/<turn_id>.mp3` (`HEAD` + `GET`, `radio=False` like ElevenLabs `/tts-stream/`). Dispatches 400ms after OpenAI starts speaking and streams the entire turn continuously without mid-sentence pauses, silence-pacer drift, or Sonos radio timeouts. Deployed `0.4.43`.

## 0.4.42 (2026-12-27) — Restored Fast-Clause Stutter-Free OpenAI Live Speaker Playback
- Restored `_UtteranceSpeakerPlayer` in `openai_live_parent.py` using `0.4.40`'s fast 1.5–3.0s clause flushing (180ms dual-speaker dispatch on Office Sonos + Entry Way Speaker, zero stuttering, no 3s Sonos live-radio timeout). Deployed `0.4.42`.

## 0.4.41 (2026-12-27) — Continuous Pre-Warmed Live Stream for OpenAI Live
- Switched OpenAI Live speaker playback (`openai_live_parent.py`) back to pre-warmed `_LiveSpeakerStreamer` (started at `t=0` alongside Ring + OpenAI WebRTC, now that `iceServers=[]` and 5 FPS video are active) and updated `_LiveAudioRelay._pace_input` (`live.py`) to a 150ms initial cushion without mid-speech 250ms re-buffering halts. Deployed `0.4.41`.

## 0.4.40 (2026-12-27) — Fast Clause Flushing for OpenAI Live Speakers
- Tightened `_UtteranceSpeakerPlayer` (`live.py`) from 12s/450ms utterance buffering to 1.5–3.0s fast clause flushing (150ms pause or 100ms dip after 1.5s) so Google Cast and Sonos start speaking within seconds while staying stutter-free. Deployed `0.4.40`.

## 0.4.38–0.4.39 (2026-12-27) — OpenAI Live ICE/STUN Fix & Glitch-Free Utterance WAV Playback
- Disabled unnecessary default STUN gathering (`iceServers=[]`) in `openai_live.py` (verified live: `offer_ready` +0.12s, `openai_started` +0.97s, `first_ring_frame` +2.44s, down from ~38s) and fixed `nonlocal first_audio_logged` in `receive_audio` (`0.4.39`).
- Added `_UtteranceSpeakerPlayer` (`live.py`, `openai_live_parent.py`) to play OpenAI Live spoken turns as complete local WAV clips with known `Content-Length` on Google Cast and Sonos. Deployed `0.4.39`.

## 0.4.37 (2026-12-27) — Uncompressed `audio/wav` Live Relay for Google Cast
- Added `/live-audio/<session_id>.wav` (`44.1 kHz` stereo PCM WAV, 176 KB/sec) in `live.py` and `health_server.py` for Home Assistant / Google Cast speakers (keeping `320k` MP3 when Sonos targets are enabled) to cut Cast startup buffering delay and remove MP3 encoding overhead. Deployed `0.4.37`.

## 0.4.35–0.4.36 (2026-12-27) — OpenAI Live 5 FPS / 640px Video Throttle
- Throttled Ring→OpenAI Live video forwarding in `openai_live.py` from 24 FPS full-res to 5 FPS at 640px max width to eliminate ARM CPU starvation of the live audio stream while keeping live video fluid. Deployed `0.4.36`.

## 0.4.34 (2026-12-27) — Parallel Startup for OpenAI Live Video & Speaker
- Started Ring WebRTC video capture in parallel with OpenAI Live WebRTC setup (`openai_live.py`) and pre-warmed the speaker audio relay immediately at session start (`openai_live_parent.py`), cutting several seconds of serialized startup delay. Deployed `0.4.34`.

## 0.4.33 (2026-12-27) — WebRTC Playout Jitter Buffer for Live Speaker Audio
- Added a 250ms playout jitter buffer in `_LiveAudioRelay._pace_input` (`live.py`) and halved OpenAI Live audio chunk batching to 50ms (`openai_live.py`) to eliminate mid-word choppiness caused by WebRTC/VP8 arrival jitter. Deployed `0.4.33`.

## 0.4.32 (2026-12-27) — Faster Google Cast Live Stream Startup
- Raised `_LiveAudioRelay` MP3 bitrate to `320k` (2.5× faster byte-buffer fill for Google Cast), lowered OpenAI Live and relay test preroll to `0.5s`, and removed the `0.4s` relay test start delay. Deployed `0.4.32`.

## 0.4.31 (2026-12-27) — Zero-Cost Live Speaker Stream Test
- Added **Test Live Speaker Stream (No AI Cost)** on Doorbells and Diagnostics (`live.py`, `events.py`, `health_server.py`, `web_ui.py`, `live_stream_test.wav`) to test live speaker buffering and latency using a local 14.5-second spoken counting clip at 100ms chunk cadence with zero AI or Ring usage. Deployed `0.4.31`.

## 0.4.30 (2026-12-27) — Google Cast Steady 20ms PCM Pacer & 44.1kHz Stereo MP3
- Replaced keepalive silence in `_LiveAudioRelay` (`live.py`) with a steady 20ms real-time PCM clock and switched output to standard `44100 Hz` stereo `128k` MPEG-1 MP3 with a `1.2s` pre-warmed startup burst for OpenAI Live (`openai_live_parent.py`), plus `OSError`-safe pipe cleanup. Deployed `0.4.30`.

## 0.4.29 (2026-12-27) — Live Audio Speaker Latency Fix
- Cut OpenAI Live speaker preroll from `4.0s` to `0.3s` and pre-warmed the speaker audio relay as soon as the live video session enters `live` state (`live.py`, `openai_live_parent.py`), eliminating ~4–5s of speaker startup lag. Deployed `0.4.29`.

## 0.4.28 (2026-12-27) — Live Audio Relay Buffering Fix
- Fixed mid-speech buffering/chopping in `_LiveAudioRelay` (`live.py`) by adding a `0.4s` grace window before keepalive silence injection, raising MP3 relay bitrate to `128k`, and flushing `1024`-byte chunks via `read1()` instead of blocking `read(4096)`. Deployed `0.4.28`.

## 0.4.27 (2026-12-27) — Unified Per-Door Motion Modes (Still Photo Spoken + Silent + GPT Live)
- Unified per-door Ring motion settings into one `Front/Back door motion response` selector (`off`, `pushover_context`, `still_photo_announce`, `gpt_live`) on the Doorbells page, adding spoken still-photo motion announcements (early chime + ElevenLabs/default TTS + Pushover + visitor-agent context) alongside silent Pushover context and 15-second GPT Live narration. Preserved existing `pushover_context` settings on upgrade and deployed `0.4.27`.

## 0.4.26 (2026-12-27) — Accessible Web UI Cleanup
- Streamlined top navigation into primary daily pages plus a collapsible `More pages` disclosure for secondary/system pages, and added plain-English 1-sentence purpose intros under every page's `<h1>`.
- Split the Doorbells page into separate **When Motion Happens** and **When Someone Presses the Button** forms, tucked rarely-used AI prompts, press confirmation sensors, and 13 manual live technical debug readouts into `<details>` disclosures, and grouped Settings into timing vs. collapsible Network URLs and API Keys sections. Deployed `0.4.26`.

## 0.4.25 (2026-12-27) — GPT Live 15-Second Ring Motion Narration
- Added per-door GPT Live (`gpt-live-1.2`) 15-second live video narration for Ring motion events (`front_door_gpt_live_motion_enabled`, `back_door_gpt_live_motion_enabled`, default off), selectable OpenAI motion voice (`openai_live_motion_voice`), and per-door cooldown (`openai_live_motion_cooldown_seconds`, default 90s) without turning on the visitor agent or changing the ElevenLabs default.
- Enforced a bounded 15-second video timer starting on the first decoded Ring frame, tighter first-frame/session hard caps, exact `motion_id` deduplication, active-session overlap guard, button-press priority (interrupts motion narration), visitor-agent coordination, global mute / live-speaker checks, honest OpenAI session closure confirmation diagnostics, and accessible Doorbells page controls. Deployed `0.4.25` to Home Assistant Green; real back-door motion and audible speaker playback await owner testing.

## Ring Agent WebRTC Update
- Updated the main Viper runtime to aiortc 1.18 and PyAV 19.1. Added a simulated end-to-end two-way Ring/ElevenLabs conversation regression and verified real back-camera video and GPT Live after deployment. Physical agent conversation remains to be tested.

## GPT Live Doorbell Video
- Added manual GPT-Live 1.2 WebRTC video narration and selectable OpenAI voices using an isolated aiortc 1.18 worker. Preserved Gemini and ElevenLabs defaults. Verified back camera video, generated audio, Stop and session closure without physical speaker playback. Ring microphone input is not implemented.

## LocalThings Refrigerator Migration
- Migrated Viper fridge status, door routing, health checks and manual ice-maker control to LocalThings. Removed the obsolete SmartThings guard and disabled SmartThings auto-repair. Paused legacy ice usage/refill automations pending physical dispense-signal verification. Deployed `0.4.21`.

## 2026-12-12
- Added Hatch playlist names and a rename-only operation, preserving schedule and steps and accounting for Hatch assigning new IDs on edits. Enabled the owner's requested silent M/W/F red-to-purple schedule. Deployed Viper Core `0.4.20`; real scheduled playback and live rename remain to be checked.
- Added guarded automatic network restart after successful watchdog recovery and supervised bridge-process restart; cleanup retains isolation when profile state cannot be verified. Deployed network `0.1.4` and watchdog `0.1.1`. See `HANDOFF.md` for verification limits.

## 0.4.19 (2026-12-06) — Hatch AWS IoT Shadow `series` Poisoning Fix
- **Root-cause fix for Hatch stopping commands (`hatch_control.py`):** Stopped writing `current.color.series` arrays (`[...]` or `[]`) into AWS IoT Device Shadow updates in `catalog_light_color()`, `set_dynamic_light()`, and `set_solid_light()`. Rest+ 2nd Gen firmware (`7.1.650`) never reports `current.color.series`, leaving the array permanently stuck in AWS IoT `desired`/`delta` (causing subsequent commands like `sound`/`off` to fail and triggering firmware watchdog resets `ResetButt_OtherWDT`).
- **Automatic shadow self-healing (`hatch_control.py`):** `set_dynamic_light()` and `set_solid_light()` now send `'series': None` to delete any leftover `desired.current.color.series` key while preserving first-frame RGBW for dynamic effects. `action()` automatically clears any detected stale `series` key (atomically on `off`, or immediately before other commands).
- **Accurate shadow inspector (`hatch_control.py`, `control.py`, added in `0.4.18` and refined in `0.4.19`):** Added read-only `GET /api/hatch/shadow` with JSON-safe `datetime` serialization, deep-merged shadow update tracking (`_merge_shadow_doc` honoring `None` key deletions), and per-device `stale_series` status.

## 0.1.3 (2026-12-06) — Viper Instant Pot Private Network Add-on
- **Self-recovery fix (`ha_addons/viper_instantpot_network/network.sh`):** Updated `cleanup()` to check whether the `viper-instantpot-private` NetworkManager profile still exists before running `nmcli connection delete` (and re-verify absence fail-closed afterward). Previously, if NetworkManager dropped the AP profile first, `cleanup()` failed and left `/share/viper-instantpot-network-owner` behind, causing `local_viper_instantpot_watchdog` to permanently stop the app during `launch.sh`'s 30-second retry sleep.

## 0.4.17 (2026-12-06) — Hatch Sleep Upgrade & Home Assistant Integration
- **Real Hatch shadow confirmation (`hatch_control.py`):** Registered `CallbacksMixin` update listeners + `threading.Condition` so `action()` waits up to 4 seconds for AWS IoT reported state confirmation or shadow rejection, returning `confirmed: true` with plain-English confirmation and updated `device` snapshot (or an immediate rejection error).
- **Readable state & lightweight HA summary (`hatch_control.py`, `control.py`):** Added `charging_label`, `sound_name`, `current_playing`, `favorite_name`, `default_favorite`, `battery_low`, `last_reported_at`, and `GET /api/hatch/summary` (~500 B).
- **New Hatch actions & safety net (`hatch_control.py`):** Added `toggle_routine` (one-click schedule enable/disable), `reconnect` (force fresh AWS IoT session), `'default'` device/favorite targeting, and wired `backup_routines()` before routine writes.
- **Hatch Web UI (`web_ui.py`):** Auto-loads status on page open, updates device summary/settings/inputs in place without losing screen-reader focus, disables in-flight buttons, defaults custom color to `#ffffff` when off, pre-selects active sound, and adds `Volume -5%` / `Volume +5%`, `Reconnect Hatch`, and per-routine `Enable` / `Disable` buttons.
- **Home Assistant Hatch package (`viper_hatch_package.yaml` -> `/homeassistant/packages/viper_hatch_controls.yaml`):** Exposes `sensor.viper_hatch_state`, battery/charging/sound/volume sensors, low-battery binary sensor, power/nightlight/toddler-lock switches, and `automation.viper_hatch_low_battery_alert` (4-hour cooldown).

## 0.4.16 (2026-12-06) — Viper Core Add-on
- **Repo/Green sync:** Reconciled Dec 1 Home Assistant Green edits (`hatch_control.py`, `instantpot_bridge.py`, `web_ui.py`, `health_server.py`, `viper_core_package.yaml`) into `C:\viper_publish_work\ha_addons\viper_core` while preserving `MAX_REQUEST_BYTES` request-size protection, and removed dead root `/local_apps/local/viper_core/control.py`.
- **Hatch reliability & diagnostics:**
  - Moved `resumed()` shadow refresh off `awscrt`'s native MQTT callback thread with retries and automatic full-reconnect fallback if `document_version` fails to recover.
  - Subscribed to AWS IoT `update_shadow_rejected`, logged credential-safe connect/reconnect/interrupt/resume/command events, and exposed `document_version` + `last_shadow_rejection` in `/api/hatch/status`.
  - Updated Hatch web UI JS to use `viperBasePath()` and rebuild `<option>` elements cleanly during sound search.
- **ElevenLabs / TTS fix:** Short-circuited `_speak()` when 0 speakers are enabled and `_speak_with_ai_tts()` when no HA/Sonos speakers are enabled (preventing wasted ElevenLabs calls when speakers are off or Alexa-only), and immediately deleted unused TTS files when playback fails.
- **Polling payload & concurrency:**
  - Omitted ~386 KB `cinderella_messages` from `/api/control/state` and `/health` (reducing 10-second HA polling payload by >95%); added `/api/control/cinderella-messages` and kept `/?page=vacuum-messages` intact.
  - Made `/ready` a lightweight endpoint for Supervisor Watchdog without running `build_status_snapshot()`.
  - Added `threading.RLock()` around `ControlState` reads, mutations, and atomic saves.
- **Config, Watchdog, logs, and accessibility:**
  - Aligned `__version__` and `config.yaml` at `0.4.16`, added `watchdog: "http://[HOST]:[PORT:8099]/ready"`, marked `fallback_ha_token` as `password?`, pinned `google-genai==3.7.0` in `Dockerfile`.
  - Downgraded steady-state 60s HA API heartbeats from `INFO` to `DEBUG` (logging at `INFO` on startup and state changes).
  - Updated `web_ui.py` to use a single `<h1>` per page (`<header>` uses `.site-title`) and contextual table region `aria-label`s derived from section headings.
  - Disabled redundant legacy `automation.viper_core_ring_doorbell_router` in Home Assistant.
