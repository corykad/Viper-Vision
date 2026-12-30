"""Receive current Ring video through HA's camera WebRTC signaling API."""
import asyncio
import base64
import io
import json
import logging
import math
import re
import time
import wave
from array import array
from contextlib import asynccontextmanager, suppress
from fractions import Fraction

import websockets


class CameraError(RuntimeError):
    pass


def _meaningful_agent_transcript(transcript):
    return any(character.isalnum() for character in str(transcript or ""))


def _visitor_is_ending_conversation(transcript):
    clauses = re.split(r"[.!?;]+", str(transcript or "").lower().replace("\u2019", "'"))
    last_clause = next((clause for clause in reversed(clauses) if clause.strip()), "")
    words = re.sub(r"[^a-z0-9' ]", " ", last_clause)
    words = " ".join(words.split())
    return bool(re.fullmatch(
        r"(?:(?:ok|okay|well|thanks|thank you|no|nope) )*"
        r"(?:goodbye|good bye|bye(?: bye)?|see you(?: later)?|take care|"
        r"have a (?:good|nice|great) (?:day|night)|that's all|that is all|"
        r"that's everything|nothing else|i'm all set|i am all set|"
        r"i(?:'ve| have) got to go|i have to go|gotta go|i'm done|i am done)"
        r"(?: (?:thanks|thank you))?",
        words))


def _agent_idle_reason(listening, listen_since, last_voice_at, turns, now):
    if not listening or listen_since is None:
        return None
    quiet_from = last_voice_at or listen_since
    quiet_limit = 18 if last_voice_at else 15
    if now - quiet_from >= quiet_limit:
        return "visitor_left" if turns else "no_visitor_reply"
    return None


def _agent_no_visitor_timeout(greeting_at, last_voice_at, turns, now):
    if greeting_at is None or turns:
        return False
    elapsed = now - greeting_at
    return elapsed >= 30 or (elapsed >= 15 and
                             (last_voice_at is None or now - last_voice_at >= 2))


def _agent_limit_reason(stop_event, started, now):
    if stop_event is not None and stop_event.is_set():
        return "stopped_by_user"
    if now - started >= 170:
        return "duration_limit"
    return None


async def _wait_for_agent_talkback(audio_ready, connection_ready, settle_seconds=3.0):
    await asyncio.wait_for(audio_ready.wait(), 25)
    try:
        await asyncio.wait_for(connection_ready.wait(), 10)
    except TimeoutError:
        raise CameraError("Ring talkback did not connect.") from None
    await asyncio.sleep(settle_seconds)


LOGGER = logging.getLogger(__name__)


@asynccontextmanager
async def connection(url, token):
    async with websockets.connect(url, open_timeout=10, close_timeout=2, max_size=4 * 1024 * 1024) as socket:
        greeting = json.loads(await asyncio.wait_for(socket.recv(), 10))
        if greeting.get("type") != "auth_required":
            raise CameraError("Unexpected Home Assistant authentication response.")
        await socket.send(json.dumps({"type": "auth", "access_token": token}))
        auth = json.loads(await asyncio.wait_for(socket.recv(), 10))
        if auth.get("type") != "auth_ok":
            raise CameraError("Home Assistant authentication failed.")
        yield socket


async def request(socket, request_id, command):
    await socket.send(json.dumps({"id": request_id, **command}))
    response = json.loads(await asyncio.wait_for(socket.recv(), 10))
    if response.get("id") != request_id or not response.get("success"):
        code = (response.get("error") or {}).get("code", "request_failed")
        raise CameraError(f"Home Assistant request failed ({code}).")
    return response.get("result")


async def inventory(url, token):
    async with connection(url, token) as socket:
        registry = await request(socket, 1, {"type": "config/entity_registry/list"})
        states = await request(socket, 2, {"type": "get_states"})
    ring_ids = {item["entity_id"] for item in registry if item.get("platform") == "ring" and not item.get("disabled_by")}
    return [{"entity_id": item["entity_id"], "state": item.get("state"),
             "name": (item.get("attributes") or {}).get("friendly_name", item["entity_id"])}
            for item in states if item["entity_id"] in ring_ids and item["entity_id"].startswith(("camera.", "event."))]


async def capture(url, token, entity_id, timeout=40, frame_limit=2, stop_event=None):
    if not entity_id.startswith("camera."):
        raise CameraError("Choose a camera entity.")
    if frame_limit not in (1, 2):
        raise CameraError("Choose one or two camera frames.")
    progress = {"stage": "authentication", "connection": "new"}
    try:
        async with asyncio.timeout(timeout):
            try:
                async with asyncio.timeout(min(timeout, 18)):
                    return await _capture(url, token, entity_id, progress, frame_limit=frame_limit,
                                          stop_event=stop_event)
            except TimeoutError:
                if timeout <= 18 or progress["stage"] != "video frames" or progress.get("decoded", 0):
                    raise
                LOGGER.warning("Ring live video produced no frames; retrying with a fresh session.")
                progress = {"stage": "authentication", "connection": "new"}
                return await _capture(url, token, entity_id, progress, frame_limit=frame_limit,
                                      stop_event=stop_event)
    except TimeoutError:
        raise CameraError(f"Timed out waiting for live video (stage: {progress['stage']}, connection: {progress['connection']}, ICE: {progress.get('ice', 'unknown')}, decoded: {progress.get('decoded', 0)}, packets: {progress.get('packets', {})}).") from None


