"""Persistent Hatch device shadow connection."""
import asyncio
import copy
import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
import re

LOGGER = logging.getLogger(__name__)
BACKUP_PATH = Path('/data/hatch-routines-before-edit.json')
DEFAULT_CONFIRM_TIMEOUT = 4.0
CHARGING_LABELS = {
    0: 'Not charging (on battery)',
    3: 'Charging (plugged in)',
    5: 'Charging (on base)',
}


def charging_label(status):
    if status is None:
        return 'Unavailable'
    return CHARGING_LABELS.get(status, f'Status {status}')


def _resolve_sound_name(device, catalog):
    sound_id = getattr(device, 'sound_id', None)
    if sound_id in (None, 0, 19998):
        return 'None'
    for item in getattr(device, 'sounds', []) or []:
        if item.get('id') == sound_id and item.get('title'):
            return str(item['title']).strip()
    for item in (catalog or {}).get('sounds') or []:
        if item.get('id') == sound_id and item.get('name'):
            return str(item['name']).strip()
    for item in (catalog or {}).get('tracks') or []:
        if item.get('id') == sound_id and item.get('name'):
            channel = item.get('channel')
            return f"{item['name']} ({channel})" if channel else str(item['name'])
    return f'Sound {sound_id}'


def _resolve_favorite_name(device, routines=None):
    if getattr(device, 'current_playing', 'none') != 'routine':
        return None
    current_id = getattr(device, 'current_id', 0)
    if not current_id:
        return None
    for fav in device.favorite_names() if hasattr(device, 'favorite_names') else []:
        if str(fav).endswith(f'-{current_id}'):
            return str(fav).rsplit('-', 1)[0]
    for routine in routines or []:
        if routine.get('id') == current_id and routine.get('name'):
            return str(routine['name'])
    return f'Routine {current_id}'


def _command_matches(device, action, value, brightness=None, fav_id=None):
    if action == 'off':
        return not getattr(device, 'is_on', True)
    if action == 'sound_off':
        return not getattr(device, 'is_playing', True)
    if action == 'light_off':
        return not getattr(device, 'is_light_on', True)
    if action == 'volume':
        return getattr(device, 'volume', None) == value
    if action == 'toddler_lock':
        return getattr(device, 'toddler_lock', None) == (value == 'on')
    if action == 'clock':
        return bool(getattr(device, 'is_clock_on', False)) and getattr(device, 'clock', None) == value
    if action == 'clock_off':
        return not getattr(device, 'is_clock_on', True)
    if action == 'sound':
        return getattr(device, 'sound_id', None) == value
    if action == 'favorite':
        return getattr(device, 'current_playing', None) == 'routine' and (
            fav_id is None or getattr(device, 'current_id', None) == fav_id
        )
    if action == 'color':
        return (
            bool(getattr(device, 'is_light_on', False))
            and getattr(device, 'color_id', None) == 9999
            and (brightness is None or getattr(device, 'brightness', None) == brightness)
        )
    if action == 'dynamic_light':
        return (
            bool(getattr(device, 'is_light_on', False))
            and getattr(device, 'color_id', None) == value
            and (brightness is None or getattr(device, 'brightness', None) == brightness)
        )
    return False


def _confirmed_message(action, value, brightness=None, label=None):
    if action == 'off':
        return 'Device confirmed off.'
    if action == 'sound_off':
        return 'Sound confirmed off.'
    if action == 'light_off':
        return 'Light confirmed off.'
    if action == 'volume':
        return f'Volume confirmed at {value}%.'
    if action == 'toddler_lock':
        return f'Toddler lock confirmed {value}.'
    if action == 'clock':
        return f'Clock brightness confirmed at {value}%.'
    if action == 'clock_off':
        return 'Clock confirmed off.'
    if action == 'sound':
        return f'Sound confirmed: {label or value}.'
    if action == 'favorite':
        return f'Favorite confirmed: {label or value}.'
    if action == 'color':
        return f'Light confirmed on at {brightness}%.'
    if action == 'dynamic_light':
        return f'Dynamic light confirmed: {label or value} at {brightness}%.'
    return 'Change confirmed by reported state.'


def backup_routines(schedules, path=BACKUP_PATH):
    """Create a private, non-overwriting reference to the cloud records."""
    if path.exists():
        return False
    data = json.dumps(schedules, ensure_ascii=True, indent=2).encode('utf-8')
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return True


