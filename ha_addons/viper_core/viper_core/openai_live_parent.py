"""Bridge the isolated GPT-Live media worker (or PC offload worker) to Viper's live console."""
import base64
import asyncio
import json
import logging
import os
import queue
import subprocess
import threading
import time


LOGGER = logging.getLogger(__name__)
_PC_OFFLINE_UNTIL = {}
_PC_OFFLINE_BACKOFF_SECONDS = 30.0
_PC_CONNECT_TIMEOUT_SECONDS = 0.35


class _PCWorkerUnavailable(Exception):
    """Raised when the desktop offload worker cannot be reached before OpenAI starts."""


def _dispatch_audio_event(event, speak, control_state, ha_client, config, all_speakers, item_queue, session_id, live, speaker):
    if event.get('event') == 'audio' and speak:
        if control_state is None:
            muted = False
        elif callable(getattr(control_state, 'is_muted', None)):
            muted = control_state.is_muted()
        else:
            muted = bool(control_state.public_state().get('global_mute'))
        if muted:
            if speaker is not None:
                speaker.close()
                speaker = None
        else:
            if speaker is None:
                speaker_cls = getattr(live, '_StreamingTurnSpeakerPlayer',
                                      getattr(live, '_UtteranceSpeakerPlayer', live._LiveSpeakerStreamer))
                speaker = speaker_cls(
                    ha_client, control_state, config, all_speakers, item_queue, session_id
                )
            speaker.add(base64.b64decode(event.get('audio') or '', validate=True))
    item_queue.put(event)
    return speaker


async def _run_pc_worker_async(pc_url, pc_token, request, key, ha_client, control_state, config,
                               speak, all_speakers, session_id, item_queue, command_queue, live, parent_budget):
    import websockets

    remote_session_id = ''
    close_confirmed = False
    state_summary = {}
    speaker = None
    finished = False
    try:
        try:
            ws = await websockets.connect(
                pc_url,
                additional_headers={'Authorization': f'Bearer {pc_token}'},
                open_timeout=_PC_CONNECT_TIMEOUT_SECONDS,
                close_timeout=2,
                max_size=4_000_000,
            )
        except Exception as exc:
            raise _PCWorkerUnavailable(str(exc) or 'connect failed') from None

        async with ws:
            try:
                await ws.send(json.dumps(request))
            except Exception as exc:
                raise _PCWorkerUnavailable(str(exc) or 'send failed') from None

            deadline = time.monotonic() + parent_budget

            async def forward_commands():
                while time.monotonic() < deadline:
                    try:
                        cmd = command_queue.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.1)
                        continue
                    try:
                        await ws.send(json.dumps(cmd))
                    except Exception:
                        return

            cmd_task = asyncio.create_task(forward_commands())
            try:
                while time.monotonic() < deadline:
                    remaining = max(0.1, deadline - time.monotonic())
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=min(0.5, remaining))
                    except TimeoutError:
                        continue
                    except websockets.ConnectionClosed as exc:
                        if not remote_session_id and not finished:
                            raise _PCWorkerUnavailable(f'closed early ({exc.code})') from None
                        break
                    try:
                        message = json.loads(raw)
                    except ValueError:
                        continue
                    mtype = message.get('type')
                    if mtype == 'state':
                        state_update = message.get('state') or {}
                        state_summary.update(state_update)
                        if state_update.get('openai_close_confirmed'):
                            close_confirmed = True
                        if state_update.get('last_stage'):
                            LOGGER.info('OpenAI Live (%s): %s', session_id, state_update['last_stage'])
                        live._update_live_session(session_id, **state_update)
                    elif mtype == 'remote_session':
                        remote_session_id = message.get('session_id') or ''
                        state_summary['remote_session_created'] = bool(remote_session_id)
                    elif mtype == 'event':
                        event = message.get('event') or {}
                        speaker = _dispatch_audio_event(
                            event, speak, control_state, ha_client, config, all_speakers,
                            item_queue, session_id, live, speaker
                        )
                    elif mtype == 'finished':
                        finished = True
                        break
                    elif mtype == 'error':
                        msg = message.get('message') or 'PC live worker failed.'
                        if not remote_session_id:
                            raise _PCWorkerUnavailable(msg)
                        raise RuntimeError(msg)
            finally:
                cmd_task.cancel()
                await asyncio.gather(cmd_task, return_exceptions=True)

        if not finished:
            if not remote_session_id:
                raise _PCWorkerUnavailable('PC worker ended before OpenAI started.')
            raise RuntimeError('PC OpenAI Live worker ended before completion.')
        return state_summary
    finally:
        if speaker:
            speaker.close()
        if remote_session_id and not close_confirmed:
            from .openai_live import close_sideband
            close_confirmed = await close_sideband(key, remote_session_id)
            state_summary['openai_close_confirmed'] = close_confirmed
            live._update_live_session(session_id, openai_close_confirmed=close_confirmed)
        elif remote_session_id and 'openai_close_confirmed' not in state_summary:
            state_summary['openai_close_confirmed'] = close_confirmed
            live._update_live_session(session_id, openai_close_confirmed=close_confirmed)