async def stream(url, token, entity_id, seconds, on_frame, fps=1):
    """Deliver fresh JPEGs during one live WebRTC session."""
    if not entity_id.startswith("camera."):
        raise CameraError("Choose a camera entity.")
    seconds = max(1, min(120, int(seconds)))
    fps = max(0.2, min(4, float(fps)))
    progress = {"stage": "authentication", "connection": "new"}
    try:
        async with asyncio.timeout(seconds + 40):
            return await _capture(url, token, entity_id, progress, duration=seconds, on_frame=on_frame, fps=fps)
    except TimeoutError:
        raise CameraError(f"Timed out waiting for live video (stage: {progress['stage']}, decoded: {progress.get('decoded', 0)}).") from None


async def stream_video_track(url, token, entity_id, seconds, on_video, stop_event=None, on_audio=None):
    """Deliver decoded video frames (and optional audio frames) over one Ring session."""
    if not entity_id.startswith("camera."):
        raise CameraError("Choose a camera entity.")
    seconds = max(1, min(120, int(seconds)))
    progress = {"stage": "authentication", "connection": "new"}
    try:
        async with asyncio.timeout(seconds + 40):
            return await _capture(url, token, entity_id, progress, duration=seconds,
                                  on_video_frame=on_video, on_audio_frame=on_audio, stop_event=stop_event)
    except TimeoutError:
        raise CameraError(f"Timed out waiting for live video (stage: {progress['stage']}, decoded: {progress.get('decoded', 0)}).") from None


async def talk_probe(url, token, entity_id, audio_path, seconds=10):
    """Manually test audio in both directions without storing visitor audio."""
    if not entity_id.startswith("camera."):
        raise CameraError("Choose a camera entity.")
    progress = {"stage": "authentication", "connection": "new"}

    async def discard_frame(_frame):
        pass

    try:
        async with asyncio.timeout(seconds + 25):
            return await _capture(url, token, entity_id, progress, duration=seconds,
                                  on_frame=discard_frame, talk_audio_path=audio_path)
    except TimeoutError:
        raise CameraError(f"Timed out testing Ring talkback (stage: {progress['stage']}, connection: {progress['connection']}).") from None


async def listen(url, token, entity_id, seconds=8):
    """Capture a short doorbell-audio turn in memory for a manual agent test."""
    if not entity_id.startswith("camera."):
        raise CameraError("Choose a camera entity.")
    seconds = max(4, min(12, int(seconds)))
    progress = {"stage": "authentication", "connection": "new"}

    async def discard_frame(_frame):
        pass

    try:
        async with asyncio.timeout(seconds + 25):
            return await _capture(url, token, entity_id, progress, duration=seconds,
                                  on_frame=discard_frame, collect_audio=True)
    except TimeoutError:
        raise CameraError(f"Timed out listening to Ring (stage: {progress['stage']}, connection: {progress['connection']}).") from None


async def converse(url, token, entity_id, on_turn, *, max_turns=3,
                   live_stt_key="", voice_settings=None):
    """Run a bounded manual conversation over one Ring WebRTC connection."""
    if not entity_id.startswith("camera."):
        raise CameraError("Choose a camera entity.")
    progress = {"stage": "authentication", "connection": "new"}
    try:
        async with asyncio.timeout(120):
            return await _capture(url, token, entity_id, progress, conversation=on_turn,
                                  max_turns=max(1, min(5, int(max_turns))),
                                  live_stt_key=live_stt_key, voice_settings=voice_settings)
    except TimeoutError:
        raise CameraError(f"Ring conversation timed out (stage: {progress['stage']}, connection: {progress['connection']}).") from None


async def converse_eleven(url, token, entity_id, signed_agent_url, *, max_turns=3,
                          vision_key="", vision_model="gemini-4-hydrogen", stop_event=None,
                          visual_context_provider=None):
    """Bridge Ring audio to one private ElevenAgents session."""
    if not entity_id.startswith("camera."):
        raise CameraError("Choose a camera entity.")
    progress = {"stage": "authentication", "connection": "new"}
    try:
        async with asyncio.timeout(190):
            return await _capture(url, token, entity_id, progress,
                                  eleven_agent_url=signed_agent_url,
                                  stop_event=stop_event,
                                  visual_context_provider=visual_context_provider,
                                  vision_key=vision_key, vision_model=vision_model,
                                  max_turns=max(1, min(12, int(max_turns))))
    except TimeoutError:
        raise CameraError(f"Ring ElevenAgents test timed out (stage: {progress['stage']}).") from None


