"""Run GPT Live and Ring media in the isolated newer WebRTC runtime."""
import asyncio
import json
import queue
import sys
import threading
from types import SimpleNamespace

from . import openai_live


def emit(value):
    print(json.dumps(value, separators=(',', ':')), flush=True)


class EventQueue:
    def put(self, event):
        emit({'type': 'event', 'event': event})


class LiveProxy:
    @staticmethod
    def _record_remote_session(session_id):
        emit({'type': 'remote_session', 'session_id': session_id})

    @staticmethod
    def _update_live_session(_session_id, **changes):
        emit({'type': 'state', 'state': changes})

    @staticmethod
    def _event(kind, message):
        return {'event': kind, 'message': message}


def main():
    request = json.loads(sys.stdin.readline())
    commands = queue.Queue()

    def read_commands():
        for line in sys.stdin:
            try:
                command = json.loads(line)
                if command.get('command') in ('stop', 'describe_now'):
                    commands.put(command)
            except (ValueError, AttributeError):
                continue

    threading.Thread(target=read_commands, daemon=True).start()
    door = request['door']
    config = SimpleNamespace(openai_api_key=request['openai_key'],
        **{f'{door}_door_video_source': 'ring_native', f'{door}_door_camera_entity': request['camera']})
    ha = SimpleNamespace(token=request['ha_token'], available=lambda: True,
                         websocket_url=lambda: request['ha_url'])
    try:
        asyncio.run(openai_live.run(config, ha, None, door, request['seconds'], False, False,
            request['force_confirmation'], request['voice'], request['session_id'], EventQueue(), commands, LiveProxy,
            first_frame_timeout=request.get('first_frame_timeout'),
            max_session_seconds=request.get('max_session_seconds'),
            focus=request.get('focus') or 'balanced',
            custom_prompt=request.get('custom_prompt') or '',
            early_stop_seconds=request.get('early_stop_seconds') or 0))
        emit({'type': 'finished'})
    except Exception as exc:
        message = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else 'Live media connection failed.'
        emit({'type': 'error', 'message': message})


if __name__ == '__main__':
    main()