def _merge_shadow_doc(existing, patch):
    """Deep-merge an AWS IoT shadow update, deleting keys set to None."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    merged = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_shadow_doc(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _shadow_has_stale_series(shadow):
    """Return True if AWS IoT shadow desired or delta still holds current.color.series."""
    if not isinstance(shadow, dict):
        return False
    for section in ('desired', 'delta'):
        color = ((shadow.get(section) or {}).get('current') or {}).get('color')
        if isinstance(color, dict) and color.get('series') is not None:
            return True
    return False


def catalog_light_color(effect, brightness):
    """Encode a catalog light without writing an unsupported shadow `series` array."""
    rgba = effect.get('color')
    if (not isinstance(rgba, str) or not re.fullmatch(r'[0-9A-Fa-f]{8}', rgba)
            or type(effect.get('id')) is not int or type(brightness) is not int
            or not 0 <= brightness <= 100):
        raise ValueError('Invalid catalog light.')
    channels = [int(rgba[n:n + 2], 16) * 257 for n in (0, 2, 4, 6)]
    color = dict(zip(('r', 'g', 'b', 'w'), channels))
    color.update(id=effect['id'], i=round(brightness * 65535 / 100))
    if effect.get('kind') in ('dynamic', 'narrative'):
        series = effect.get('series')
        if not isinstance(series, list) or len(series) > 20:
            raise ValueError('This light animation is unavailable. Refresh the Hatch catalog.')
        frames = []
        for frame in series:
            if not isinstance(frame, dict):
                raise ValueError('Invalid light animation frame.')
            value, duration = frame.get('color'), frame.get('duration')
            if (not isinstance(value, str) or not re.fullmatch(r'[0-9A-Fa-f]{8}', value)
                    or type(duration) is not int or not 0 <= duration <= 86400):
                raise ValueError('Invalid light animation frame.')
            channels = [int(value[n:n + 2], 16) * 257 for n in (0, 2, 4, 6)]
            frames.append(dict(zip(('r', 'g', 'b', 'w'), channels), duration=duration))
        if frames:
            color.update({key: frames[0][key] for key in ('r', 'g', 'b', 'w')})
    return color


def set_dynamic_light(device, effect, brightness):
    """Send a catalog dynamic light without leaving a stuck `series` array in shadow desired."""
    if effect.get('kind') != 'dynamic' or type(brightness) is not int or not 1 <= brightness <= 100:
        raise ValueError('Invalid dynamic light.')
    color = catalog_light_color(effect, brightness)
    color.update(until='indefinite', duration=0, series=None)
    current = {'color': color}
    if device.current_playing == 'none':
        current.update(srId=0, step=0, playing='remote')
    device._update({'current': current})


def set_solid_light(device, color_hex, brightness):
    """Set a solid color and purge any stale `series` key from AWS IoT shadow desired."""
    color = catalog_light_color({'id': 9999, 'kind': 'solid', 'color': color_hex + '00'}, brightness)
    color.update(until='indefinite', duration=0, series=None)
    current = {'color': color}
    if device.current_playing == 'none':
        current.update(srId=0, step=0, playing='remote')
    device._update({'current': current})


def build_routine_payload(entries, mac, request, catalog=None):
    """Build a flex playlist from current Hatch records, never client-supplied metadata."""
    if not isinstance(request.get('enabled'), bool):
        raise ValueError('Choose whether the routine is enabled.')
    clock = request.get('time')
    if not isinstance(clock, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', clock):
        raise ValueError('Enter a valid start time.')
    days = request.get('days')
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 127:
        raise ValueError('Choose at least one day.')
    steps = request.get('steps')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError('A routine must have between 1 and 12 steps.')
    target_id = request.get('routine_id')
    by_id = {item.get('id'): item for item in entries if isinstance(item, dict)}
    catalog = catalog or {'sounds': [], 'colors': [], 'channels': []}
    creating = target_id is None
    if creating:
        template = next((x for x in entries if x.get('type') == 'flex' and x.get('startTime')), None)
        if not template:
            template = next((x for x in entries if x.get('type') == 'flex' and x.get('steps')), None)
        if not template:
            raise ValueError('No compatible Hatch step is available to build a schedule.')
    else:
        template = by_id.get(target_id)
        if (not template or template.get('type') != 'flex' or not template.get('startTime')
                or not template.get('daysOfWeek') or template.get('sleepScene')
                or any(template.get('button' + str(n)) for n in range(3))):
            raise ValueError('That routine cannot be edited here. Refresh the list and try again.')
    routine = copy.deepcopy(template)
    if creating:
        routine['id'] = 0
        routine['name'] = 'Kid Routine'
        routine['active'] = True
        routine['sleepScene'] = False
        routine['followBySleepScene'] = False
        for key in ('button0', 'button1', 'button2'):
            routine[key] = False
        routine['endTime'] = None
        routine['displayOrder'] = max((x.get('displayOrder') or 0 for x in entries), default=0) + 1
        for key in ('lineageKey', 'appRoutineId', 'sunriseAlarm'):
            routine.pop(key, None)
    if 'name' in request:
        routine['name'] = validate_routine_name(request['name'])
    routine['macAddress'] = mac
    routine['enabled'] = request['enabled']
    date = str(template.get('startTime') or datetime.now().strftime('%Y-%m-%d'))[:10]
    routine['startTime'] = date + ' ' + clock + ':00'
    routine['daysOfWeek'] = days
    used = set()
    output = []
    for index, spec in enumerate(steps):
        if not isinstance(spec, dict):
            raise ValueError('Invalid step.')
        source = by_id.get(spec.get('source_routine'))
        step = next((s for s in (source or {}).get('steps', []) if s.get('id') == spec.get('source_step')), None)
        if not step or not isinstance(step.get('sound'), dict) or not isinstance(step.get('color'), dict):
            raise ValueError('A step preset is no longer available. Refresh routines.')
        duration, volume, brightness = spec.get('minutes'), spec.get('volume'), spec.get('brightness')
        if any(isinstance(x, bool) or not isinstance(x, int) for x in (duration, volume, brightness)) or not 0 <= duration <= 1440 or not 0 <= volume <= 100 or not 0 <= brightness <= 100:
            raise ValueError('Check the step duration, volume and brightness.')
        channel = None
        if spec.get('sound_channel') is not None:
            channel = next((x for x in catalog.get('channels', []) if x['id'] == spec['sound_channel']), None)
            if not channel:
                raise ValueError('That channel is not available in the free Hatch catalog.')
        track_ends = bool(channel and channel['channel_type'] == 'fixedDuration') or (
            spec.get('sound_catalog') is None and channel is None and step.get('type') == 'listen'
            and step['sound'].get('until') == 'untilTrackEnds' and duration == 0)
        if duration == 0 and not track_ends and index < len(steps) - 1:
            raise ValueError('Only the last step can have an indefinite duration.')
        step = copy.deepcopy(step)
        color_routine = by_id.get(spec.get('color_routine', spec.get('source_routine')))
        color_step_id = spec.get('color_step', spec.get('source_step'))
        color_step = next((s for s in (color_routine or {}).get('steps', []) if s.get('id') == color_step_id), None)
        if not color_step or not isinstance(color_step.get('color'), dict):
            raise ValueError('A light preset is no longer available. Refresh routines.')
        step['color'] = copy.deepcopy(color_step['color'])
        if spec.get('sound_catalog') is not None:
            sound = next((x for x in catalog['sounds'] if x['id'] == spec['sound_catalog']), None)
            if not sound:
                raise ValueError('That sound is not available in the Hatch catalog.')
            step['sound'].update(id=sound['id'], contentfulId=sound['contentful_id'])
            step['type'] = 'basic'
            step['name'] = sound['name']
        if channel:
            step['sound'].update(id=channel['id'], contentfulId=channel['contentful_id'])
            step['type'] = 'listen'
            step['name'] = channel['name']
        if spec.get('color_catalog') is not None:
            color = next((x for x in catalog['colors'] if x['id'] == spec['color_catalog']), None)
            if not color:
                raise ValueError('That light is not available in the Hatch catalog.')
            step['color'].update(catalog_light_color(color, spec.get('brightness', 50)),
                                 contentfulId=color['contentful_id'])
            step['respectColorUrl'] = False
        for key, component in (('sound_on', 'sound'), ('light_on', 'color')):
            if key in spec:
                if not isinstance(spec[key], bool):
                    raise ValueError('Invalid sound or light setting.')
                step[component]['ignore'] = not spec[key]
        identity = (spec.get('source_routine'), spec.get('source_step'))
        if creating or identity[0] != target_id or identity in used:
            step['id'] = 0
            for key in ('appStepId', 'mixId'):
                step.pop(key, None)
        used.add(identity)
        step_on = spec.get('step_on', True)
        if not isinstance(step_on, bool):
            raise ValueError('Invalid step enabled setting.')
        step['enabled'] = request['enabled'] and step_on
        for component in ('sound', 'color'):
            step[component]['duration'] = 0 if track_ends else duration * 60
            step[component]['until'] = 'untilTrackEnds' if track_ends else ('duration' if duration else 'indefinite')
        step['sound']['v'] = round(volume * 65535 / 100)
        step['color']['i'] = round(brightness * 65535 / 100)
        output.append(step)
    routine['steps'] = output
    return routine


def validate_routine_name(name):
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 80):
        raise ValueError('Enter a routine name between 1 and 80 characters.')
    name = name.strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError('Routine names cannot contain control characters.')
    return name


class HatchControl:
    def __init__(self, options_path=Path('/data/options.json')):
        self.options_path = options_path
        self.lock = threading.RLock()
        self.state_condition = threading.Condition(self.lock)
        self.command_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.confirm_timeout = DEFAULT_CONFIRM_TIMEOUT
        self.connected = False
        self.devices = []
        self.routines = {}
        self.loop = None
        self.api = None
        self.auth_token = None
        self.credentials = None
        self.routine_future = None
        self.routine_async_lock = None
        self.reconnect_event = None
        self.catalog = {'sounds': [], 'colors': [], 'channels': [], 'tracks': []}
        self.last_shadow_rejection = {}
        self.last_reported_at = {}
        self.last_shadow = {}
        self.thread = threading.Thread(target=self._run, name='hatch-connection', daemon=True)
        self.thread.start()

    def _run(self):
        delay = 30
        while not self.stop_event.is_set():
            try:
                asyncio.run(self._connect())
                delay = 30
            except Exception as exc:
                LOGGER.warning('Hatch connection failed (%s); retrying.', type(exc).__name__)
                self.stop_event.wait(delay)
                delay = min(delay * 2, 900)

    def _subscribe_shadow_rejections(self, devices):
        try:
            from awscrt import mqtt
            from awsiot import iotshadow
        except Exception:
            return
        for device in devices:
            shadow_client = getattr(device, 'shadow_client', None)
            thing_name = getattr(device, 'thing_name', None)
            if shadow_client is None or not thing_name:
                continue
            device_id = self._id(device)

            def _make_handler(dev_id):
                def _on_rejected(response):
                    code = getattr(response, 'code', None)
                    message = str(getattr(response, 'message', '') or 'Shadow update rejected.')
                    with self.lock:
                        self.last_shadow_rejection[dev_id] = {
                            'code': code,
                            'message': message,
                            'timestamp': int(time.time()),
                        }
                        cond = getattr(self, 'state_condition', None)
                        if cond is not None:
                            cond.notify_all()
                    LOGGER.warning('Hatch shadow update rejected (code=%s): %s', code, message)
                return _on_rejected

            try:
                future, topic = shadow_client.subscribe_to_update_shadow_rejected(
                    request=iotshadow.UpdateShadowSubscriptionRequest(thing_name=thing_name),
                    qos=mqtt.QoS.AT_LEAST_ONCE,
                    callback=_make_handler(device_id),
                )
                future.result(timeout=10)
                if hasattr(device, '_subscribed_topics') and isinstance(device._subscribed_topics, list):
                    device._subscribed_topics.append(topic)
            except Exception as exc:
                LOGGER.warning('Hatch shadow-rejection subscription failed (%s).', type(exc).__name__)

    async def _refresh_devices_after_resume(self, devices, reconnect_event):
        for attempt in range(3):
            if self.stop_event.is_set():
                return
            failed = False
            for device in devices:
                device.document_version = -1
                try:
                    await asyncio.to_thread(device.refresh)
                except Exception as exc:
                    LOGGER.warning('Hatch shadow refresh after resume failed (%s).', type(exc).__name__)
                    failed = True
            if not failed:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not self.stop_event.is_set():
                    if all(getattr(device, 'document_version', -1) >= 0 for device in devices):
                        with self.lock:
                            self.connected = True
                        LOGGER.info('Hatch shadow state restored after MQTT resume.')
                        return
                    await asyncio.sleep(0.2)
            await asyncio.sleep(2 * (attempt + 1))
        LOGGER.warning('Hatch shadow refresh did not recover after MQTT resume; scheduling reconnect.')
        reconnect_event.set()

    async def _connect(self):
        from aiohttp import ClientSession, ClientTimeout
        from hatch_rest_api.util_bootstrap import get_rest_devices
        logging.getLogger('hatch_rest_api').setLevel(logging.CRITICAL)
        options = json.loads(self.options_path.read_text(encoding='utf-8'))
        email, password = options.get('hatch_email'), options.get('hatch_password')
        if not email or not password:
            self.stop_event.wait(60)
            return
        connection = None
        devices = []
        reconnect_event = asyncio.Event()
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            try:
                def interrupted(*args, **kwargs):
                    error = kwargs.get('error') if 'error' in kwargs else (args[1] if len(args) > 1 else None)
                    with self.lock:
                        self.connected = False
                    LOGGER.warning('Hatch MQTT connection interrupted (%s).', type(error).__name__ if error is not None else 'unknown')

                def resumed(*args, **kwargs):
                    session_present = kwargs.get('session_present') if 'session_present' in kwargs else (args[2] if len(args) > 2 else None)
                    LOGGER.info('Hatch MQTT connection resumed (session_present=%s); refreshing shadow state.', session_present)
                    with self.lock:
                        self.connected = False
                        loop = self.loop
                    if loop is not None and not loop.is_closed():
                        asyncio.run_coroutine_threadsafe(
                            self._refresh_devices_after_resume(list(devices), reconnect_event),
                            loop,
                        )

                api, connection, devices, expiry = await get_rest_devices(email, password, client_session=session,
                    on_connection_interrupted=interrupted, on_connection_resumed=resumed)
                device_callbacks = []
                for device in devices:
                    dev_id = self._id(device)

                    def _make_shadow_wrapper(dev, target_id):
                        orig_get = getattr(dev, '_on_get_shadow_accepted', None)
                        orig_upd = getattr(dev, '_on_update_shadow_accepted', None)

                        def _record(kind, response):
                            state = getattr(response, 'state', None)
                            meta = getattr(response, 'metadata', None)
                            with self.lock:
                                entry = dict(self.last_shadow.get(target_id) or {})
                                entry.update({
                                    'kind': kind,
                                    'version': getattr(response, 'version', None),
                                    'timestamp': getattr(response, 'timestamp', None),
                                    'received_at': int(time.time()),
                                })
                                if state is not None:
                                    desired_patch = getattr(state, 'desired', None)
                                    reported_patch = getattr(state, 'reported', None)
                                    delta_patch = getattr(state, 'delta', None)
                                    if kind == 'get':
                                        entry['desired'] = copy.deepcopy(desired_patch)
                                        entry['reported'] = copy.deepcopy(reported_patch)
                                        entry['delta'] = copy.deepcopy(delta_patch)
                                    else:
                                        if desired_patch is not None:
                                            entry['desired'] = _merge_shadow_doc(entry.get('desired'), desired_patch)
                                            desired_color = ((desired_patch.get('current') or {}).get('color')
                                                             if isinstance(desired_patch, dict) else None)
                                            if isinstance(desired_color, dict) and 'series' in desired_color and desired_color['series'] is None:
                                                delta_color = ((entry.get('delta') or {}).get('current') or {}).get('color')
                                                if isinstance(delta_color, dict):
                                                    delta_color.pop('series', None)
                                        if reported_patch is not None:
                                            entry['reported'] = _merge_shadow_doc(entry.get('reported'), reported_patch)
                                        if delta_patch is not None:
                                            entry['delta'] = copy.deepcopy(delta_patch)
                                if meta is not None:
                                    entry['metadata'] = {
                                        'desired': getattr(meta, 'desired', None),
                                        'reported': getattr(meta, 'reported', None),
                                    }
                                self.last_shadow[target_id] = entry

                        if callable(orig_get):
                            def _wrapped_get(response):
                                _record('get', response)
                                return orig_get(response)
                            dev._on_get_shadow_accepted = _wrapped_get
                        if callable(orig_upd):
                            def _wrapped_upd(response):
                                _record('update', response)
                                return orig_upd(response)
                            dev._on_update_shadow_accepted = _wrapped_upd

                    _make_shadow_wrapper(device, dev_id)
                    if hasattr(device, 'refresh'):
                        try:
                            await asyncio.to_thread(device.refresh)
                        except Exception:
                            pass

                    def _make_update_cb(target_id):
                        def _on_update():
                            with self.lock:
                                self.last_reported_at[target_id] = int(time.time())
                                cond = getattr(self, 'state_condition', None)
                                if cond is not None:
                                    cond.notify_all()
                        return _on_update

                    if hasattr(device, 'register_callback'):
                        cb = _make_update_cb(dev_id)
                        device.register_callback(cb)
                        device_callbacks.append((device, cb))
                    if getattr(device, 'document_version', -1) >= 0:
                        with self.lock:
                            self.last_reported_at[dev_id] = int(time.time())
                await asyncio.to_thread(self._subscribe_shadow_rejections, devices)
                with self.lock:
                    self.devices = devices
                    self.connected = True
                    self.loop = asyncio.get_running_loop()
                    self.api = api
                    self.credentials = (email, password)
                    self.routine_async_lock = asyncio.Lock()
                    self.reconnect_event = reconnect_event
                LOGGER.info('Hatch connected (%d device(s)).', len(devices))
                try:
                    await self._refresh_routines()
                except Exception as exc:
                    LOGGER.warning('Hatch routine discovery failed (%s).', type(exc).__name__)
                try:
                    await self._refresh_catalog(session)
                except Exception as exc:
                    LOGGER.warning('Hatch catalog discovery failed (%s).', type(exc).__name__)
                try:
                    expires = expiry.timestamp() if hasattr(expiry, 'timestamp') else float(expiry)
                except (TypeError, ValueError):
                    expires = time.time() + 3300
                while not self.stop_event.is_set() and not reconnect_event.is_set() and time.time() < expires - 120:
                    await asyncio.sleep(1)
                if not self.stop_event.is_set():
                    LOGGER.info('Hatch rotating AWS IoT connection (%s).',
                                'reconnect requested' if reconnect_event.is_set() else 'scheduled credential refresh')
            finally:
                for device, cb in locals().get('device_callbacks', []):
                    if hasattr(device, 'remove_callback'):
                        try: device.remove_callback(cb)
                        except Exception: pass
                with self.lock:
                    self.connected = False
                    self.devices = []
                    self.routines = {}
                    self.loop = None
                    self.api = None
                    self.auth_token = None
                    self.credentials = None
                    self.routine_async_lock = None
                    self.reconnect_event = None
                    self.catalog = {'sounds': [], 'colors': [], 'channels': [], 'tracks': []}
                for device in devices:
                    try: await asyncio.to_thread(device.unsubscribe)
                    except Exception: LOGGER.warning('Hatch unsubscribe failed.')
                if connection:
                    try: await asyncio.to_thread(lambda: connection.disconnect().result(timeout=5))
                    except Exception: LOGGER.warning('Hatch disconnect failed.')

    @staticmethod
    def _id(device):
        return hashlib.sha256(str(device.mac).encode()).hexdigest()[:16]

    async def _refresh_routines(self):
        with self.lock:
            routine_lock = self.routine_async_lock
        if routine_lock is None:
            raise RuntimeError('Hatch connection is unavailable')
        async with routine_lock:
            await self._fetch_routines()

    async def _fetch_routines(self):
        with self.lock:
            api, token, credentials = self.api, self.auth_token, self.credentials
            devices = list(self.devices)
        if api is None or not credentials:
            raise RuntimeError('Hatch connection is unavailable')
        if not token:
            token = await api.login(*credentials)
            with self.lock:
                if self.api is api:
                    self.auth_token = token
        schedules = {}
        for device in devices:
            entries = await api.scheduled_routines(token, device.mac)
            schedules[self._id(device)] = [
                {key: entry.get(key) for key in ('id', 'type', 'name', 'enabled', 'active', 'startTime', 'endTime', 'daysOfWeek', 'steps', 'sleepScene', 'button0', 'button1', 'button2')}
                for entry in entries if isinstance(entry, dict)
            ]
        with self.lock:
            if self.api is api:
                self.routines = schedules

    async def _refresh_catalog(self, session):
        from hatch_rest_api.contentful import Contentful
        query = '''query { soundCollection(limit: 1000, where: {title_exists: true, hatchId_gt: 0, hidden: false, tier: "free", devices: {devCode_in: ["riot", "riotPlus"]}}) { items { title hatchId sys { id } wavFile { url } } } colorCollection(limit: 100, where: {title_exists: true, hatchId_gt: 0, hidden: false, tier: "free", devices: {devCode_in: ["riot", "riotPlus"]}}) { items { title hatchId color lightType sys { id } seriesCollection(limit: 20) { total items { color duration } } } } channelCollection(limit: 50, where: {title_exists: true, hatchId_gt: 0, hidden: false, tier: "free", devices: {devCode_in: ["riot", "riotPlus"]}}) { items { title hatchId channelType audioType sys { id } tracksCollection(limit: 100) { items { title hatchId tier hidden mp3File { url } } } } } }'''
        result = await Contentful(client_session=session).graphql_query(query=query)
        sounds = [{'id': x['hatchId'], 'name': x['title'], 'contentful_id': x['sys']['id'], 'wav_url': x['wavFile']['url']}
                  for x in result['soundCollection']['items'] if x.get('wavFile') and x['wavFile'].get('url')]
        colors = [{'id': x['hatchId'], 'name': x['title'], 'contentful_id': x['sys']['id'], 'color': x['color'], 'kind': x.get('lightType') or 'timed',
                   'series': (x.get('seriesCollection') or {}).get('items', [])}
                  for x in result['colorCollection']['items'] if (x.get('lightType') in ('solid', 'dynamic', 'narrative') or x.get('hatchId') in (306, 307))
                  and (x.get('seriesCollection') or {}).get('total', 0) <= 20
                  and isinstance(x.get('color'), str) and re.fullmatch(r'[0-9A-Fa-f]{8}', x['color']) and x['hatchId'] != 9999]
        channels = [{'id': x['hatchId'], 'name': x['title'], 'contentful_id': x['sys']['id'],
                     'channel_type': x['channelType'], 'audio_type': x.get('audioType')}
                    for x in result['channelCollection']['items'] if x.get('channelType') in ('fixedDuration', 'adjustableDuration')]
        tracks = [{'id': t['hatchId'], 'name': t['title'], 'channel': x['title'], 'mp3_url': t['mp3File']['url']}
                  for x in result['channelCollection']['items'] for t in (x.get('tracksCollection') or {}).get('items', [])
                  if t and t.get('tier') == 'free' and not t.get('hidden') and t.get('hatchId') and t.get('title')
                  and t.get('mp3File') and t['mp3File'].get('url')]
        with self.lock:
            self.catalog = {'sounds': sorted(sounds, key=lambda x: x['name'].casefold()),
                            'colors': sorted(colors, key=lambda x: x['name'].casefold()),
                            'channels': sorted(channels, key=lambda x: x['name'].casefold()),
                            'tracks': sorted(tracks, key=lambda x: x['name'].casefold())}

    def refresh_routines(self):
        with self.lock:
            loop = self.loop
            if not self.connected or loop is None:
                return {'ok': False, 'message': 'Hatch is not connected.'}
            if self.routine_future is not None and not self.routine_future.done():
                return {'ok': False, 'message': 'A routine refresh is already running.'}
            self.routine_future = asyncio.run_coroutine_threadsafe(self._refresh_routines(), loop)
            future = self.routine_future
        try:
            future.result(timeout=30)
            return {'ok': True, 'message': 'Hatch routines refreshed.'}
        except Exception as exc:
            LOGGER.warning('Hatch routine refresh failed (%s).', type(exc).__name__)
            return {'ok': False, 'message': 'Could not refresh Hatch routines. Try again later.'}

    async def _save_routine(self, payload):
        with self.lock:
            routine_lock, api, token = self.routine_async_lock, self.api, self.auth_token
            catalog = copy.deepcopy(self.catalog)
            device = self._find_device_locked(payload.get('device'))
        if not routine_lock or not api or not token or not device or not device.is_online:
            raise ValueError('Hatch is offline or routines have not been refreshed.')
        async with routine_lock:
            entries = await api.scheduled_routines(token, device.mac)
            try:
                backup_routines({self._id(device): entries})
            except OSError as exc:
                LOGGER.warning('Could not write Hatch routine backup (%s).', type(exc).__name__)
            data = build_routine_payload(entries, device.mac, payload, catalog)
            headers = {'X-HatchBaby-Auth': token}
            # Never retry a write: a lost response may still mean Hatch applied it.
            async with api.api_session.post('https://data.hatchbaby.com/service/app/routine/v2/createOrEdit', json=data, headers=headers) as response:
                result = await response.json()
                if response.status != 200 or result.get('status') != 'success':
                    raise RuntimeError('Hatch did not accept the routine.')
            result = result.get('payload') or {}
            new_id = (result.get('item') or {}).get('id')
            if result.get('confirmDataVersion'):
                if not result.get('dataVersion'):
                    raise RuntimeError('Hatch did not return a confirmation version.')
                await api.confirm_data_version(token, device.mac, result['dataVersion'], success=True, return_all_routines=True)
            await self._fetch_routines()
            with self.lock:
                found = next((r for r in self.routines.get(self._id(device), []) if r.get('id') == new_id), None)
            if (not found or found.get('name') != data.get('name') or found.get('enabled') != data['enabled']
                    or found.get('daysOfWeek') != data['daysOfWeek']
                    or str(found.get('startTime'))[:16] != data['startTime'][:16]
                    or len(found.get('steps') or []) != len(data['steps'])):
                raise RuntimeError('The saved routine could not be verified.')
            for actual, desired in zip(found['steps'], data['steps']):
                for component in ('sound', 'color'):
                    keys = ('id', 'duration', 'until', 'ignore', 'v' if component == 'sound' else 'i')
                    if any(actual.get(component, {}).get(key) != desired[component].get(key)
                           for key in keys):
                        raise RuntimeError('A saved step could not be verified.')
            return new_id

    async def _toggle_routine(self, payload):
        enabled = payload.get('enabled')
        routine_id = payload.get('routine_id')
        if not isinstance(enabled, bool) or isinstance(routine_id, bool) or not isinstance(routine_id, int):
            raise ValueError('Invalid routine toggle request.')
        with self.lock:
            routine_lock, api, token = self.routine_async_lock, self.api, self.auth_token
            device = self._find_device_locked(payload.get('device'))
        if not routine_lock or not api or not token or not device or not device.is_online:
            raise ValueError('Hatch is offline or routines have not been refreshed.')
        async with routine_lock:
            entries = await api.scheduled_routines(token, device.mac)
            try:
                backup_routines({self._id(device): entries})
            except OSError as exc:
                LOGGER.warning('Could not write Hatch routine backup (%s).', type(exc).__name__)
            target = next((item for item in entries if isinstance(item, dict) and item.get('id') == routine_id), None)
            if (not target or target.get('type') != 'flex' or not target.get('startTime')
                    or not target.get('daysOfWeek') or target.get('sleepScene')
                    or any(target.get('button' + str(n)) for n in range(3))):
                raise ValueError('That routine cannot be toggled here. Refresh routines and try again.')
            data = copy.deepcopy(target)
            data['macAddress'] = device.mac
            data['enabled'] = enabled
            data['active'] = True
            for step in data.get('steps') or []:
                if isinstance(step, dict):
                    step['enabled'] = enabled
            for key in ('lineageKey', 'createdAt', 'updatedAt', 'nextStartTime', 'appId'):
                data.pop(key, None)
            headers = {'X-HatchBaby-Auth': token}
            async with api.api_session.post('https://data.hatchbaby.com/service/app/routine/v2/createOrEdit', json=data, headers=headers) as response:
                result = await response.json()
                if response.status != 200 or result.get('status') != 'success':
                    raise RuntimeError('Hatch did not accept the routine update.')
            result = result.get('payload') or {}
            saved_id = (result.get('item') or {}).get('id', routine_id)
            if result.get('confirmDataVersion'):
                if not result.get('dataVersion'):
                    raise RuntimeError('Hatch did not return a confirmation version.')
                await api.confirm_data_version(token, device.mac, result['dataVersion'], success=True, return_all_routines=True)
            await self._fetch_routines()
            with self.lock:
                found = next((r for r in self.routines.get(self._id(device), []) if r.get('id') == saved_id), None)
            if not found or found.get('enabled') != enabled:
                raise RuntimeError('The routine toggle could not be verified.')
            return enabled

    async def _rename_routine(self, payload):
        routine_id = payload.get('routine_id')
        name = validate_routine_name(payload.get('name'))
        if isinstance(routine_id, bool) or not isinstance(routine_id, int):
            raise ValueError('Invalid routine rename request.')
        with self.lock:
            routine_lock, api, token = self.routine_async_lock, self.api, self.auth_token
            device = self._find_device_locked(payload.get('device'))
        if not routine_lock or not api or not token or not device or not device.is_online:
            raise ValueError('Hatch is offline or routines have not been refreshed.')
        async with routine_lock:
            entries = await api.scheduled_routines(token, device.mac)
            target = next((item for item in entries if isinstance(item, dict) and item.get('id') == routine_id), None)
            if (not target or target.get('type') != 'flex' or not target.get('startTime')
                    or not target.get('daysOfWeek') or target.get('sleepScene')
                    or any(target.get('button' + str(n)) for n in range(3))):
                raise ValueError('That routine cannot be renamed here. Refresh routines and try again.')
            if target.get('name') == name:
                return name
            try:
                backup_routines({self._id(device): entries})
            except OSError as exc:
                LOGGER.warning('Could not write Hatch routine backup (%s).', type(exc).__name__)
            data = copy.deepcopy(target)
            data['macAddress'] = device.mac
            data['name'] = name
            for key in ('lineageKey', 'createdAt', 'updatedAt', 'nextStartTime', 'appId'):
                data.pop(key, None)
            async with api.api_session.post('https://data.hatchbaby.com/service/app/routine/v2/createOrEdit', json=data, headers={'X-HatchBaby-Auth': token}) as response:
                result = await response.json()
                if response.status != 200 or result.get('status') != 'success':
                    raise RuntimeError('Hatch did not accept the routine rename.')
            result = result.get('payload') or {}
            saved_id = (result.get('item') or {}).get('id')
            if isinstance(saved_id, bool) or not isinstance(saved_id, int):
                raise RuntimeError('Hatch did not return the renamed routine ID.')
            if result.get('confirmDataVersion'):
                if not result.get('dataVersion'):
                    raise RuntimeError('Hatch did not return a confirmation version.')
                await api.confirm_data_version(token, device.mac, result['dataVersion'], success=True, return_all_routines=True)
            await self._fetch_routines()
            with self.lock:
                found = next((r for r in self.routines.get(self._id(device), []) if r.get('id') == saved_id), None)
            preserved = ('enabled', 'active', 'startTime', 'endTime', 'daysOfWeek', 'sleepScene', 'button0', 'button1', 'button2')
            def comparable_steps(routine):
                return [{key: value for key, value in step.items() if key != 'id'}
                        for step in routine.get('steps') or []]
            if (not found or found.get('name') != name or any(found.get(key) != target.get(key) for key in preserved)
                    or comparable_steps(found) != comparable_steps(target)):
                raise RuntimeError('The renamed routine could not be verified.')
            return name

    def rename_routine(self, payload):
        with self.lock:
            if not self.connected or self.loop is None:
                return {'ok': False, 'message': 'Hatch is not connected.'}
            if self.routine_future is not None and not self.routine_future.done():
                return {'ok': False, 'message': 'A Hatch routine operation is already running.'}
            self.routine_future = asyncio.run_coroutine_threadsafe(self._rename_routine(payload), self.loop)
            future = self.routine_future
        try:
            name = future.result(timeout=30)
            return {'ok': True, 'confirmed': True, 'message': f'Routine renamed to {name} and verified with Hatch.'}
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        except Exception as exc:
            LOGGER.warning('Hatch routine rename failed (%s).', type(exc).__name__)
            return {'ok': False, 'message': 'Rename could not be verified. Refresh routines before trying again; Hatch may have saved it.'}

    def save_routine(self, payload):
        with self.lock:
            if not self.connected or self.loop is None:
                return {'ok': False, 'message': 'Hatch is not connected.'}
            if self.routine_future is not None and not self.routine_future.done():
                return {'ok': False, 'message': 'A Hatch routine operation is already running.'}
            self.routine_future = asyncio.run_coroutine_threadsafe(self._save_routine(payload), self.loop)
            future = self.routine_future
        try:
            new_id = future.result(timeout=30)
            return {'ok': True, 'message': 'Routine saved and verified with Hatch.', 'id': new_id}
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        except Exception as exc:
            LOGGER.warning('Hatch routine save failed (%s).', type(exc).__name__)
            return {'ok': False, 'message': 'Save could not be verified. Refresh routines before trying again; Hatch may have saved it.'}

    def toggle_routine(self, payload):
        with self.lock:
            if not self.connected or self.loop is None:
                return {'ok': False, 'message': 'Hatch is not connected.'}
            if self.routine_future is not None and not self.routine_future.done():
                return {'ok': False, 'message': 'A Hatch routine operation is already running.'}
            self.routine_future = asyncio.run_coroutine_threadsafe(self._toggle_routine(payload), self.loop)
            future = self.routine_future
        try:
            enabled = future.result(timeout=30)
            return {'ok': True, 'confirmed': True, 'message': f"Routine {'enabled' if enabled else 'disabled'} and verified with Hatch."}
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        except Exception as exc:
            LOGGER.warning('Hatch routine toggle failed (%s).', type(exc).__name__)
            return {'ok': False, 'message': 'Routine update could not be verified. Refresh routines before trying again.'}

    def reconnect(self):
        with self.lock:
            loop = getattr(self, 'loop', None)
            event = getattr(self, 'reconnect_event', None)
        if loop is None or event is None or loop.is_closed():
            return {'ok': False, 'message': 'Hatch connection is already reconnecting.'}
        loop.call_soon_threadsafe(event.set)
        LOGGER.info('Manual Hatch reconnect requested.')
        return {'ok': True, 'confirmed': False, 'message': 'Reconnecting to Hatch. Refresh in a few seconds.'}

    def _find_device_locked(self, target_id):
        if target_id == 'default' and len(self.devices) == 1:
            return self.devices[0]
        return next((d for d in self.devices if self._id(d) == target_id), None)

    def _device_status_locked(self, device, include_catalog=True):
        ready = self.connected and getattr(device, 'document_version', -1) >= 0
        device_id = self._id(device)
        item = {
            'id': device_id,
            'name': str(device.device_name),
            'ready': ready,
            'document_version': getattr(device, 'document_version', -1),
        }
        last_reported = getattr(self, 'last_reported_at', {}).get(device_id)
        if last_reported is not None:
            item['last_reported_at'] = last_reported
        rejection = getattr(self, 'last_shadow_rejection', {}).get(device_id)
        if rejection:
            item['last_shadow_rejection'] = dict(rejection)
        if ready and type(device).__name__ == 'RestIot':
            routines = self.routines.get(device_id)
            sound_name = _resolve_sound_name(device, self.catalog)
            favorite_name = _resolve_favorite_name(device, routines)
            favorites = device.favorite_names()
            charging = device.charging_status
            battery = device.battery_level
            item.update(
                online=device.is_online,
                power=device.is_on,
                volume=device.volume,
                sound_id=getattr(device, 'sound_id', None),
                sound_name=sound_name,
                current_playing=getattr(device, 'current_playing', 'none'),
                current_id=getattr(device, 'current_id', 0),
                favorite_name=favorite_name,
                default_favorite=favorites[0] if favorites else None,
                light=device.is_light_on,
                brightness=device.brightness,
                color_id=getattr(device, 'color_id', None),
                light_effect=next((c['name'] for c in self.catalog['colors'] if device.is_light_on and c['id'] == getattr(device, 'color_id', None) and c.get('kind') == 'dynamic'), None),
                color='#%02x%02x%02x' % (device.red, device.green, device.blue),
                battery=battery,
                charging=charging,
                charging_label=charging_label(charging),
                battery_low=bool(battery is not None and battery <= 20 and charging == 0),
                firmware=device.firmware_version,
                toddler_lock=device.toddler_lock,
                toddler_lock_mode=device.toddler_lock_mode,
                clock=device.clock,
                clock_on=device.is_clock_on if device.flags is not None else None,
                clock_24h=device.is_clock_24h if device.flags is not None else None,
            )
            if include_catalog:
                item.update(
                    routines=routines,
                    catalog={
                        'sounds': [{'id': s['id'], 'name': s['name']} for s in self.catalog['sounds']],
                        'colors': [{'id': c['id'], 'name': c['name'], 'kind': c['kind']} for c in self.catalog['colors']],
                        'channels': [{'id': c['id'], 'name': c['name'], 'channel_type': c['channel_type'], 'audio_type': c['audio_type']} for c in self.catalog['channels']],
                    },
                    sounds=sorted({s['id']: {'id': s['id'], 'name': s['title']} for s in device.sounds if s.get('id') and s.get('title') and (s.get('wavUrl') or s.get('mp3Url'))}.values(), key=lambda x: x['name'].casefold()),
                    favorites=favorites,
                )
                sound_options = {s['id']: s for s in item['sounds']}
                sound_options.update({s['id']: {'id': s['id'], 'name': s['name']} for s in self.catalog['sounds']})
                sound_options.update({t['id']: {'id': t['id'], 'name': t['name'] + ' (' + t['channel'] + ')'} for t in self.catalog.get('tracks', [])})
                item['sounds'] = sorted(sound_options.values(), key=lambda x: x['name'].casefold())
        return item

    def status(self, payload=None):
        if payload is not None:
            return self.action(payload)
        with self.lock:
            result = [self._device_status_locked(device, include_catalog=True) for device in self.devices]
            return {'ok': True, 'connected': self.connected, 'devices': result}

    def summary(self):
        with self.lock:
            if not self.devices:
                return {'ok': True, 'connected': self.connected, 'ready': False, 'online': False, 'device': None}
            primary = self._device_status_locked(self.devices[0], include_catalog=False)
            return {
                'ok': True,
                'connected': self.connected,
                'ready': primary.get('ready', False),
                'online': primary.get('online', False),
                'device': primary,
            }

    def shadow_debug(self):
        with self.lock:
            shadows = getattr(self, 'last_shadow', {})
            payload = {
                'ok': True,
                'connected': self.connected,
                'stale_series': {dev_id: _shadow_has_stale_series(doc) for dev_id, doc in shadows.items()},
                'shadows': shadows,
                'rejections': getattr(self, 'last_shadow_rejection', {}),
            }
            return json.loads(json.dumps(payload, default=str))

    def action(self, payload):
        if payload.get('action') == 'refresh_routines':
            return self.refresh_routines()
        if payload.get('action') == 'save_routine':
            return self.save_routine(payload)
        if payload.get('action') == 'toggle_routine':
            return self.toggle_routine(payload)
        if payload.get('action') == 'rename_routine':
            return self.rename_routine(payload)
        if payload.get('action') == 'reconnect':
            return self.reconnect()
        if not self.command_lock.acquire(blocking=False):
            return {'ok': False, 'message': 'Another Hatch command is running.'}
        try:
            with self.lock:
                device = self._find_device_locked(payload.get('device'))
                if not self.connected or not device or type(device).__name__ != 'RestIot' or device.document_version < 0 or not device.is_online:
                    LOGGER.warning(
                        'Hatch command %s rejected: offline or not ready (connected=%s, device_found=%s, doc_version=%s, online=%s).',
                        payload.get('action'),
                        self.connected,
                        device is not None,
                        getattr(device, 'document_version', None),
                        getattr(device, 'is_online', None),
                    )
                    return {'ok': False, 'message': 'Hatch is offline or its state is not ready.'}
                device_id = self._id(device)
                action = payload.get('action')
                value = payload.get('value')
                brightness = None
                fav_id = None
                confirm_label = None
                if action in ('off', 'light_off', 'sound_off'):
                    fn, args = {'off': device.turn_off, 'light_off': device.turn_light_off, 'sound_off': device.stop_sound}[action], ()
                elif action == 'volume':
                    value = int(value)
                    if not 0 <= value <= 100: raise ValueError()
                    fn, args = device.set_volume, (value,)
                elif action == 'sound':
                    value = int(value)
                    sound = next((s for s in self.catalog['sounds'] if s['id'] == value), None)
                    track = next((t for t in self.catalog.get('tracks', []) if t['id'] == value), None)
                    if value in device.sounds_by_id:
                        confirm_label = device.sounds_by_id[value].get('title')
                        fn, args = device.set_sound, (value,)
                    elif sound and sound.get('wav_url'):
                        confirm_label = sound['name']
                        fn, args = device.set_sound, ({'id': value, 'title': sound['name'], 'wavUrl': sound['wav_url']},)
                    elif track and track.get('mp3_url'):
                        confirm_label = track['name']
                        fn, args = device.set_sound, ({'id': value, 'title': track['name'], 'mp3Url': track['mp3_url']},)
                    else:
                        raise ValueError()
                elif action == 'favorite':
                    favorites = device.favorite_names()
                    if value == 'default' and favorites:
                        value = favorites[0]
                    if value not in favorites: raise ValueError()
                    fav_id = int(str(value).rsplit('-', 1)[1])
                    confirm_label = str(value).rsplit('-', 1)[0]
                    fn, args = device.set_favorite, (value,)
                elif action == 'color':
                    color = str(value).lstrip('#')
                    if len(color) != 6 or any(c not in '0123456789abcdefABCDEF' for c in color): raise ValueError()
                    brightness = int(payload.get('brightness', 50))
                    if not 1 <= brightness <= 100: raise ValueError()
                    fn, args = set_solid_light, (device, color, brightness)
                elif action == 'dynamic_light':
                    if isinstance(value, bool): raise ValueError()
                    value = int(value)
                    if isinstance(payload.get('brightness'), bool): raise ValueError()
                    brightness = int(payload.get('brightness', 50))
                    effect = next((c for c in self.catalog['colors'] if c['id'] == value and c.get('kind') == 'dynamic'), None)
                    if not effect: raise ValueError()
                    confirm_label = effect['name']
                    fn, args = set_dynamic_light, (device, effect, brightness)
                elif action == 'toddler_lock':
                    if value not in ('on', 'off'): raise ValueError()
                    fn, args = device.set_toddler_lock, (value == 'on',)
                elif action == 'clock':
                    if device.flags is None: raise ValueError()
                    value = int(value)
                    if not 1 <= value <= 100: raise ValueError()
                    fn, args = device.set_clock, (value,)
                elif action == 'clock_off':
                    if device.flags is None: raise ValueError()
                    if not device.is_clock_on:
                        return {'ok': True, 'confirmed': True, 'message': 'Clock is already off.', 'device': self._device_status_locked(device, include_catalog=False)}
                    fn, args = device.turn_clock_off, ()
                else:
                    raise ValueError()
                before_version = getattr(device, 'document_version', -1)
                before_rejection = dict(getattr(self, 'last_shadow_rejection', {}).get(device_id) or {})
                already_matched = _command_matches(device, action, value, brightness, fav_id)
                if action not in ('color', 'dynamic_light') and _shadow_has_stale_series(getattr(self, 'last_shadow', {}).get(device_id)):
                    LOGGER.warning('Clearing stale Hatch shadow desired.current.color.series before %s.', action)
                    if action == 'off':
                        fn, args = device._update, ({'current': {'srId': 0, 'step': 0, 'playing': 'none', 'color': {'series': None}}},)
                    else:
                        device._update({'current': {'color': {'series': None}}})
                fn(*args)
                LOGGER.info('Hatch command %s (value=%s) sent (doc_version=%s).', action, value, before_version)
                timeout = float(getattr(self, 'confirm_timeout', 0.0) or 0.0)
                condition = getattr(self, 'state_condition', None)
                confirmed = False
                rejection_error = None
                if timeout > 0 and condition is not None:
                    deadline = time.monotonic() + timeout
                    while True:
                        current_rejection = getattr(self, 'last_shadow_rejection', {}).get(device_id)
                        if current_rejection and current_rejection != before_rejection:
                            rejection_error = current_rejection
                            break
                        version_changed = getattr(device, 'document_version', -1) > before_version
                        if _command_matches(device, action, value, brightness, fav_id) and (not already_matched or version_changed):
                            confirmed = True
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            if already_matched and _command_matches(device, action, value, brightness, fav_id):
                                confirmed = True
                            break
                        condition.wait(timeout=min(remaining, 0.5))
                snapshot = self._device_status_locked(device, include_catalog=False)
                if rejection_error:
                    return {
                        'ok': False,
                        'confirmed': False,
                        'message': f"Hatch rejected command (code {rejection_error.get('code')}): {rejection_error.get('message')}",
                        'device': snapshot,
                    }
                if confirmed:
                    LOGGER.info('Hatch command %s confirmed (doc_version=%s).', action, getattr(device, 'document_version', -1))
                    return {
                        'ok': True,
                        'confirmed': True,
                        'message': _confirmed_message(action, value, brightness, confirm_label),
                        'device': snapshot,
                    }
            LOGGER.warning('Hatch command %s unconfirmed after %.1fs (before_doc=%s, after_doc=%s).',
                           action, timeout, before_version, getattr(device, 'document_version', -1))
            return {'ok': True, 'confirmed': False, 'message': 'Command sent. Refresh to check reported state.', 'device': snapshot}
        except (ValueError, TypeError, KeyError):
            LOGGER.warning('Hatch command %s rejected: invalid value.', payload.get('action'))
            return {'ok': False, 'message': 'Invalid Hatch command or value.'}
        except Exception as exc:
            LOGGER.warning('Hatch command %s failed (%s).', payload.get('action'), type(exc).__name__)
            return {'ok': False, 'message': 'Hatch command failed; check connection.'}
        finally:
            self.command_lock.release()

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=5)
