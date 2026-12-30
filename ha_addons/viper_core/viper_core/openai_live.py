"""Bounded GPT-Live WebRTC narration fed by a native Ring video track."""

import asyncio
import base64
from fractions import Fraction
import inspect
import io
import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote

import websockets

from . import ring_camera


LOGGER = logging.getLogger(__name__)
MODEL = 'gpt-live-1.2'
MOTION_DURATION_SECONDS = 15
DEFAULT_FIRST_FRAME_TIMEOUT = 40
MOTION_FIRST_FRAME_TIMEOUT = 15
OPENAI_LIVE_VIDEO_FPS = 5.0
OPENAI_LIVE_VIDEO_MAX_WIDTH = 640
VOICES = frozenset(('marin', 'cedar', 'alloy', 'ash', 'ballad', 'coral', 'echo', 'sage', 'shimmer', 'verse'))
FOCUS_PRESETS = {
    'detailed_blind': (
        'Speak like a sharp, helpful sighted friend looking out the window—clear, direct, plain English, never robotic or stiff. '
        'Give the real picture in 1 to 2 natural sentences: how many people are there (including anyone on the steps, walkway, or by a parked car), '
        'whether they are adults or kids, what stands out about what they are wearing or carrying (uniform, coat, hat, bags, packages, stroller, dog), '
        'and what they are actually doing (arriving, leaving, knocking, looking for someone, dropping off a delivery, heading to a car). '
        'If you hear people talking, summarize what they mean naturally instead of quoting every word verbatim—for example, '
        '"calling out to see if anyone is home" or "chatting as they head to the car." '
        'Only quote specific details that actually matter, like a name, company, delivery carrier, or a message they are trying to leave. '
        'Speak up again only when something genuinely changes—another person appears, someone knocks or rings, a package is set down or picked up, or everyone leaves. '
        'Ignore passing street cars, wind, and shadows, and stay quiet once the area is empty. '
        'In black-and-white night vision, describe light or dark tones and clothing shapes instead of guessing colors.'
    ),
    'balanced': 'Describe clearly visible people, movement, packages, and meaningful changes concisely.',
    'people_packages': (
        'Focus only on people, visitors, deliveries, and packages. '
        'Ignore passing cars on the street, swaying trees, wind, insects, and shifting shadows.'
    ),
    'deliveries': (
        'Focus on delivery drivers, carriers, and packages being placed or picked up. '
        'Mention where any package is left. Ignore passing traffic and background movement.'
    ),
    'security': (
        'Focus on anyone approaching the door, lingering, carrying items, or trying handles. '
        'Give clear, concise descriptions of clothing and direction of travel.'
    ),
}


def _encode_frame_jpeg_b64(frame):
    to_image = getattr(frame, 'to_image', None)
    if not callable(to_image):
        return ''
    try:
        image = to_image()
        buf = io.BytesIO()
        image.save(buf, format='JPEG', quality=82)
        raw = buf.getvalue()
        if raw and len(raw) <= 2_000_000:
            return base64.b64encode(raw).decode('ascii')
    except Exception:
        return ''
    return ''


def _enhance_night_frame(frame):
    """Apply fast auto-contrast and gentle sharpening on dark/low-contrast frames (PC worker only)."""
    to_image = getattr(frame, 'to_image', None)
    if not callable(to_image):
        return frame
    try:
        import av
        from PIL import ImageFilter, ImageOps, ImageStat

        img = to_image()
        small = img.convert('L').resize((64, 36))
        stat = ImageStat.Stat(small)
        mean_luma = stat.mean[0]
        stddev = stat.stddev[0]
        # Only enhance dark or flat/low-contrast frames (night vision / dim porch); leave bright daylight untouched.
        if mean_luma >= 115.0 and stddev >= 48.0:
            return frame
        enhanced = ImageOps.autocontrast(img, cutoff=1)
        enhanced = enhanced.filter(ImageFilter.UnsharpMask(radius=1.2, percent=95, threshold=3))
        out = av.VideoFrame.from_image(enhanced)
        out.pts = getattr(frame, 'pts', None)
        out.time_base = getattr(frame, 'time_base', None)
        return out
    except Exception:
        return frame


