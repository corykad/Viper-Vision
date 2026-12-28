# Architecture Overview

## GPT Live Video
- Viper's manual live console can start a bounded GPT-Live 1.2 session through an isolated Python worker using aiortc 1.18. The worker bridges native Ring video frames to OpenAI WebRTC and sends generated PCM and transcript events to the existing console/speaker relay. The main process also uses aiortc 1.18 as of Viper 0.4.24; the worker retains a separate install. Credentials travel over subprocess stdin; Ring microphone audio is not forwarded. See `HANDOFF.md` for verification and limitations.

See [docs/architecture.md](docs/architecture.md) for the legacy Windows Viper architecture and [docs/ha-green-viper-core.md](docs/ha-green-viper-core.md) / [docs/hatch-sleep.md](docs/hatch-sleep.md) / [docs/instantpot-local-research.md](docs/instantpot-local-research.md) for subsystem details.

## Viper Core Home Assistant Add-on (`ha_addons/viper_core`)
- **Runtime:** Python 3.13 container (`local_viper_core`, Ingress + port `8099`), started via `python3 -m viper_core`.
- **Core modules:**
  - `viper_core/__main__.py` — Main lifecycle loop, HA health/dependency checks, HTTP server thread, signal shutdown.
  - `viper_core/health_server.py` — `ThreadingHTTPServer` serving Ingress/direct HTML UI (`/`), `/health`, lightweight `/ready` (Supervisor Watchdog target), `/api/*`, `/ui/*`, `/event/*`, and speaker media (`/tts/*`, `/tts-stream/*`, `/chimes/*`, `/live-audio/*`).
  - `viper_core/control.py` — Thread-safe (`RLock`) atomic JSON `ControlState` (`/data/control_state.json`) and `ControlApi` (`/api/control/state` excludes `cinderella_messages`; `/api/control/cinderella-messages` serves the full table on demand).
  - `viper_core/events.py` & `viper_core/tts.py` — Doorbell, fridge, ice maker, HVAC, and Cinderella vacuum event routing plus ElevenLabs/Gemini/OpenAI/HA TTS synthesis and streaming.
  - `viper_core/hatch_control.py` — Persistent AWS IoT MQTT shadow connection (`hatch-rest-api==1.37.0`) with off-callback resume recovery, shadow-rejection subscription, and routine/catalog management.
  - `viper_core/instantpot_bridge.py` — Ingress-gated client to the local Instant Pot bridge over `172.30.32.1:18443`.
  - `viper_core/web_ui.py` — Server-rendered accessible HTML UI with Ingress-safe `viperBasePath()` JS.
