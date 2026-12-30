import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ha_addons/viper_core'))
from viper_core import openai_live


def test_live_uses_native_video_model_and_openai_voice():
    payload = openai_live.session_payload('offer', 'marin', 'back')
    assert payload['session']['model'] == 'gpt-live-1.2'
    assert payload['session']['audio']['output']['voice'] == 'marin'
    assert payload['transport'] == {'type': 'webrtc', 'sdp': 'offer'}
    assert 'back door' in payload['session']['instructions']
    focused = openai_live.session_payload('offer', 'cedar', 'front', focus='people_packages')
    assert 'Ignore passing cars' in focused['session']['instructions']
    detailed = openai_live.session_payload('offer', 'marin', 'front', focus='detailed_blind')
    assert 'how many people are there' in detailed['session']['instructions']
    assert 'summarize what they mean naturally' in detailed['session']['instructions']
    custom = openai_live.session_payload('offer', 'marin', 'front', focus='custom', custom_prompt='Count every dog and delivery truck.')
    assert 'Count every dog and delivery truck.' in custom['session']['instructions']
    with pytest.raises(ValueError):
        openai_live.session_payload('offer', 'unknown', 'front')


def test_live_session_exchange_keeps_key_out_of_payload():
    class Response(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *_args): self.close()
    captured = {}
    def urlopen(request, timeout):
        captured['url'] = request.full_url
        captured['data'] = json.loads(request.data)
        captured['authorization'] = request.get_header('Authorization')
        return Response(b'{"session":{"id":"live_test"},"transport":{"type":"webrtc","sdp":"answer"}}')
    payload = openai_live.session_payload('offer', 'cedar', 'front')
    with patch('viper_core.openai_live.urllib.request.urlopen', side_effect=urlopen):
        assert openai_live.create_session('test-private-key', payload) == ('live_test', 'answer')
    assert captured['url'] == 'https://api.openai.com/v1/live/sessions'
    assert captured['authorization'] == 'Bearer test-private-key'
    assert 'test-private-key' not in json.dumps(captured['data'])


def test_live_is_manual_mode_and_does_not_change_elevenlabs_default():
    from viper_core.web_ui import _live_doorbell_panel
    html = _live_doorbell_panel({'back_door_enabled': True})
    assert 'OpenAI GPT Live Video' in html
    assert 'OpenAI Live Voice' in html
    assert 'Gemini True Live Audio' not in html
    assert 'Rolling AI Updates' not in html
    assert '15 seconds' in html
    assert '60 seconds' in html
    assert 'does not listen to the doorbell microphone' in html


def test_sideband_explicitly_closes_session(monkeypatch):
    import asyncio
    class Socket:
        def __init__(self): self.sent = []
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): pass
        async def send(self, value): self.sent.append(json.loads(value))
        def __aiter__(self): return self
        async def __anext__(self): return '{"type":"session.closed"}'
    socket = Socket()
    monkeypatch.setattr(openai_live.websockets, 'connect', lambda *args, **kwargs: socket)
    assert asyncio.run(openai_live.close_sideband('private', 'live_test'))
    assert socket.sent == [{'type': 'session.close'}]


