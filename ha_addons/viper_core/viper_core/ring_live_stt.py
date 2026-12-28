"""Gemini Live transcription for a manually started Ring conversation."""
import asyncio
import base64
import json
from urllib.parse import quote

import websockets


class LiveTranscriber:
    def __init__(self, api_key):
        if not api_key:
            raise ValueError("Gemini API key is required for live transcription.")
        self.api_key = api_key
        self.socket = None
        self.reader = None
        self.pending = bytearray()
        self.partial = ""
        self.finals = []
        self.changed = asyncio.Event()
        self.error = None

    async def open(self):
        url = ("wss://generativelanguage.googleapis.com/ws/"
               "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
               f"?key={quote(self.api_key, safe='')}")
        self.socket = await websockets.connect(url, open_timeout=10, close_timeout=2,
                                               max_size=2 * 1024 * 1024)
        await self.socket.send(json.dumps({"setup": {
            "model": "models/gemini-3.5-transcribe-live",
            "generationConfig": {"responseModalities": ["TEXT"]},
            "inputAudioTranscription": {"languageCodes": ["en-US"],
                                        "customVocabulary": ["Kadlik", "Cory", "Daisy", "UPS"]},
        }}))
        setup = json.loads(await asyncio.wait_for(self.socket.recv(), 10))
        if "setupComplete" not in setup:
            raise RuntimeError("Gemini Live transcription setup failed.")
        self.reader = asyncio.create_task(self._receive())

    async def _receive(self):
        try:
            while True:
                message = json.loads(await self.socket.recv())
                content = message.get("serverContent") or {}
                partial = (content.get("interimInputTranscription") or {}).get("text") or ""
                final = (content.get("inputTranscription") or {}).get("text") or ""
                if partial.strip():
                    self.partial = partial.strip()
                    self.changed.set()
                if final.strip():
                    self.finals.append(final.strip())
                    self.changed.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = type(exc).__name__
            self.changed.set()

    async def feed(self, pcm):
        if self.error:
            raise RuntimeError("Gemini Live transcription disconnected.")
        self.pending.extend(pcm)
        while len(self.pending) >= 3200:
            chunk = bytes(self.pending[:3200])
            del self.pending[:3200]
            await self.socket.send(json.dumps({"realtimeInput": {"audio": {
                "data": base64.b64encode(chunk).decode("ascii"), "mimeType": "audio/pcm;rate=16000"}}}))

    async def finish_turn(self):
        if self.pending:
            chunk = bytes(self.pending)
            self.pending.clear()
            await self.socket.send(json.dumps({"realtimeInput": {"audio": {
                "data": base64.b64encode(chunk).decode("ascii"), "mimeType": "audio/pcm;rate=16000"}}}))
        await self.socket.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
        await asyncio.sleep(.2)
        for _ in range(10):
            if self.error:
                raise RuntimeError("Gemini Live transcription disconnected.")
            if self.finals:
                break
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), .12)
            except TimeoutError:
                pass
        transcript = " ".join(self.finals).strip() or self.partial.strip()
        self.partial = ""
        self.finals.clear()
        return transcript[:500]

    async def close(self):
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.socket:
            await self.socket.close()
