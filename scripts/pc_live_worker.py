"""High-quality desktop WebRTC offload worker for Viper Core OpenAI GPT Live.

Runs on Cory's Windows PC (i9-10900) over LAN/Tailscale so GPT Live gets full
1080p / 15 FPS Ring video instead of the Home Assistant Green's 640p / 5 FPS cap.
If this PC is off or unreachable, Viper Core automatically falls back to the Green.
"""
import asyncio
import hmac
import json
import logging
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

import websockets
import aioice.ice

REPO_ADDON = Path(r"C:\viper_publish_work\ha_addons\viper_core")
if str(REPO_ADDON) not in sys.path:
    sys.path.insert(0, str(REPO_ADDON))

from viper_core import openai_live  # noqa: E402

# Prevent aioice STUN timeouts on dead Windows APIPA (169.254.*), VirtualBox (192.168.56.*),
# and Tailscale (100.*) adapters, which otherwise add ~4.6s to Ring WebRTC startup.
_ORIG_GET_HOST_ADDRESSES = aioice.ice.get_host_addresses


def _fast_host_addresses(use_ipv4=True, use_ipv6=True):
    addrs = _ORIG_GET_HOST_ADDRESSES(use_ipv4=use_ipv4, use_ipv6=use_ipv6)
    filtered = [
        a for a in addrs
        if not a.startswith(("169.254.", "192.168.56.", "100.", "fe80:"))
    ]
    return filtered or addrs


aioice.ice.get_host_addresses = _fast_host_addresses

LOGGER = logging.getLogger("viper_pc_worker")
CONFIG_PATH = Path(r"C:\ProgramData\ViperWorker\config.json")


def _load_config():
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    return {
        "host": str(data.get("host") or "0.0.0.0"),
        "port": int(data.get("port") or 8767),
        "auth_token": str(data.get("auth_token") or "").strip(),
        "ha_url": str(data.get("ha_url") or "ws://192.168.4.36:8123/api/websocket").strip(),
        "ha_token": str(data.get("ha_token") or "").strip(),
        "video_fps": float(data.get("video_fps") or 10.0),
        "video_max_width": int(data.get("video_max_width") or 1920),
        "enhance_video": bool(data.get("enhance_video", True)),
    }


async def handle_client(websocket):
    cfg = _load_config()
    auth_header = ""
    if hasattr(websocket, "request") and websocket.request is not None:
        auth_header = str(websocket.request.headers.get("Authorization") or "")
    expected = f"Bearer {cfg['auth_token']}"
    if not cfg["auth_token"] or not hmac.compare_digest(auth_header, expected):
        await websocket.close(code=4001, reason="Unauthorized")
        return

    try:
        raw = await asyncio.wait_for(websocket.recv(), timeout=5)
        request = json.loads(raw)
    except Exception:
        await websocket.close(code=4002, reason="Invalid request")
        return

    loop = asyncio.get_running_loop()
    outgoing = asyncio.Queue()
    commands = queue.Queue()

    def emit(payload):
        loop.call_soon_threadsafe(outgoing.put_nowait, payload)

    class EventQueue:
        def put(self, event):
            emit({"type": "event", "event": event})

    class LiveProxy:
        @staticmethod
        def _record_remote_session(session_id):
            emit({"type": "remote_session", "session_id": session_id})

        @staticmethod
        def _update_live_session(_session_id, **changes):
            emit({"type": "state", "state": changes})

        @staticmethod
        def _event(kind, message):
            return {"event": kind, "message": message}

    async def sender():
        while True:
            item = await outgoing.get()
            if item is None:
                return
            try:
                await websocket.send(json.dumps(item, separators=(",", ":")))
            except Exception:
                commands.put({"command": "stop", "reason": "client_disconnected"})
                return

    async def receiver():
        try:
            async for msg in websocket:
                try:
                    cmd = json.loads(msg)
                except ValueError:
                    continue
                if isinstance(cmd, dict) and cmd.get("command") in ("stop", "describe_now"):
                    commands.put(cmd)
        except Exception:
            pass
        finally:
            commands.put({"command": "stop", "reason": "client_disconnected"})

    door = request["door"]
    config = SimpleNamespace(
        openai_api_key=request["openai_key"],
        **{
            f"{door}_door_video_source": "ring_native",
            f"{door}_door_camera_entity": request["camera"],
        },
    )
    ha = SimpleNamespace(
        token=cfg["ha_token"],
        available=lambda: bool(cfg["ha_token"]),
        websocket_url=lambda: cfg["ha_url"],
    )

    send_task = asyncio.create_task(sender())
    recv_task = asyncio.create_task(receiver())
    LOGGER.info(
        "Starting PC offload GPT Live session %s (door=%s, %ss, %sfps/%spx).",
        request.get("session_id"), door, request.get("seconds"), cfg["video_fps"], cfg["video_max_width"],
    )
    try:
        emit({"type": "state", "state": {"last_stage": f"worker=pc ({cfg['video_max_width']}px/{int(cfg['video_fps'])}fps)"}})
        await openai_live.run(
            config,
            ha,
            None,
            door,
            request["seconds"],
            False,
            False,
            request.get("force_confirmation", False),
            request["voice"],
            request["session_id"],
            EventQueue(),
            commands,
            LiveProxy,
            first_frame_timeout=request.get("first_frame_timeout"),
            max_session_seconds=request.get("max_session_seconds"),
            focus=request.get("focus") or "balanced",
            custom_prompt=request.get("custom_prompt") or "",
            early_stop_seconds=request.get("early_stop_seconds") or 0,
            video_fps=cfg["video_fps"],
            video_max_width=cfg["video_max_width"],
            enhance_video=cfg["enhance_video"],
        )
        await outgoing.put({"type": "finished"})
    except Exception as exc:
        LOGGER.warning("PC offload GPT Live session failed: %s", exc)
        await outgoing.put({"type": "error", "message": str(exc) or "PC live worker failed."})
    finally:
        recv_task.cancel()
        await outgoing.put(None)
        await asyncio.gather(send_task, recv_task, return_exceptions=True)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = _load_config()
    LOGGER.info("Viper PC Live Worker listening on ws://%s:%s (1080p / %sfps).", cfg["host"], cfg["port"], cfg["video_fps"])
    async with websockets.serve(handle_client, cfg["host"], cfg["port"], max_size=4_000_000):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