def test_session_forwards_raw_video_and_closes_peers(monkeypatch):
    import asyncio
    import queue
    from types import SimpleNamespace

    class Track:
        def __init__(self): pass
    class Channel:
        readyState = 'open'
        def __init__(self): self.callbacks = {}; self.sent = []
        def on(self, name): return lambda fn: self.callbacks.setdefault(name, fn)
        def send(self, value):
            event = json.loads(value)
            self.sent.append(event)
            if event['type'] == 'session.close': self.callbacks['message']('{"type":"session.closed"}')
    class Peer:
        instance = None
        connectionState = 'connected'
        iceConnectionState = 'completed'
        def __init__(self, *_args, **_kwargs):
            Peer.instance = self
            self.channel = Channel()
            self.localDescription = SimpleNamespace(sdp='offer')
            self.closed = False
        def addTrack(self, track):
            if getattr(track, 'kind', '') == 'video': self.track = track
        def addTransceiver(self, *args, **kwargs): pass
        def createDataChannel(self, *_args): return self.channel
        def on(self, name): return lambda fn: fn
        async def createOffer(self): return object()
        async def setLocalDescription(self, offer): pass
        async def setRemoteDescription(self, answer):
            self.channel.callbacks['message']('{"type":"session.started"}')
        async def getStats(self):
            return {'video': SimpleNamespace(type='outbound-rtp', kind='video', packetsSent=2)}
        async def close(self): self.closed = True
    class Description:
        def __init__(self, **kwargs): self.__dict__.update(kwargs)
    frame = object()
    async def stream(_url, _token, _camera, _seconds, on_video, _stop):
        await on_video(frame)
        assert await Peer.instance.track.recv() is frame
    monkeypatch.setitem(sys.modules, 'aiortc', SimpleNamespace(MediaStreamTrack=Track, AudioStreamTrack=Track,
        RTCBundlePolicy=SimpleNamespace(BALANCED='balanced'), RTCConfiguration=Description,
        RTCPeerConnection=Peer, RTCSessionDescription=Description))
    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'av.audio', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'av.audio.resampler', SimpleNamespace(AudioResampler=object))
    monkeypatch.setattr(openai_live.ring_camera, 'stream_video_track', stream)
    monkeypatch.setattr(openai_live, 'create_session', lambda key, payload: ('live_test', 'answer'))
    state = {}
    live = SimpleNamespace(_update_live_session=lambda _id, **kw: state.update(kw),
                           _event=lambda kind, message: {'event': kind, 'message': message})
    config = SimpleNamespace(openai_api_key='private', back_door_camera_entity='camera.back',
                             back_door_video_source='ring_native')
    ha = SimpleNamespace(token='private', available=lambda: True, websocket_url=lambda: 'ws://ha')
    asyncio.run(openai_live.run(config, ha, None, 'back', 25, False, False, True, 'marin',
                                'session', queue.Queue(), queue.Queue(), live))
    assert Peer.instance.closed
    assert state['video_frames_sent'] == 1 and state['video_packets_sent'] == 2
    assert Peer.instance.channel.sent[0]['type'] == 'session.instructions.append'


def test_isolated_worker_keeps_secrets_out_of_arguments(monkeypatch):
    import queue
    from types import SimpleNamespace
    from viper_core import openai_live_parent

    class Input(io.StringIO):
        def close(self): self.saved = self.getvalue()
    class Process:
        def __init__(self, args, **kwargs):
            self.args, self.kwargs = args, kwargs
            self.stdin = Input()
            self.stdout = io.StringIO('{"type":"state","state":{"video_frames_sent":2}}\n{"type":"finished"}\n')
        def poll(self): return 0
    created = []
    def spawn(args, **kwargs):
        process = Process(args, **kwargs)
        created.append(process)
        return process
    monkeypatch.setattr(openai_live_parent.subprocess, 'Popen', spawn)
    state = {}
    live = SimpleNamespace(_update_live_session=lambda _id, **kw: state.update(kw))
    config = SimpleNamespace(openai_api_key='private-key', back_door_camera_entity='camera.back',
                             back_door_video_source='ring_native')
    ha = SimpleNamespace(token='private-token', available=lambda: True, websocket_url=lambda: 'ws://ha')
    openai_live_parent.run(config, ha, None, 'back', 25, False, False, True, 'marin',
                           'test', queue.Queue(), queue.Queue(), live)
    assert state['video_frames_sent'] == 2
    assert 'private-key' not in str(created[0].args) and 'private-token' not in str(created[0].args)
    assert json.loads(created[0].stdin.saved)['openai_key'] == 'private-key'
    assert created[0].kwargs['env']['PYTHONPATH'].startswith('/opt/viper-openai-webrtc')


