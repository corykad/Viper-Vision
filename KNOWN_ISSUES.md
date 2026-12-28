# Known Issues & Limitations

- **Updated ElevenLabs Ring agent:** Simulated two-way audio and real camera video passed with aiortc 1.18/PyAV 19.1, but a physical visitor conversation has not yet been verified. Temporary Windows test dependencies remain at `%TEMP%/viper-aiortc-118-verification`; removal was blocked by execution policy.

- **GPT Live doorbell test:** Manual narration does not forward Ring microphone audio and is not a two-way doorbell agent. Speaker playback and screen-reader interaction have not yet been manually verified. Both tested models described the back-door view as blurry; front-door capture failed and battery reported 3%. Model reports do not establish the physical cause. Earlier failed OpenAI test sessions before sideband cleanup did not have confirmed finalization.

- **LocalThings ice dispense detection:** Viper's legacy ice auto-off, usage counting, and refill automations are disabled because the available switch is labeled ice-maker enabled, not a confirmed dispense event. Owner reports dispensing may cause the maker to turn on; verify a physical dispense from an off state before remapping. Manual on/off targets the LocalThings switch but physical command and door chimes still require owner verification.

- **Hatch routines:** The requested silent morning schedule has been verified in saved Hatch records but not at its actual scheduled time. The rename-only operation is covered by mocked tests and still needs a real user-initiated rename and screen-reader check. Hatch can assign new routine and step IDs when an existing routine is edited.

- **Instant Pot offline reporting:** Viper reports the bridge as unavailable even when the authenticated bridge responds but the cooker does not return a usable status. This does not distinguish an unplugged cooker from other communication errors. Physical reconnect and actual watchdog-triggered recovery remain to be verified.

- **Direct port `8099` is unauthenticated by design (owner decision):** Required for LAN Sonos/Cast speakers and any direct tools; only Instant Pot action endpoints enforce Supervisor ingress IP (`172.30.32.2`). Keep port `8099` off the public internet.
- **Historical package backup files:** `/homeassistant/packages/` contains ~14 historical `.bak` / `.viper-before-*` / `.disabled-*` backup files. Safe to clean up when desired. (The 7 orphaned `unavailable` legacy Viper automation entities were removed via HA WebSocket API on 2026-12-06.)
- **Instant Pot experimental watchdog (`local_viper_instantpot_watchdog`):** Logs show an `nmcli` (1.52.1) vs NetworkManager (1.50.2) version-mismatch warning on HA OS 18.4 during AP recovery.
- **Hatch Rest+ 2nd Gen on battery:** When unplugged (`charging: 0`), battery/Wi-Fi sleep on the physical device can still delay cloud shadow updates independent of Viper Core.
- **Windows loopback test flake:** `tests/test_instantpot_web.py::test_direct_port_cannot_send_cooker_commands` can occasionally hit Windows `WinError 10053` when `HealthServer` returns `403` before reading the request body; passes cleanly on re-run.
- **Uncommitted local workspace changes:** `C:\viper_publish_work` contains many pre-existing uncommitted user edits across legacy Windows Viper and `ha_addons/viper_core`; no Git commits were created automatically in this session.
