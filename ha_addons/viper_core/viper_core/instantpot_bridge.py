"""Read-only, certificate-verified client for the experimental cooker bridge."""

import http.client
import json
import ssl
from pathlib import Path


MAX_RESPONSE_BYTES = 65536
_TEXT_FIELDS = ("preset", "command_type", "error_code", "adjust", "pressure")
_MINUTE_FIELDS = ("delay_time", "cook_time", "pressure_time", "warm_time", "timer1", "timer2")


class InstantPotBridgeClient:
    def __init__(self, host, port, token, ca_file, *, timeout=8):
        if host not in {"127.0.0.1", "172.30.32.1"}:
            raise ValueError("Bridge host must be loopback or the Supervisor bridge")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid bridge port")
        if not isinstance(token, str) or len(token) < 32 or not token.isascii() or any(
            ord(char) < 33 or ord(char) > 126 for char in token
        ):
            raise ValueError("Bridge token must contain at least 32 visible ASCII characters")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 45:
            raise ValueError("Invalid bridge timeout")
        path = Path(ca_file)
        if not path.is_absolute() or not path.is_file():
            raise ValueError("An absolute path to the bridge CA certificate is required")
        self._host = host
        self._port = port
        self._token = token
        self._ca_file = str(path)
        self._timeout = timeout

    def status(self):
        connection = None
        try:
            context = ssl.create_default_context(cafile=self._ca_file)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            connection = http.client.HTTPSConnection(
                self._host, self._port, timeout=self._timeout, context=context,
            )
            # Complete certificate verification before sending the bearer token.
            connection.connect()
            connection.request("GET", "/v1/status", headers={
                "Authorization": "Bearer " + self._token,
                "Accept": "application/json",
                "Connection": "close",
            })
            response = connection.getresponse()
            if response.status != 200:
                return {"ok": False, "message": "The cooker bridge is unavailable or not ready."}
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("Bridge response is too large")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("status"), dict):
                raise ValueError("Invalid bridge response")
            source = payload["status"]
            status = {}
            for field in _TEXT_FIELDS:
                value = source.get(field)
                if isinstance(value, str) and value and len(value) <= 100:
                    status[field] = value
            for field in _MINUTE_FIELDS:
                value = source.get(field)
                if type(value) is int and 0 <= value <= 65535:
                    status[field] = value
            if type(source.get("is_muted")) is bool:
                status["is_muted"] = source["is_muted"]
            signal = source.get("wifi_signal_dbm")
            quality = source.get("wifi_signal_quality")
            if (type(signal) is int and -127 <= signal <= -1
                    and source.get("wifi_signal_source") == "access_point"
                    and quality in ("Great", "Good", "Fair", "Poor", "Very poor")):
                status.update(wifi_signal_dbm=signal, wifi_signal_quality=quality, wifi_signal_source="access_point")
            if "preset" not in status or "error_code" not in status:
                raise ValueError("Incomplete bridge status")
            return {"ok": True, "status": status}
        except (OSError, ValueError, TypeError, ssl.SSLError, http.client.HTTPException):
            return {"ok": False, "message": "The cooker bridge is unavailable or not ready."}
        finally:
            if connection is not None:
                connection.close()

    def action(self, payload):
        connection = None
        attempted = False
        try:
            if not isinstance(payload, dict):
                raise ValueError("Invalid action")
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if not 1 <= len(body) <= 4096:
                raise ValueError("Invalid action")
            context = ssl.create_default_context(cafile=self._ca_file)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            connection = http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout, context=context)
            connection.connect()
            attempted = True
            connection.request("POST", "/v1/action", body=body, headers={
                "Authorization": "Bearer " + self._token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Connection": "close",
            })
            response = connection.getresponse()
            if response.status != 200:
                return {"ok": False, "outcome_unknown": response.status >= 500,
                        "message": "The cooker command could not be confirmed. Refresh status before retrying."}
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("Bridge response is too large")
            result = json.loads(raw)
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise ValueError("Invalid bridge response")
            return result
        except (OSError, ValueError, TypeError, ssl.SSLError, http.client.HTTPException):
            return {"ok": False, "outcome_unknown": attempted,
                    "message": "The cooker command could not be confirmed. Refresh status before retrying."}
        finally:
            if connection is not None:
                connection.close()