def test_pc_worker_unavailable_falls_back_cleanly_to_green(monkeypatch):
    import queue
    from types import SimpleNamespace
    from viper_core import openai_live_parent

    async def fake_pc_fail(*_args, **_kwargs):
        raise openai_live_parent._PCWorkerUnavailable('Connection refused')

    class FakeProc:
        def __init__(self, *_args, **_kwargs):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(
                json.dumps({'type': 'remote_session', 'session_id': 'live_green'}) + '\n'
                + json.dumps({'type': 'state', 'state': {'openai_close_confirmed': True}}) + '\n'
                + json.dumps({'type': 'finished'}) + '\n'
            )

        def poll(self):
            return 0

    monkeypatch.setattr(openai_live_parent, '_run_pc_worker_async', fake_pc_fail)
    monkeypatch.setattr(openai_live_parent.subprocess, 'Popen', FakeProc)
    state = {}
    live = SimpleNamespace(_update_live_session=lambda _id, **kw: state.update(kw))
    config = SimpleNamespace(
        openai_api_key='private',
        back_door_camera_entity='camera.back',
        back_door_video_source='ring_native',
        openai_live_pc_worker_url='ws://192.168.4.67:8765/live',
        openai_live_pc_worker_token='secret-worker-token',
    )
    ha = SimpleNamespace(token='private', available=lambda: True, websocket_url=lambda: 'ws://ha')
    result = openai_live_parent.run(
        config, ha, None, 'back', 15, False, False, False, 'marin',
        'sess-fb', queue.Queue(), queue.Queue(), live,
    )
    assert result['openai_close_confirmed'] is True
    assert 'green_fallback' in state['last_stage']


def test_best_frame_snapshot_scoring_prefers_sharp_active_frame():
    from PIL import Image, ImageDraw
    from types import SimpleNamespace

    flat = Image.new('RGB', (320, 180), (40, 40, 40))
    active = Image.new('RGB', (320, 180), (40, 40, 40))
    draw = ImageDraw.Draw(active)
    draw.rectangle([90, 30, 220, 170], fill=(220, 220, 220), outline=(255, 255, 255), width=4)

    flat_frame = SimpleNamespace(to_image=lambda: flat)
    active_frame = SimpleNamespace(to_image=lambda: active)

    score_flat, baseline = openai_live._score_snapshot_frame(flat_frame, None, has_speech=False)
    score_active, _ = openai_live._score_snapshot_frame(active_frame, baseline, has_speech=True)
    assert score_active > score_flat
    assert openai_live._encode_frame_jpeg_b64(active_frame)


def test_session_payload_mentions_doorbell_microphone_one_way_narration():
    payload = openai_live.session_payload('offer', 'marin', 'back')
    instructions = payload['session']['instructions']
    assert 'hear the doorbell microphone' in instructions
    assert 'never speak to or reply to anyone at the door' in instructions


def test_streaming_turn_player_waits_for_sonos_stopped_before_next_turn(monkeypatch):
    import queue
    from types import SimpleNamespace
    from viper_core import events, live

    class FakeStream:
        def __init__(self, turn_id):
            self.turn_id = turn_id
            self.turn_num = 1
        def wait_for_audio(self, timeout=4.0): return True
        def wait_until_finished(self, timeout=15.0): return True
        def duration_seconds(self): return 1.0

    played = []
    states = iter(['PLAYING', 'PLAYING', 'STOPPED'])
    monkeypatch.setattr(events, '_play_sonos_url', lambda host, url, **_kw: played.append((host, url)))
    monkeypatch.setattr(events, '_sonos_transport_state', lambda host, timeout=2: next(states, 'STOPPED'))
    monkeypatch.setattr(live, '_speaker_media_base_url', lambda _cfg: 'http://192.168.4.36:8099')
    monkeypatch.setattr(live, '_update_live_session', lambda *_a, **_kw: None)
    monkeypatch.setattr(live.time, 'sleep', lambda _s: None)

    control = SimpleNamespace(
        speaker_targets=lambda _scope: {'sonos': ['192.168.4.34'], 'ha': []},
        is_muted=lambda: False,
    )
    player = live._StreamingTurnSpeakerPlayer(None, control, SimpleNamespace(), False, queue.Queue(), 'sess-q')
    s1 = FakeStream('sess-q-t1')
    s1.turn_num = 1
    s2 = FakeStream('sess-q-t2')
    s2.turn_num = 2
    player._dispatch_turn(s1)
    player._dispatch_turn(s2)
    player.close()
    assert len(played) == 2
    assert played[0][1].endswith('sess-q-t1.mp3')
    assert played[1][1].endswith('sess-q-t2.mp3')