def run(config, ha_client, control_state, door, seconds, speak, all_speakers,
        force_confirmation, voice, session_id, item_queue, command_queue, live,
        *, first_frame_timeout=None, max_session_seconds=None, focus=None, early_stop_seconds=None, custom_prompt=None):
    from .openai_live import VOICES
    if voice not in VOICES:
        raise ValueError('Choose a supported OpenAI Live voice.')
    key = str(getattr(config, 'openai_api_key', '') or '').strip()
    camera = str(getattr(config, f'{door}_door_camera_entity', '') or '')
    if not key:
        raise RuntimeError('OpenAI API key is not configured.')
    if getattr(config, f'{door}_door_video_source', '') != 'ring_native' or not camera or not ha_client.available():
        raise RuntimeError('GPT Live currently requires an available built-in Ring live camera.')
    request = {'openai_key': key, 'ha_token': ha_client.token, 'ha_url': ha_client.websocket_url(),
               'camera': camera, 'door': door, 'seconds': seconds, 'voice': voice,
               'force_confirmation': bool(force_confirmation), 'session_id': session_id,
               'first_frame_timeout': first_frame_timeout, 'max_session_seconds': max_session_seconds,
               'focus': str(focus or getattr(config, 'openai_live_focus', 'balanced') or 'balanced'),
               'custom_prompt': str(custom_prompt if custom_prompt is not None else (getattr(config, 'openai_live_custom_prompt', '') or '')),
               'early_stop_seconds': int(early_stop_seconds if early_stop_seconds is not None else (getattr(config, 'openai_live_early_stop_seconds', 0) or 0))}
    parent_budget = (max_session_seconds if max_session_seconds else (seconds + 60)) + 20

    pc_url = str(getattr(config, 'openai_live_pc_worker_url', '') or '').strip()
    pc_token = str(getattr(config, 'openai_live_pc_worker_token', '') or '').strip()
    if pc_url and pc_token:
        offline_until = _PC_OFFLINE_UNTIL.get(pc_url, 0.0)
        if time.monotonic() < offline_until:
            LOGGER.info('OpenAI Live (%s): PC worker recently unreachable; using Home Assistant Green directly.',
                        session_id)
            live._update_live_session(session_id, last_stage='worker=green_fallback (640px/5fps)')
        else:
            pc_request = {k: v for k, v in request.items() if k not in ('ha_token', 'ha_url')}
            try:
                result = asyncio.run(_run_pc_worker_async(
                    pc_url, pc_token, pc_request, key, ha_client, control_state, config,
                    speak, all_speakers, session_id, item_queue, command_queue, live, parent_budget
                ))
                _PC_OFFLINE_UNTIL.pop(pc_url, None)
                return result
            except _PCWorkerUnavailable as exc:
                _PC_OFFLINE_UNTIL[pc_url] = time.monotonic() + _PC_OFFLINE_BACKOFF_SECONDS
                LOGGER.info('OpenAI Live (%s): PC worker unavailable (%s); falling back to Home Assistant Green.',
                            session_id, exc)
                live._update_live_session(session_id, last_stage='worker=green_fallback (640px/5fps)')

    env = os.environ.copy()
    env['PYTHONPATH'] = '/opt/viper-openai-webrtc:/app'
    process = subprocess.Popen(['python3', '-m', 'viper_core.openai_live_worker'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1, env=env)
    messages = queue.Queue()
    speaker = None
    remote_session_id = ''
    close_confirmed = False
    state_summary = {}

    def read_messages():
        try:
            for line in process.stdout:
                try:
                    messages.put(json.loads(line))
                except ValueError:
                    messages.put({'type': 'error', 'message': 'Live media returned an invalid response.'})
        finally:
            messages.put({'type': 'eof'})

    threading.Thread(target=read_messages, daemon=True).start()
    finished = False
    try:
        process.stdin.write(json.dumps(request) + '\n')
        process.stdin.flush()
        request.clear()
        deadline = time.monotonic() + parent_budget
        while time.monotonic() < deadline:
            try:
                command = command_queue.get_nowait()
                process.stdin.write(json.dumps(command) + '\n')
                process.stdin.flush()
            except queue.Empty:
                pass
            except (BrokenPipeError, OSError):
                pass
            try:
                message = messages.get(timeout=.1)
            except queue.Empty:
                continue
            if message.get('type') == 'state':
                state_update = message.get('state') or {}
                state_summary.update(state_update)
                if state_update.get('openai_close_confirmed'):
                    close_confirmed = True
                if state_update.get('last_stage'):
                    LOGGER.info('OpenAI Live (%s): %s', session_id, state_update['last_stage'])
                live._update_live_session(session_id, **state_update)
            elif message.get('type') == 'remote_session':
                remote_session_id = message.get('session_id') or ''
                state_summary['remote_session_created'] = bool(remote_session_id)
            elif message.get('type') == 'event':
                event = message.get('event') or {}
                speaker = _dispatch_audio_event(
                    event, speak, control_state, ha_client, config, all_speakers,
                    item_queue, session_id, live, speaker
                )
            elif message.get('type') == 'finished':
                finished = True
                break
            elif message.get('type') == 'error':
                raise RuntimeError(message.get('message') or 'Live media connection failed.')
            elif message.get('type') == 'eof':
                break
        if not finished:
            raise RuntimeError('OpenAI Live media worker ended before completion.')
        return state_summary
    finally:
        if speaker:
            speaker.close()
        if process.poll() is None:
            try:
                process.stdin.write('{"command":"stop"}\n')
                process.stdin.flush()
                process.wait(timeout=8)
            except (subprocess.TimeoutExpired, BrokenPipeError, OSError):
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        if remote_session_id and not close_confirmed:
            from .openai_live import close_sideband
            close_confirmed = asyncio.run(close_sideband(key, remote_session_id))
            state_summary['openai_close_confirmed'] = close_confirmed
            live._update_live_session(session_id, openai_close_confirmed=close_confirmed)
        elif remote_session_id and 'openai_close_confirmed' not in state_summary:
            state_summary['openai_close_confirmed'] = close_confirmed
            live._update_live_session(session_id, openai_close_confirmed=close_confirmed)
        for stream in (process.stdin, process.stdout):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass
