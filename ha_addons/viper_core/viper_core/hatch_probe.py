"""Isolated, read-only Hatch account and capability probe."""

import asyncio
import json
import logging
import threading
from pathlib import Path

LOGGER = logging.getLogger(__name__)
MODELS = {"riotPlus": "Rest+ 2nd Gen", "riot": "Rest 2nd Gen"}
TIMING_FIELDS = frozenset({
    "startTime", "endTime", "daysOfWeek", "time", "duration", "durationSeconds",
    "durationMinutes", "delay", "delaySeconds", "transition", "transitionTime",
    "transitionDuration", "fadeDuration", "schedule", "trigger", "localTime",
    "timeZone", "wakeTime", "bedtime", "timeToRise", "timeForBed",
})


def nested_timing_fields(entry, depth=0):
    """Report known timing keys, never values or arbitrary account data."""
    if depth >= 8:
        return set()
    fields = set()
    if isinstance(entry, dict):
        for key, value in entry.items():
            if depth and key in TIMING_FIELDS and value is not None:
                fields.add(key)
            fields.update(nested_timing_fields(value, depth + 1))
    elif isinstance(entry, list):
        for value in entry:
            fields.update(nested_timing_fields(value, depth + 1))
    return fields


def schedule_fields(entries):
    """Count usable fields without logging household schedule data."""
    checks = {
        "name": lambda value: isinstance(value, str) and bool(value.strip()),
        "enabled": lambda value: type(value) is bool,
        "active": lambda value: type(value) is bool,
        "startTime": lambda value: isinstance(value, str) and bool(value.strip()),
        "endTime": lambda value: isinstance(value, str) and bool(value.strip()),
        "daysOfWeek": lambda value: type(value) is int and 0 <= value <= 127,
        "steps": lambda value: isinstance(value, list) and bool(value),
    }
    return {
        key: sum(check(entry.get(key)) for entry in entries if isinstance(entry, dict))
        for key, check in checks.items()
    }


async def discover(client, email, password):
    token = await client.login(email, password)
    devices = await client.iot_devices(token)
    results = []
    for device in devices:
        product = device.get("product")
        item = {"model": MODELS.get(product, "Other Hatch model")}
        mac = device.get("macAddress")
        if product in MODELS and isinstance(mac, str) and mac:
            for field in ("favorites", "routines", "scheduled_routines"):
                try:
                    async with asyncio.timeout(5):
                        entries = await getattr(client, field)(token, mac)
                    item[field] = len(entries) if isinstance(entries, list) else "unverified"
                    if field == "scheduled_routines" and entries and isinstance(entries, list):
                        item["schedule_fields"] = schedule_fields(entries)
                        nested_fields = [nested_timing_fields(entry) for entry in entries]
                        item["nested_timing_fields"] = {
                            key: sum(key in fields for fields in nested_fields)
                            for key in sorted(set().union(*nested_fields))
                        }
                except Exception:
                    item[field] = "unverified"
        results.append(item)
    return results


async def _probe(email, password):
    from aiohttp import ClientSession, ClientTimeout
    from hatch_rest_api.hatch import Hatch

    # Upstream request logging can include account payloads.
    logging.getLogger("hatch_rest_api").setLevel(logging.CRITICAL)
    async with ClientSession(timeout=ClientTimeout(total=8)) as session:
        async with asyncio.timeout(35):
            return await discover(Hatch(session), email, password)


async def read_shadow_diagnostic(email, password):
    """Connect briefly, observe reported-state availability, and disconnect."""
    from aiohttp import ClientSession, ClientTimeout
    from hatch_rest_api.util_bootstrap import get_rest_devices

    logging.getLogger("hatch_rest_api").setLevel(logging.CRITICAL)
    connection = None
    devices = []
    async with ClientSession(timeout=ClientTimeout(total=8)) as session:
        try:
            async with asyncio.timeout(45):
                _, connection, devices, _ = await get_rest_devices(email, password, client_session=session)
                deadline = asyncio.get_running_loop().time() + 8
                while asyncio.get_running_loop().time() < deadline:
                    if all(getattr(device, "document_version", -1) >= 0 for device in devices):
                        break
                    await asyncio.sleep(0.2)
                return [{"model": type(device).__name__,
                         "shadow_received": getattr(device, "document_version", -1) >= 0}
                        for device in devices]
        finally:
            for device in devices:
                try:
                    await asyncio.to_thread(device.unsubscribe)
                except Exception:
                    LOGGER.warning("Hatch shadow unsubscribe failed (%s).", type(device).__name__)
            if connection is not None:
                try:
                    await asyncio.to_thread(lambda: connection.disconnect().result(timeout=5))
                except Exception:
                    LOGGER.warning("Hatch shadow disconnect did not complete.")


def start_hatch_probe(options_path=Path("/data/options.json")):
    def run():
        try:
            options = json.loads(options_path.read_text(encoding="utf-8"))
            email, password = options.get("hatch_email"), options.get("hatch_password")
            if not email or not password:
                return
            devices = asyncio.run(_probe(email, password))
            LOGGER.info("Hatch read-only discovery found %d device(s): %s", len(devices), devices)
            if devices:
                results = asyncio.run(read_shadow_diagnostic(email, password))
                LOGGER.info("Hatch shadow diagnostic: %s", results)
        except FileNotFoundError:
            return
        except Exception as exc:
            LOGGER.warning("Hatch read-only probe failed (%s). Check account settings and connectivity.",
                           type(exc).__name__)

    threading.Thread(target=run, name="viper-hatch-probe", daemon=True).start()
