# Agent Instructions (Viper / Viper Core)

- **Repository root:** `C:\viper_publish_work`
- **Live Home Assistant Green add-on:** `/local_apps/local/viper_core` on `homeassistant.local` (`192.168.4.36`), SSH `root@homeassistant.local` (port 22, `core-ssh`), HA REST API on port 8123 using `$env:HA_TOKEN`.
- **Source of truth:** Keep `ha_addons/viper_core` in sync with `/local_apps/local/viper_core` on the Green before editing or deploying so neither copy drifts.
- **Safety & security:**
  - Never print, commit, or log credentials (`HA_TOKEN`, Hatch email/password, ElevenLabs/Gemini/OpenAI/Pushover keys, RTSP URLs, Instant Pot bridge tokens).
  - Never add authentication to port `8099` without explicit owner approval (speakers and direct tools rely on local access; Instant Pot action routes stay restricted to Supervisor ingress `172.30.32.2`).
  - Never hand-edit `/homeassistant/.storage/*` while Home Assistant is running.
- **Accessibility:** The owner is a blind developer using JAWS, NVDA, and VoiceOver. Preserve complete keyboard access, single-`<h1>` / ordered heading hierarchy, contextual table region labels, `aria-live` status updates, `viperBasePath()` URL resolution, and automated accessibility checks.
- **Verification:** Run relevant `pytest` suites before deploying, then rebuild/update `local_viper_core` on the Green and verify `/ready`, `/health`, `/api/control/state`, `/api/hatch/status`, and container logs.