def _score_snapshot_frame(frame, baseline_bytes=None, has_speech=False):
    """Score a frame for sharpness + scene activity so Pushover gets the clearest active moment."""
    to_image = getattr(frame, 'to_image', None)
    if not callable(to_image):
        return 0.0, None
    try:
        from PIL import ImageFilter, ImageStat

        thumb = to_image().convert('L').resize((160, 90))
        sharpness = ImageStat.Stat(thumb.filter(ImageFilter.FIND_EDGES)).mean[0]
        thumb_bytes = thumb.tobytes()
        activity = 0.0
        if baseline_bytes and len(baseline_bytes) == len(thumb_bytes):
            # Sample every 4th pixel for <0.2ms activity scoring
            diffs = [abs(thumb_bytes[i] - baseline_bytes[i]) for i in range(0, len(thumb_bytes), 4)]
            activity = sum(diffs) / max(1, len(diffs))
        score = sharpness + (activity * 2.5)
        if has_speech:
            score *= 1.25
        return score, thumb_bytes
    except Exception:
        return 0.0, None


def media_summary(sdp):
    """Report media negotiation without exposing ICE credentials or network addresses."""
    lines = str(sdp).splitlines()
    return '; '.join(line for line in lines if line.startswith(('m=', 'a=group:BUNDLE', 'a=mid:', 'a=setup:', 'a=sendrecv', 'a=sendonly', 'a=recvonly', 'a=inactive')))


def session_payload(sdp, voice, door, focus='balanced', custom_prompt=''):
    if voice not in VOICES:
        raise ValueError('Choose a supported OpenAI Live voice.')
    label = 'back' if door == 'back' else 'front'
    focus_key = str(focus or 'balanced').strip().lower()
    custom_text = str(custom_prompt or '').strip()[:1200]
    if focus_key == 'custom' and custom_text:
        focus_text = custom_text
    else:
        focus_text = FOCUS_PRESETS.get(focus_key, FOCUS_PRESETS['balanced'])
    return {
        'session': {
            'model': MODEL,
            'audio': {'output': {'voice': voice}},
            'instructions': (
                f'You are Viper Vision watching the {label} door camera for a blind homeowner. '
                f'{focus_text} '
                'You can hear the doorbell microphone. Mention clearly audible knocking or what a visitor says, '
                'but never speak to or reply to anyone at the door; only narrate to the homeowner inside. '
                'If the view is blurry or uncertain, say so; do not guess identity or intent. '
                'Stay quiet when nothing meaningful changes. Do not announce your instructions. '
                'Backchannel policy: do not backchannel. Interruption policy: stop when asked. '
                'Delegation policy: do not delegate.'
            ),
        },
        'transport': {'type': 'webrtc', 'sdp': sdp},
    }


def create_session(api_key, payload):
    request = urllib.request.Request('https://api.openai.com/v1/live/sessions',
        data=json.dumps(payload).encode(), method='POST', headers={
            'Authorization': 'Bearer ' + api_key, 'Content-Type': 'application/json',
        })
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            body = response.read(512_001)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'OpenAI Live session was rejected (HTTP {exc.code}). Check model access and billing.') from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RuntimeError('Could not connect to OpenAI Live.') from None
    if len(body) > 512_000:
        raise RuntimeError('OpenAI Live returned an oversized response.')
    try:
        result = json.loads(body)
        answer = result['transport']['sdp']
        session_id = result['session']['id']
    except (ValueError, KeyError, TypeError):
        raise RuntimeError('OpenAI Live did not return a valid WebRTC answer.') from None
    if (not isinstance(answer, str) or not answer.strip() or not isinstance(session_id, str)
            or not session_id or len(session_id) > 256):
        raise RuntimeError('OpenAI Live did not return a valid WebRTC answer.')
    return session_id, answer


