"""Stream Cory's ElevenLabs v4 PCM into a Ring WebRTC audio track."""
import base64
import json
import re

import websockets

from .tts import _elevenlabs_emotional_text


async def pcm_chunks(message, settings):
    api_key = str(settings.get("elevenlabs_api_key") or "").strip()
    voice_id = str(settings.get("elevenlabs_tts_voice_id") or "").strip()
    if not api_key or not re.fullmatch(r"[A-Za-z0-9]{10,64}", voice_id):
        raise ValueError("ElevenLabs key or Cory voice is not configured.")
    spoken = (_elevenlabs_emotional_text(message, "doorbell")
              if settings.get("elevenlabs_emotion_enabled", True) else message)
    url = ("wss://api.elevenlabs.io/v1/text-to-dialogue/stream-input"
           "?model_id=eleven_v4&output_format=pcm_24000")
    async with websockets.connect(url, additional_headers={"xi-api-key": api_key},
                                  open_timeout=10, close_timeout=2,
                                  max_size=4 * 1024 * 1024) as socket:
        await socket.send(json.dumps({"voices": [voice_id]}))
        await socket.send(json.dumps({"inputs": [{"text": spoken, "voice_id": voice_id,
                                                  "new_turn": True}]}))
        await socket.send(json.dumps({"close_socket": True}))
        while True:
            message = json.loads(await socket.recv())
            if message.get("error"):
                raise RuntimeError("ElevenLabs v4 dialogue stream failed.")
            if message.get("audio"):
                yield base64.b64decode(message["audio"])
            if message.get("is_final"):
                break