async def _capture(url, token, entity_id, progress, duration=None, on_frame=None, fps=1, frame_limit=2,
                   talk_audio_path=None, collect_audio=False, conversation=None, max_turns=3,
                   live_stt_key="", voice_settings=None, eleven_agent_url="",
                   vision_key="", vision_model="gemini-4-hydrogen", stop_event=None,
                   visual_context_provider=None, on_video_frame=None, on_audio_frame=None):
    from aiortc import RTCBundlePolicy, RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
    from aiortc.sdp import SessionDescription, candidate_from_sdp, candidate_to_sdp
    if talk_audio_path:
        from aiortc.contrib.media import MediaPlayer
    if collect_audio or conversation or eleven_agent_url:
        from av.audio.resampler import AudioResampler
    if conversation or eleven_agent_url:
        from aiortc import MediaStreamTrack
        import av
        from . import ring_live_stt, ring_voice_stream, tts

        class OutgoingAudio(MediaStreamTrack):
            kind = "audio"

            def __init__(self):
                super().__init__()
                self.queue = asyncio.Queue()
                self.sent = 0
                self.queued = 0
                self.changed = asyncio.Event()
                self.started = None
                self.last_stream_chunks = 0

            async def recv(self):
                if self.started is None:
                    self.started = time.monotonic()
                target = self.started + self.sent * .02
                await asyncio.sleep(max(0, target - time.monotonic()))
                pcm = self.queue.get_nowait() if not self.queue.empty() else bytes(1920)
                frame = av.AudioFrame(format="s16", layout="mono", samples=960)
                frame.sample_rate = 48000
                frame.pts = self.sent * 960
                frame.time_base = Fraction(1, 48000)
                frame.planes[0].update(pcm)
                self.sent += 1
                self.changed.set()
                return frame

            async def play(self, path):
                pcm = bytearray()
                resample = AudioResampler(format="s16", layout="mono", rate=48000)
                with av.open(str(path)) as source:
                    for frame in source.decode(audio=0):
                        for output in resample.resample(frame):
                            pcm.extend(bytes(output.planes[0])[:output.samples * 2])
                if not pcm:
                    raise CameraError("ElevenLabs returned no playable Ring audio.")
                for offset in range(0, len(pcm), 1920):
                    self.queue.put_nowait(bytes(pcm[offset:offset + 1920]).ljust(1920, b"\0"))
                target = self.sent + self.queue.qsize()
                while self.sent < target:
                    self.changed.clear()
                    await asyncio.wait_for(self.changed.wait(), 10)
                await asyncio.sleep(.35)

            async def play_stream(self, chunks):
                self.last_stream_chunks = 0
                started = time.monotonic()
                first_chunk_seconds = None
                resample = AudioResampler(format="s16", layout="mono", rate=48000)
                pending = bytearray()

                def queue_audio(pcm):
                    pending.extend(pcm)
                    while len(pending) >= 1920:
                        self.queue.put_nowait(bytes(pending[:1920]))
                        del pending[:1920]

                async for raw in chunks:
                    if not raw:
                        continue
                    if len(raw) % 2:
                        raise CameraError("ElevenLabs returned an incomplete PCM sample.")
                    if first_chunk_seconds is None:
                        first_chunk_seconds = round(time.monotonic() - started, 2)
                    self.last_stream_chunks += 1
                    frame = av.AudioFrame(format="s16", layout="mono", samples=len(raw) // 2)
                    frame.sample_rate = 24000
                    frame.planes[0].update(raw[:frame.samples * 2])
                    for output in resample.resample(frame):
                        queue_audio(bytes(output.planes[0])[:output.samples * 2])
                for output in resample.resample(None):
                    queue_audio(bytes(output.planes[0])[:output.samples * 2])
                if pending:
                    self.queue.put_nowait(bytes(pending).ljust(1920, b"\0"))
                if not self.last_stream_chunks:
                    raise CameraError("ElevenLabs streaming returned no Ring audio.")
                target = self.sent + self.queue.qsize()
                while self.sent < target:
                    self.changed.clear()
                    await asyncio.wait_for(self.changed.wait(), 10)
                await asyncio.sleep(.35)
                return {"voice_first_chunk_seconds": first_chunk_seconds,
                        "voice_playback_seconds": round(time.monotonic() - started, 2)}

        outgoing = OutgoingAudio()
        utterances = asyncio.Queue(maxsize=2)
        listening = False
        audio_ready = asyncio.Event()
        connection_ready = asyncio.Event()
        latest_image = None
        image_received_at = 0.0
        stt = None
        agent_input = asyncio.Queue(maxsize=32)
        agent_listening = False
        agent_voice_at = None
        agent_speech_active = False
        agent_listen_since = None
        agent_turns = []

    started = time.monotonic()
    tasks = []
    peer = None
    frames = []
    visual_frames = []
    delivered = 0
    received_audio_frames = 0
    outbound_audio_packets = 0
    audio_chunks = []
    audio_receive_error = ""
    resampler = AudioResampler(format="s16", layout="mono", rate=16000) if (collect_audio or conversation or eleven_agent_url) else None
    done = asyncio.get_running_loop().create_future()
    async with connection(url, token) as socket:
        config = await request(socket, 1, {"type": "camera/webrtc/get_client_config", "entity_id": entity_id})
        progress["stage"] = "local network candidates"
        servers = [RTCIceServer(urls=item["urls"], username=item.get("username"), credential=item.get("credential"))
                   for item in (config.get("configuration") or {}).get("iceServers", [])]
        peer = RTCPeerConnection(RTCConfiguration(iceServers=servers, bundlePolicy=RTCBundlePolicy.MAX_BUNDLE))
        try:
            if stop_event is not None and not eleven_agent_url:
                async def watch_capture_stop():
                    while not done.done():
                        if stop_event.is_set():
                            done.set_exception(CameraError("Ring capture yielded to a doorbell press."))
                            return
                        await asyncio.sleep(.1)

                tasks.append(asyncio.create_task(watch_capture_stop()))
            if eleven_agent_url:
                async def watch_agent_limits():
                    while not done.done():
                        reason = _agent_limit_reason(stop_event, started, time.monotonic())
                        if reason is None:
                            await asyncio.sleep(.1)
                            continue
                        progress["end_reason"] = reason
                        done.set_result(agent_turns)

                tasks.append(asyncio.create_task(watch_agent_limits()))
            if conversation or eleven_agent_url:
                peer.addTrack(outgoing)
            elif talk_audio_path:
                player = MediaPlayer(str(talk_audio_path), format="mp3")
                if player.audio is None:
                    raise CameraError("The test phrase did not contain an audio track.")
                peer.addTrack(player.audio)
            else:
                peer.addTransceiver("audio", direction="recvonly")
            peer.addTransceiver("video", direction="recvonly")
            if config.get("dataChannel"):
                peer.createDataChannel(config["dataChannel"])

            async def receive_video(track):
                nonlocal delivered, latest_image, image_received_at
                last_pts = None
                last_delivered = 0.0
                deadline_started = False
                try:
                    while not done.done():
                        frame = await track.recv()
                        progress["decoded"] = progress.get("decoded", 0) + 1
                        if last_pts is not None and frame.pts == last_pts:
                            continue
                        last_pts = frame.pts
                        if on_video_frame:
                            await on_video_frame(frame)
                            delivered += 1
                            if not deadline_started:
                                deadline_started = True
                                async def end_raw_video_after_duration():
                                    await asyncio.sleep(duration)
                                    if not done.done():
                                        done.set_result(None)
                                tasks.append(asyncio.create_task(end_raw_video_after_duration()))
                            continue
                        if conversation or eleven_agent_url:
                            now = time.monotonic()
                            if now - image_received_at >= 2:
                                image = frame.to_image()
                                image.thumbnail((768, 432))
                                output = io.BytesIO()
                                image.save(output, format="JPEG", quality=72)
                                latest_image = output.getvalue()
                                image_received_at = now
                                if eleven_agent_url:
                                    if not visual_frames or (len(visual_frames) < 3 and now - visual_frames[-1][0] >= 5):
                                        visual_frames.append((now, latest_image))
                                    elif len(visual_frames) == 3:
                                        visual_frames[-1] = (now, latest_image)
                            continue
                        now = time.monotonic()
                        if on_frame and last_delivered and now - last_delivered < 1 / fps:
                            continue
                        image = frame.to_image()
                        image.thumbnail((1280, 720))
                        output = io.BytesIO()
                        image.save(output, format="JPEG", quality=85)
                        item = {"jpeg": output.getvalue(), "width": frame.width, "height": frame.height,
                                "received_at": time.time(), "pts": frame.pts}
                        if on_frame:
                            last_delivered = now
                            await on_frame(item)
                            delivered += 1
                            if not deadline_started:
                                deadline_started = True
                                async def end_after_duration():
                                    await asyncio.sleep(duration)
                                    if not done.done():
                                        done.set_result(None)
                                tasks.append(asyncio.create_task(end_after_duration()))
                        else:
                            frames.append(item)
                            if frame_limit == 2 and len(frames) == 1:
                                async def finish_with_first_frame():
                                    await asyncio.sleep(3)
                                    if not done.done():
                                        done.set_result(None)
                                tasks.append(asyncio.create_task(finish_with_first_frame()))
                        if not on_frame and len(frames) >= frame_limit:
                            done.set_result(None)
                except Exception as exc:
                    if not done.done():
                        done.set_exception(exc if isinstance(exc, CameraError) else CameraError("The live video track ended before enough frames arrived."))

            @peer.on("track")
            def on_track(track):
                if track.kind == "video":
                    tasks.append(asyncio.create_task(receive_video(track)))
                elif track.kind == "audio" and (talk_audio_path or collect_audio or conversation or eleven_agent_url or on_audio_frame):
                    async def receive_audio():
                        nonlocal received_audio_frames, audio_receive_error, listening, stt
                        nonlocal agent_voice_at, agent_speech_active
                        turn = bytearray()
                        speech = False
                        quiet_since = None
                        turn_started = None
                        try:
                            while not done.done():
                                frame = await track.recv()
                                received_audio_frames += 1
                                audio_ready.set() if (conversation or eleven_agent_url) else None
                                if on_audio_frame:
                                    await on_audio_frame(frame)
                                elif collect_audio:
                                    for output in resampler.resample(frame):
                                        if sum(map(len, audio_chunks)) < 500_000:
                                            audio_chunks.append(bytes(output.planes[0])[: output.samples * 2])
                                elif eleven_agent_url:
                                    if not agent_listening:
                                        continue
                                    for output in resampler.resample(frame):
                                        chunk = bytes(output.planes[0])[:output.samples * 2]
                                        samples = array("h")
                                        samples.frombytes(chunk)
                                        rms = math.isqrt(sum(value * value for value in samples) // max(1, len(samples)))
                                        if rms >= 400:
                                            agent_voice_at = time.monotonic()
                                            agent_speech_active = True
                                        if agent_input.full():
                                            agent_input.get_nowait()
                                        agent_input.put_nowait(chunk)
                                elif conversation:
                                    if not listening:
                                        turn.clear()
                                        speech = False
                                        quiet_since = None
                                        continue
                                    for output in resampler.resample(frame):
                                        chunk = bytes(output.planes[0])[:output.samples * 2]
                                        if stt:
                                            try:
                                                await stt.feed(chunk)
                                            except Exception as exc:
                                                LOGGER.warning("Gemini Live audio feed stopped: %s", type(exc).__name__)
                                                await stt.close()
                                                stt = None
                                        samples = array("h")
                                        samples.frombytes(chunk)
                                        rms = math.isqrt(sum(value * value for value in samples) // max(1, len(samples)))
                                        now = time.monotonic()
                                        if not speech and rms >= 500:
                                            speech = True
                                            turn_started = now
                                        if speech:
                                            turn.extend(chunk)
                                            quiet_since = None if rms >= 400 else (quiet_since or now)
                                            if (quiet_since and now - quiet_since >= 0.9) or now - turn_started >= 14:
                                                listening = False
                                                if not utterances.full():
                                                    utterances.put_nowait((bytes(turn), now))
                                                turn.clear()
                                                speech = False
                                                quiet_since = None
                        except Exception as exc:
                            audio_receive_error = f"{type(exc).__name__}: {exc}"
                            LOGGER.warning("Ring audio receiver stopped after %s frame(s): %s",
                                           received_audio_frames, audio_receive_error)
                    tasks.append(asyncio.create_task(receive_audio()))

            if conversation:
                async def run_conversation():
                    nonlocal listening, stt
                    history = []
                    try:
                        await asyncio.wait_for(audio_ready.wait(), 25)
                        if live_stt_key:
                            try:
                                stt = ring_live_stt.LiveTranscriber(live_stt_key)
                                await stt.open()
                            except Exception as exc:
                                LOGGER.warning("Gemini Live transcription unavailable; using recorded audio: %s",
                                               type(exc).__name__)
                                if stt:
                                    await stt.close()
                                stt = None
                        for index in range(max_turns + 1):
                            if index:
                                listening = True
                                try:
                                    pcm, turn_ready_at = await asyncio.wait_for(utterances.get(), 20)
                                except TimeoutError:
                                    break
                                listening = False
                                output = io.BytesIO()
                                with wave.open(output, "wb") as wav:
                                    wav.setnchannels(1)
                                    wav.setsampwidth(2)
                                    wav.setframerate(16000)
                                    wav.writeframes(pcm)
                                transcript = ""
                                if stt:
                                    try:
                                        transcript = await stt.finish_turn()
                                    except Exception as exc:
                                        LOGGER.warning("Gemini Live transcription failed; using recorded audio: %s",
                                                       type(exc).__name__)
                                        await stt.close()
                                        stt = None
                                fresh_image = latest_image if time.monotonic() - image_received_at <= 6 else None
                                answer = await conversation(index, output.getvalue(), history, fresh_image, transcript)
                                if not answer or not answer.get("reply"):
                                    break
                                turn_result = {"transcript": answer.get("transcript", ""),
                                               "reply": answer["reply"],
                                               "image_used": bool(answer.get("image_used")),
                                               "turn_to_audio_ready_seconds": round(time.monotonic() - turn_ready_at, 2),
                                               **answer.get("timing", {})}
                                history.append(turn_result)
                            else:
                                answer = await conversation(0, None, history, None, "")
                            if not answer or not answer.get("reply"):
                                break
                            playback_started = time.monotonic()
                            try:
                                voice_metrics = await outgoing.play_stream(
                                    ring_voice_stream.pcm_chunks(answer["reply"], voice_settings or {}))
                            except Exception as exc:
                                if outgoing.last_stream_chunks:
                                    raise
                                LOGGER.warning("Ring voice stream unavailable; using completed audio: %s",
                                               type(exc).__name__)
                                voice = await asyncio.to_thread(tts.generate_elevenlabs_tts,
                                                                answer["reply"], voice_settings or {}, "doorbell")
                                try:
                                    await outgoing.play(voice["path"])
                                finally:
                                    tts.delete_tts_later(voice["filename"])
                                voice_metrics = {"voice_fallback": True}
                            if index:
                                turn_result["playback_seconds"] = round(time.monotonic() - playback_started, 2)
                                turn_result.update(voice_metrics)
                            if answer.get("done"):
                                break
                    except Exception as exc:
                        if not done.done():
                            done.set_exception(exc)
                    finally:
                        listening = False
                        if stt:
                            with suppress(Exception):
                                await stt.close()
                        if not done.done():
                            done.set_result(history)

                tasks.append(asyncio.create_task(run_conversation()))

            if eleven_agent_url:
                async def run_eleven_agent():
                    nonlocal agent_listening, agent_voice_at, agent_speech_active, agent_listen_since
                    from av.audio.resampler import AudioResampler
                    import av

                    reply_index = 0
                    reply_text = ""
                    reply_complete = False
                    reply_audio_seen = False
                    farewell_pending = False
                    last_reply_audio_at = 0.0
                    output_resampler = AudioResampler(format="s16", layout="mono", rate=48000)
                    pending = bytearray()
                    context_updates = 0

                    def queue_audio(raw):
                        pending.extend(raw)
                        while len(pending) >= 1920:
                            outgoing.queue.put_nowait(bytes(pending[:1920]))
                            del pending[:1920]

                    async def send_audio(socket):
                        while not done.done():
                            chunk = await agent_input.get()
                            if agent_listening:
                                await socket.send(json.dumps({"user_audio_chunk": base64.b64encode(chunk).decode("ascii")}))

                    async def send_visual_context(socket):
                        nonlocal context_updates
                        last_stamp = None
                        while not done.done():
                            observation = visual_context_provider() if visual_context_provider else None
                            if observation and observation[0] != last_stamp:
                                await socket.send(json.dumps({"type": "contextual_update", "text":
                                    "Recent Ring camera observation, not a visitor request: " + observation[1]}))
                                last_stamp = observation[0]
                                context_updates += 1
                            await asyncio.sleep(.5)

                    async def describe_live_context(socket):
                        nonlocal context_updates
                        if not vision_key:
                            return
                        while not done.done() and latest_image is None:
                            await asyncio.sleep(.25)
                        if done.done() or latest_image is None:
                            return
                        try:
                            from . import vision
                            description = await asyncio.to_thread(
                                vision.describe_images_with_gemini,
                                [(latest_image, "image/jpeg")],
                                "Briefly describe the visible person, carried items, and activity at this door. "
                                "Do not infer identity, intent, or unseen actions. One sentence.",
                                vision_key, vision_model)
                            if description and not done.done():
                                await socket.send(json.dumps({"type": "contextual_update", "text":
                                    "Current Ring camera observation, not a visitor request: " + description[:400]}))
                                context_updates += 1
                        except Exception as exc:
                            LOGGER.warning("Ring agent visual context unavailable: %s", exc)

                    try:
                        await _wait_for_agent_talkback(audio_ready, connection_ready)
                        if done.done():
                            return
                        async with websockets.connect(eleven_agent_url, open_timeout=10, close_timeout=2,
                                                      max_size=4 * 1024 * 1024) as agent_socket:
                            await agent_socket.send(json.dumps({"type": "conversation_initiation_client_data"}))
                            sender = asyncio.create_task(send_audio(agent_socket))
                            context_sender = asyncio.create_task(send_visual_context(agent_socket))
                            live_context_sender = asyncio.create_task(describe_live_context(agent_socket))
                            try:
                                while not done.done():
                                    try:
                                        message = json.loads(await asyncio.wait_for(agent_socket.recv(), .2))
                                    except TimeoutError:
                                        message = {}
                                    kind = message.get("type")
                                    if kind == "conversation_initiation_metadata":
                                        formats = message.get("conversation_initiation_metadata_event") or {}
                                        if (formats.get("user_input_audio_format") != "pcm_16000"
                                                or formats.get("agent_output_audio_format") != "pcm_16000"):
                                            raise CameraError("ElevenAgents audio format is not PCM 16 kHz.")
                                    elif kind == "ping":
                                        event = message.get("ping_event") or {}
                                        await agent_socket.send(json.dumps({"type": "pong", "event_id": event.get("event_id")}))
                                    elif kind == "user_transcript":
                                        transcript = str((message.get("user_transcription_event") or {}).get("user_transcript") or "")[:500]
                                        if _meaningful_agent_transcript(transcript):
                                            agent_turns.append({"transcript": transcript, "reply": "",
                                                                "visual_context_available": context_updates > 0})
                                            farewell_pending = _visitor_is_ending_conversation(transcript)
                                            agent_listening = False
                                    elif kind == "agent_response":
                                        if reply_index and len(agent_turns) < reply_index:
                                            progress["end_reason"] = "unsolicited_agent_reply"
                                            break
                                        reply_text = str((message.get("agent_response_event") or {}).get("agent_response") or "")[:200]
                                        reply_complete = True
                                        if reply_index and agent_turns:
                                            agent_turns[-1]["reply"] = reply_text
                                    elif kind == "audio":
                                        raw = base64.b64decode((message.get("audio_event") or {}).get("audio_base_64") or "")
                                        if raw:
                                            if reply_index and len(agent_turns) < reply_index:
                                                progress["end_reason"] = "unsolicited_agent_reply"
                                                break
                                            if reply_index == 0 and "greeting_first_audio_seconds" not in progress:
                                                progress["greeting_first_audio_seconds"] = round(time.monotonic() - started, 2)
                                                connected_at = progress.get("talkback_connected_at")
                                                if connected_at is not None:
                                                    progress["greeting_after_connection_seconds"] = round(
                                                        time.monotonic() - connected_at, 2)
                                            if len(raw) % 2:
                                                raise CameraError("ElevenAgents returned an incomplete PCM sample.")
                                            if not reply_audio_seen and reply_index and agent_turns:
                                                agent_turns[-1]["first_audio_after_speech_seconds"] = (
                                                    round(time.monotonic() - agent_voice_at, 2)
                                                    if agent_voice_at else None)
                                            reply_audio_seen = True
                                            last_reply_audio_at = time.monotonic()
                                            agent_listening = False
                                            frame = av.AudioFrame(format="s16", layout="mono", samples=len(raw) // 2)
                                            frame.sample_rate = 16000
                                            frame.planes[0].update(raw)
                                            for output in output_resampler.resample(frame):
                                                queue_audio(bytes(output.planes[0])[:output.samples * 2])
                                    elif kind in {"client_error", "guardrail_triggered"}:
                                        raise CameraError(f"ElevenAgents reported {kind}.")
                                    greeting_elapsed = progress.get("greeting_first_audio_seconds")
                                    greeting_at = started + greeting_elapsed if greeting_elapsed is not None else None
                                    if _agent_no_visitor_timeout(greeting_at, agent_voice_at,
                                                                 agent_turns, time.monotonic()):
                                        progress["end_reason"] = "no_visitor_reply"
                                        break
                                    if (reply_complete and reply_audio_seen and outgoing.queue.empty()
                                            and time.monotonic() - last_reply_audio_at > .55):
                                        if pending:
                                            outgoing.queue.put_nowait(bytes(pending).ljust(1920, b"\0"))
                                            pending.clear()
                                            continue
                                        if farewell_pending:
                                            progress["end_reason"] = "visitor_farewell"
                                            break
                                        if reply_index >= max_turns:
                                            progress["end_reason"] = "turn_limit"
                                            break
                                        reply_index += 1
                                        reply_complete = False
                                        reply_audio_seen = False
                                        reply_text = ""
                                        agent_voice_at = None
                                        agent_speech_active = False
                                        agent_listening = True
                                        agent_listen_since = time.monotonic()
                                    idle_reason = _agent_idle_reason(
                                        agent_listening, agent_listen_since, agent_voice_at,
                                        agent_turns, time.monotonic())
                                    if idle_reason:
                                        progress["end_reason"] = idle_reason
                                        break
                            finally:
                                sender.cancel()
                                context_sender.cancel()
                                live_context_sender.cancel()
                                await asyncio.gather(sender, context_sender, live_context_sender,
                                                     return_exceptions=True)
                            progress["visual_context_updates"] = context_updates
                        if not done.done():
                            done.set_result(agent_turns)
                    except websockets.exceptions.ConnectionClosedOK:
                        if "greeting_first_audio_seconds" in progress:
                            progress["end_reason"] = "duration_limit" if time.monotonic() - started >= 170 else "session_closed"
                            if not done.done():
                                done.set_result(agent_turns)
                        elif not done.done():
                            done.set_exception(CameraError("ElevenAgents closed before the greeting played."))
                    except Exception as exc:
                        if not done.done():
                            done.set_exception(exc)
                    finally:
                        agent_listening = False

                tasks.append(asyncio.create_task(run_eleven_agent()))

            async def request_keyframes():
                while not done.done():
                    await asyncio.sleep(2)
                    for receiver in peer.getReceivers():
                        if receiver.track and receiver.track.kind == "video":
                            for source in receiver.getSynchronizationSources():
                                # Request a fresh keyframe after joining mid-stream.
                                await receiver._send_rtcp_pli(source.source)

            tasks.append(asyncio.create_task(request_keyframes()))

            @peer.on("connectionstatechange")
            async def on_state():
                if peer.connectionState != "closed":
                    progress["connection"] = peer.connectionState
                if eleven_agent_url and peer.connectionState == "connected":
                    progress.setdefault("talkback_connected_at", time.monotonic())
                    connection_ready.set()
                if peer.connectionState == "failed" and not done.done():
                    done.set_exception(CameraError("The live WebRTC connection failed."))

            await peer.setLocalDescription(await peer.createOffer())
            local_sdp = SessionDescription.parse(peer.localDescription.sdp)
            progress["stage"] = "Ring offer"
            await socket.send(json.dumps({"id": 2, "type": "camera/webrtc/offer", "entity_id": entity_id,
                                          "offer": peer.localDescription.sdp}))

            async def signaling():
                pending_candidates = []
                try:
                    while not done.done():
                        message = json.loads(await socket.recv())
                        if message.get("type") == "result" and message.get("id", 0) >= 10 and not message.get("success"):
                            raise CameraError("Home Assistant rejected a live-video network candidate.")
                        if message.get("id") != 2:
                            continue
                        if message.get("type") == "result" and not message.get("success"):
                            raise CameraError("Home Assistant rejected the live-video request.")
                        event = message.get("event") or {}
                        if event.get("type") == "session":
                            request_id = 10
                            for index, media in enumerate(local_sdp.media):
                                for candidate in media.ice_candidates:
                                    await socket.send(json.dumps({"id": request_id, "type": "camera/webrtc/candidate",
                                        "entity_id": entity_id, "session_id": event["session_id"], "candidate": {
                                            "candidate": "candidate:" + candidate_to_sdp(candidate),
                                            "sdpMid": media.rtp.muxId, "sdpMLineIndex": index}}))
                                    request_id += 1
                            progress["stage"] = "Ring answer"
                        if event.get("type") == "error":
                            raise CameraError("Ring could not start the live-video session.")
                        if event.get("type") == "answer":
                            await peer.setRemoteDescription(RTCSessionDescription(sdp=event["answer"], type="answer"))
                            progress["stage"] = "video frames"
                        if event.get("type") == "candidate":
                            candidate = event.get("candidate") or {}
                            value = candidate.get("candidate") or ""
                            if value:
                                parsed = candidate_from_sdp(value.removeprefix("candidate:"))
                                parsed.sdpMid = candidate.get("sdpMid")
                                parsed.sdpMLineIndex = candidate.get("sdpMLineIndex")
                                pending_candidates.append(parsed)
                        if peer.remoteDescription:
                            for candidate in pending_candidates:
                                await peer.addIceCandidate(candidate)
                            pending_candidates.clear()
                except Exception as exc:
                    if not done.done():
                        done.set_exception(exc if isinstance(exc, CameraError) else CameraError("Live-video signaling disconnected."))

            tasks.append(asyncio.create_task(signaling()))
            conversation_history = await done
            if talk_audio_path or conversation or eleven_agent_url:
                stats = await peer.getStats()
                outbound_audio_packets = sum(item.packetsSent for item in stats.values()
                                             if item.type == "outbound-rtp" and item.kind == "audio")
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            result = {"frames": frames, "frame_count": delivered or len(frames),
                      "elapsed_seconds": round(time.monotonic() - started, 2),
                      "connection": peer.connectionState, "source": "home_assistant_ring_webrtc",
                      "outbound_audio_packets": outbound_audio_packets, "incoming_audio_frames": received_audio_frames}
            if conversation or eleven_agent_url:
                result["turns"] = conversation_history
            if eleven_agent_url:
                result["visual_frames"] = [(image, "image/jpeg") for _at, image in visual_frames]
                result["visual_context_updates"] = progress.get("visual_context_updates", 0)
                result["greeting_first_audio_seconds"] = progress.get("greeting_first_audio_seconds")
                result["greeting_after_connection_seconds"] = progress.get("greeting_after_connection_seconds")
                result["end_reason"] = progress.get("end_reason", "session_closed")
            if collect_audio:
                if not audio_chunks:
                    raise CameraError(f"The Ring microphone returned no usable audio (frames: {received_audio_frames}, conversion: {audio_receive_error or 'none'}).")
                output = io.BytesIO()
                with wave.open(output, "wb") as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(16000)
                    wav.writeframes(b"".join(audio_chunks))
                result["audio_wav"] = output.getvalue()
            return result
        finally:
            progress["ice"] = peer.iceConnectionState
            with suppress(Exception):
                stats = await peer.getStats()
                progress["packets"] = {item.kind: item.packetsReceived for item in stats.values() if item.type == "inbound-rtp"}
            # Unsubscribing closes Ring's session; closing the socket is the fallback.
            with suppress(Exception):
                await socket.send(json.dumps({"id": 3, "type": "unsubscribe_events", "subscription": 2}))
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await peer.close()