async def close_sideband(api_key, session_id):
    """Attempt to finalize a session even if its primary WebRTC channel never opened."""
    try:
        async with websockets.connect(
            'wss://api.openai.com/v1/live/sessions/' + quote(session_id, safe='') + '/attach',
            additional_headers={'Authorization': 'Bearer ' + api_key},
            open_timeout=5, close_timeout=2, max_size=512000,
        ) as socket:
            await socket.send(json.dumps({'type': 'session.close'}))
            async with asyncio.timeout(5):
                async for message in socket:
                    if json.loads(message).get('type') == 'session.closed':
                        return True
    except Exception:
        LOGGER.warning('OpenAI Live sideband finalization was not confirmed.')
    return False


async def run(config, ha_client, control_state, door, seconds, speak, all_speakers,
              force_confirmation, voice, session_id, item_queue, command_queue, live,
              *, first_frame_timeout=None, max_session_seconds=None, focus='balanced',
              early_stop_seconds=0, video_fps=None, video_max_width=None, custom_prompt='',
              enhance_video=False):
    from aiortc import MediaStreamTrack, RTCBundlePolicy, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
    import av
    from av.audio.resampler import AudioResampler

    if voice not in VOICES:
        raise ValueError('Choose a supported OpenAI Live voice.')
    seconds = max(1, min(120, int(seconds)))
    early_stop_seconds = max(0, min(30, int(early_stop_seconds or 0)))
    target_fps = max(1.0, min(30.0, float(video_fps or OPENAI_LIVE_VIDEO_FPS)))
    target_max_width = max(320, min(1920, int(video_max_width or OPENAI_LIVE_VIDEO_MAX_WIDTH)))
    first_frame_timeout = max(5, min(60, int(first_frame_timeout or DEFAULT_FIRST_FRAME_TIMEOUT)))
    max_session_seconds = max(seconds + 10, int(max_session_seconds)) if max_session_seconds else (seconds + 60)
    key = str(getattr(config, 'openai_api_key', '') or '').strip()
    if not key:
        raise RuntimeError('OpenAI API key is not configured.')
    camera = getattr(config, f'{door}_door_camera_entity', '')
    if getattr(config, f'{door}_door_video_source', '') != 'ring_native' or not camera or not ha_client.available():
        raise RuntimeError('GPT Live currently requires an available built-in Ring live camera.')

    class RingVideoTrack(MediaStreamTrack):
        kind = 'video'
        def __init__(self):
            super().__init__()
            self.frames = asyncio.Queue(maxsize=1)
        async def recv(self):
            return await self.frames.get()
        async def offer(self, frame):
            if self.frames.full():
                self.frames.get_nowait()
            self.frames.put_nowait(frame)

    class RingAudioTrack(MediaStreamTrack):
        """Forward live Ring microphone audio as steady 20ms 48kHz mono PCM frames (with silence fill)."""
        kind = 'audio'
        FRAME_BYTES = 1920       # 960 s16 mono samples = 20ms at 48kHz
        MAX_BUFFER_BYTES = 19200 # 200ms cap so audio never lags behind video

        def __init__(self):
            super().__init__()
            self._buf = bytearray()
            self._resampler = None
            self._sent = 0
            self._started = None

        async def offer(self, frame):
            try:
                if self._resampler is None:
                    self._resampler = AudioResampler(format='s16', layout='mono', rate=48000)
                for part in self._resampler.resample(frame):
                    raw = bytes(part.planes[0])[:part.samples * 2]
                    if raw:
                        self._buf.extend(raw)
                if len(self._buf) > self.MAX_BUFFER_BYTES:
                    del self._buf[:len(self._buf) - self.MAX_BUFFER_BYTES]
            except Exception:
                pass

        async def recv(self):
            if self._started is None:
                self._started = time.monotonic()
            target = self._started + self._sent * 0.02
            delay = target - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if len(self._buf) >= self.FRAME_BYTES:
                pcm = bytes(self._buf[:self.FRAME_BYTES])
                del self._buf[:self.FRAME_BYTES]
            else:
                pcm = bytes(self.FRAME_BYTES)
            out = av.AudioFrame(format='s16', layout='mono', samples=960)
            out.sample_rate = 48000
            out.pts = self._sent * 960
            out.time_base = Fraction(1, 48000)
            out.planes[0].update(pcm)
            self._sent += 1
            return out

    peer = RTCPeerConnection(RTCConfiguration(iceServers=[], bundlePolicy=RTCBundlePolicy.BALANCED))
    video = RingVideoTrack()
    audio = RingAudioTrack()
    peer.addTrack(audio)
    peer.addTrack(video)
    channel = peer.createDataChannel('oai-events')
    started = asyncio.Event()
    closed = asyncio.Event()
    first_frame = asyncio.Event()
    stopping = threading.Event()
    audio_tasks = []
    speaker = None
    transcript = ''
    last_transcript_at = None
    snapshot_b64 = ''
    best_snapshot_score = -1.0
    snapshot_baseline = None
    last_snapshot_check = 0.0
    frame_count = 0
    last_frame_report = 0.0
    last_video_offer = 0.0
    run_started_at = time.monotonic()
    first_audio_logged = False
    session_started_at = None

    def _log_stage(name):
        elapsed = round(time.monotonic() - run_started_at, 2)
        LOGGER.info('OpenAI Live stage %s at +%.2fs.', name, elapsed)
        live._update_live_session(session_id, last_stage=f'{name} (+{elapsed}s)')
    video_started_at = None
    video_ended_at = None
    end_reason = 'duration_limit'

    @channel.on('open')
    def on_open():
        LOGGER.info('OpenAI Live event channel opened.')

    @peer.on('connectionstatechange')
    async def on_connection_state():
        LOGGER.info('OpenAI Live peer state: %s; ICE: %s.', peer.connectionState, peer.iceConnectionState)

    @channel.on('message')
    def on_message(message):
        nonlocal transcript, last_transcript_at
        try:
            event = json.loads(message)
        except (ValueError, TypeError):
            return
        kind = event.get('type')
        if isinstance(kind, str):
            LOGGER.debug('OpenAI Live event type: %s', kind)
        if kind == 'session.started':
            started.set()
        elif kind == 'session.closed':
            closed.set()
        elif kind == 'session.output_transcript.delta':
            delta = event.get('delta')
            if isinstance(delta, str):
                transcript = (transcript + delta)[-12000:]
                if delta.strip():
                    last_transcript_at = time.monotonic()
                live._update_live_session(session_id, raw_transcript=transcript, raw_transcript_update=delta)
                item_queue.put({'event': 'raw_transcript', 'message': transcript, 'chunk': delta, 'timestamp': int(time.time())})
        elif kind == 'error':
            LOGGER.warning('OpenAI Live reported a session error.')
            item_queue.put(live._event('warning', 'OpenAI Live reported a session error.'))

    async def receive_audio(track):
        nonlocal speaker, first_audio_logged
        converter = AudioResampler(format='s16', layout='mono', rate=24000)
        pending = bytearray()
        try:
            while True:
                frame = await track.recv()
                for part in converter.resample(frame):
                    pending.extend(bytes(part.planes[0])[:part.samples * 2])
                if len(pending) < 2400:
                    continue
                data = bytes(pending)
                pending.clear()
                if speak:
                    if speaker is None:
                        speaker = await asyncio.to_thread(live._LiveSpeakerStreamer, ha_client, control_state,
                                                          config, all_speakers, item_queue, session_id)
                    speaker.add(data)
                if not first_audio_logged:
                    first_audio_logged = True
                    _log_stage('first_audio')
                item_queue.put({'event': 'audio', 'audio': base64.b64encode(data).decode('ascii'),
                                'mime_type': 'audio/pcm;rate=24000', 'sample_rate': 24000,
                                'timestamp': int(time.time())})
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.info('OpenAI Live audio track ended.')

    @peer.on('track')
    def on_track(track):
        if track.kind == 'audio':
            audio_tasks.append(asyncio.create_task(receive_audio(track)))

    async def on_video(frame):
        nonlocal frame_count, last_frame_report, video_started_at, last_video_offer
        nonlocal snapshot_b64, best_snapshot_score, snapshot_baseline, last_snapshot_check
        now = time.monotonic()
        # Throttle and downscale frames based on target worker capability (640p/5fps on Green, 1080p/10fps on PC).
        if frame_count and (now - last_video_offer) < (1.0 / target_fps):
            return
        last_video_offer = now
        width = getattr(frame, 'width', 0) or 0
        height = getattr(frame, 'height', 0) or 0
        if width > target_max_width and height > 0 and callable(getattr(frame, 'reformat', None)):
            target_h = max(2, int(round(height * (target_max_width / width))) & ~1)
            try:
                frame = frame.reformat(width=target_max_width, height=target_h)
            except Exception:
                pass
        if enhance_video:
            frame = _enhance_night_frame(frame)
        await video.offer(frame)
        frame_count += 1
        if frame_count >= 4 and (not snapshot_b64 or (now - last_snapshot_check) >= 1.0):
            last_snapshot_check = now
            score, thumb_bytes = _score_snapshot_frame(frame, snapshot_baseline, has_speech=bool(transcript))
            if snapshot_baseline is None and thumb_bytes:
                snapshot_baseline = thumb_bytes
            if (not snapshot_b64) or (score > best_snapshot_score):
                encoded = _encode_frame_jpeg_b64(frame)
                if encoded:
                    snapshot_b64 = encoded
                    best_snapshot_score = score
                    live._update_live_session(session_id, snapshot_b64=snapshot_b64)
        if started.is_set() and video_started_at is None:
            video_started_at = now
        first_frame.set()
        if now - last_frame_report >= 1:
            last_frame_report = now
            live._update_live_session(session_id, video_frames_sent=frame_count)

    def _poll_stop_command():
        try:
            command = command_queue.get_nowait()
        except queue.Empty:
            return None
        return command

    camera_task = None
    remote_session_id = ''
    try:
        # Start Ring WebRTC video (+ microphone audio) in parallel with OpenAI WebRTC setup
        # so first frames are already ready when OpenAI connects (saves 2-4s of serialized startup lag).
        stream_kwargs = {}
        try:
            if 'on_audio' in inspect.signature(ring_camera.stream_video_track).parameters:
                stream_kwargs['on_audio'] = audio.offer
        except (TypeError, ValueError):
            pass
        camera_task = asyncio.create_task(ring_camera.stream_video_track(
            ha_client.websocket_url(), ha_client.token, camera, min(120, seconds + 10), on_video, stopping, **stream_kwargs))
        offer = await peer.createOffer()
        await peer.setLocalDescription(offer)
        _log_stage('offer_ready')
        remote_session_id, answer = await asyncio.to_thread(
            create_session, key, session_payload(peer.localDescription.sdp, voice, door, focus=focus, custom_prompt=custom_prompt)
        )
        session_started_at = time.monotonic()
        session_deadline = session_started_at + max_session_seconds
        _log_stage('session_created')
        if callable(getattr(live, '_record_remote_session', None)):
            live._record_remote_session(remote_session_id)
        LOGGER.info('OpenAI Live offer media: %s', media_summary(peer.localDescription.sdp))
        LOGGER.info('OpenAI Live answer media: %s', media_summary(answer))
        await peer.setRemoteDescription(RTCSessionDescription(sdp=answer, type='answer'))
        try:
            await asyncio.wait_for(started.wait(), timeout=min(25, max(1.0, session_deadline - time.monotonic())))
        except TimeoutError:
            end_reason = 'setup_timeout'
            raise RuntimeError(f'OpenAI Live secure media connection timed out (peer: {peer.connectionState}; ICE: {peer.iceConnectionState}; channel: {channel.readyState}).') from None
        _log_stage('openai_started')
        first_frame_task = asyncio.create_task(first_frame.wait())
        first_frame_budget = min(first_frame_timeout, max(1.0, session_deadline - time.monotonic()))
        wait_deadline = time.monotonic() + first_frame_budget
        while not first_frame.is_set() and not camera_task.done() and time.monotonic() < wait_deadline:
            command = _poll_stop_command()
            if command and command.get('command') == 'stop':
                end_reason = str(command.get('reason') or 'stopped_by_user')
                stopping.set()
                break
            await asyncio.wait((camera_task, first_frame_task), timeout=min(0.1, max(0.01, wait_deadline - time.monotonic())),
                               return_when=asyncio.FIRST_COMPLETED)
        if not first_frame_task.done():
            first_frame_task.cancel()
            await asyncio.gather(first_frame_task, return_exceptions=True)
        if stopping.is_set():
            return
        if not first_frame.is_set():
            if camera_task.done():
                end_reason = 'camera_error'
                await camera_task
            end_reason = 'camera_timeout'
            raise RuntimeError('Ring live video did not produce frames.')
        if video_started_at is None:
            video_started_at = time.monotonic()
        _log_stage('first_ring_frame')
        live._update_live_session(session_id, status='live', message='OpenAI Live video is running.')
        item_queue.put(live._event('status', 'OpenAI Live video is running.'))
        if force_confirmation:
            channel.send(json.dumps({'type': 'session.instructions.append', 'delegation_id': None,
                'content': 'Describe the current camera view now. If the image is unclear, say so.'}))
        video_deadline = (video_started_at or time.monotonic()) + seconds
        while not camera_task.done():
            command = _poll_stop_command()
            if command and command.get('command') == 'stop':
                end_reason = str(command.get('reason') or 'stopped_by_user')
                stopping.set()
                break
            if command and command.get('command') == 'describe_now' and channel.readyState == 'open':
                channel.send(json.dumps({'type': 'session.instructions.append', 'delegation_id': None,
                    'content': 'Describe the current camera view now. Do not guess.'}))
            now = time.monotonic()
            if now >= video_deadline:
                end_reason = 'duration_limit'
                stopping.set()
                break
            if (early_stop_seconds > 0 and seconds > early_stop_seconds
                    and last_transcript_at is not None
                    and video_started_at is not None
                    and (now - video_started_at) >= early_stop_seconds
                    and (now - last_transcript_at) >= early_stop_seconds):
                end_reason = 'early_stop_quiet'
                stopping.set()
                break
            if now >= session_deadline:
                end_reason = 'session_limit'
                stopping.set()
                break
            if peer.connectionState in ('failed', 'closed'):
                end_reason = 'connection_ended'
                raise RuntimeError('OpenAI Live WebRTC connection ended.')
            await asyncio.sleep(.1)
        video_ended_at = time.monotonic()
        if camera_task.done() and not stopping.is_set():
            await camera_task
        stats = await peer.getStats()
        packets = sum(getattr(item, 'packetsSent', 0) for item in stats.values()
                      if item.type == 'outbound-rtp' and getattr(item, 'kind', '') == 'video')
        live._update_live_session(session_id, video_frames_sent=frame_count, video_packets_sent=packets)
        if frame_count and not packets and not stopping.is_set():
            end_reason = 'no_video_packets'
            raise RuntimeError('Ring video arrived, but no video packets were sent to OpenAI.')
    finally:
        stopping.set()
        if video_started_at is not None and video_ended_at is None:
            video_ended_at = time.monotonic()
        if camera_task and not camera_task.done():
            camera_task.cancel()
        if camera_task:
            await asyncio.gather(camera_task, return_exceptions=True)
        for task in audio_tasks:
            task.cancel()
        if audio_tasks:
            await asyncio.gather(*audio_tasks, return_exceptions=True)
        if channel.readyState == 'open':
            try:
                channel.send(json.dumps({'type': 'session.close'}))
                await asyncio.wait_for(closed.wait(), timeout=3)
            except (TimeoutError, ConnectionError, RuntimeError):
                LOGGER.warning('OpenAI Live session finalization was not confirmed.')
        if remote_session_id and not closed.is_set():
            if await close_sideband(key, remote_session_id):
                closed.set()
        now = time.monotonic()
        session_duration = round(now - session_started_at, 2) if session_started_at is not None else 0.0
        video_duration = round((video_ended_at - video_started_at), 2) if (video_started_at is not None and video_ended_at is not None) else 0.0
        live._update_live_session(
            session_id,
            openai_close_confirmed=(closed.is_set() if remote_session_id else None),
            remote_session_created=bool(remote_session_id),
            session_duration_seconds=session_duration,
            video_duration_seconds=video_duration,
            video_frames_sent=frame_count,
            end_reason=end_reason,
        )
        await peer.close()
        if speaker:
            await asyncio.to_thread(speaker.close)
