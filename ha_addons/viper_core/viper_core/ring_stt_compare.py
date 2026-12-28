"""Manual, in-memory comparison of realtime Ring transcription providers."""
import asyncio
import base64
import io
import json
import time
import wave
from array import array
from urllib.parse import quote

import websockets


def speech_pcm(audio_wav):
    with wave.open(io.BytesIO(audio_wav), "rb") as source:
        if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, 16000):
            raise ValueError("Comparison requires 16 kHz mono PCM Ring audio.")
        pcm = source.readframes(source.getnframes())
    chunk_bytes = 3200
    voiced = []
    for offset in range(0, len(pcm), chunk_bytes):
        samples = array("h")
        samples.frombytes(pcm[offset:offset + chunk_bytes])
        if samples and max(abs(value) for value in samples) >= 550:
            voiced.append(offset)
    if not voiced:
        raise ValueError("No clear speech was detected for the comparison.")
    start = max(0, voiced[0] - 2 * chunk_bytes)
    end = min(len(pcm), voiced[-1] + 8 * chunk_bytes)
    return pcm[start:end].ljust((end - start) + 6 * chunk_bytes, b"\0")


async def compare(audio_wav, gemini_key, elevenlabs_key):
    if not gemini_key or not elevenlabs_key:
        raise ValueError("Both Gemini and ElevenLabs API keys are required.")
    pcm = speech_pcm(audio_wav)
    gemini_url = ("wss://generativelanguage.googleapis.com/ws/"
                  "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
                  f"?key={quote(gemini_key, safe='')}")
    scribe_url = ("wss://api.elevenlabs.io/v1/speech-to-text/realtime"
                  "?model_id=scribe_v2_realtime&audio_format=pcm_16000&commit_strategy=manual")
    opened_at = time.monotonic()
    async with websockets.connect(gemini_url, open_timeout=10, max_size=2 * 1024 * 1024) as gemini, \
               websockets.connect(scribe_url, additional_headers={"xi-api-key": elevenlabs_key},
                                  open_timeout=10, max_size=2 * 1024 * 1024) as scribe:
        _, scribe_setup_raw = await asyncio.gather(
            gemini.send(json.dumps({"setup": {
                "model": "models/gemini-3.5-transcribe-live",
                "generationConfig": {"responseModalities": ["TEXT"]},
                "inputAudioTranscription": {"languageCodes": ["en-US"]},
            }})),
            scribe.recv(),
        )
        scribe_setup = json.loads(scribe_setup_raw)
        if scribe_setup.get("message_type") != "session_started":
            raise RuntimeError("ElevenLabs realtime transcription setup failed.")
        setup = json.loads(await asyncio.wait_for(gemini.recv(), 10))
        if "setupComplete" not in setup:
            raise RuntimeError("Gemini Live transcription setup failed.")
        connection_seconds = round(time.monotonic() - opened_at, 2)
        started = time.monotonic()
        metrics = {name: {"first_partial_seconds": None, "first_phrase_seconds": None,
                          "first_final_seconds": None, "final_seconds": None,
                          "transcript": ""}
                   for name in ("gemini", "elevenlabs")}

        def observe_partial(provider, text):
            if not text.strip():
                return
            result = metrics[provider]
            elapsed = round(time.monotonic() - started, 2)
            if result["first_partial_seconds"] is None:
                result["first_partial_seconds"] = elapsed
            if result["first_phrase_seconds"] is None and len(text.split()) >= 4:
                result["first_phrase_seconds"] = elapsed

        def observe_final(provider, text):
            if not text.strip():
                return
            result = metrics[provider]
            elapsed = round(time.monotonic() - started, 2)
            if result["first_final_seconds"] is None:
                result["first_final_seconds"] = elapsed
            result["final_seconds"] = elapsed
            result["transcript"] = (result["transcript"] + " " + text).strip()

        async def receive_gemini():
            while True:
                message = json.loads(await gemini.recv())
                content = message.get("serverContent") or {}
                partial = (content.get("interimInputTranscription") or {}).get("text") or ""
                final = (content.get("inputTranscription") or {}).get("text") or ""
                observe_partial("gemini", partial)
                observe_final("gemini", final)

        async def receive_scribe():
            while True:
                message = json.loads(await scribe.recv())
                kind = message.get("message_type")
                if kind == "partial_transcript":
                    observe_partial("elevenlabs", str(message.get("text") or ""))
                elif kind == "committed_transcript":
                    observe_final("elevenlabs", str(message.get("text") or ""))
                elif kind and (kind.endswith("error") or kind in {"rate_limited", "quota_exceeded"}):
                    raise RuntimeError("ElevenLabs realtime transcription rejected the request.")

        async def send_chunks(socket, provider):
            chunks = [pcm[offset:offset + 3200] for offset in range(0, len(pcm), 3200)]
            for index, chunk in enumerate(chunks):
                await asyncio.sleep(max(0, started + index * .1 - time.monotonic()))
                encoded = base64.b64encode(chunk).decode("ascii")
                if provider == "gemini":
                    payload = {"realtimeInput": {"audio": {"data": encoded, "mimeType": "audio/pcm;rate=16000"}}}
                else:
                    payload = {"message_type": "input_audio_chunk", "audio_base_64": encoded,
                               "commit": index == len(chunks) - 1}
                await socket.send(json.dumps(payload))
            if provider == "gemini":
                await socket.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))

        readers = [asyncio.create_task(receive_gemini()), asyncio.create_task(receive_scribe())]
        try:
            await asyncio.gather(send_chunks(gemini, "gemini"), send_chunks(scribe, "elevenlabs"))
            for _ in range(80):
                if all(result["final_seconds"] is not None for result in metrics.values()):
                    break
                if any(task.done() for task in readers):
                    for task in readers:
                        if task.done():
                            task.result()
                await asyncio.sleep(.1)
        finally:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
        return {"audio_seconds": round(len(pcm) / 32000, 2),
                "preconnect_total_seconds": connection_seconds, "providers": metrics}
