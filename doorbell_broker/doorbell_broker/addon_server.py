"""Home Assistant Ingress admin server (8099) and Bearer-authenticated phone API (8080)."""

import ipaddress
import json
import os
from pathlib import Path

from aiohttp import web

from .fcm import FcmClient, FcmConfig

STATIC_DIR = Path(__file__).parent / "addon_static"
HA_INGRESS_NETWORK = ipaddress.ip_network("172.30.32.0/23")


def _is_allowed_ingress(remote, allowed_ips=None, has_supervisor_token=None):
    if not remote:
        return False
    try:
        addr = ipaddress.ip_address(remote)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
    except ValueError:
        return False

    if allowed_ips is not None:
        return remote in allowed_ips or str(addr) in allowed_ips

    if has_supervisor_token is None:
        has_supervisor_token = (
            bool(os.environ.get("SUPERVISOR_TOKEN")) or Path("/data/options.json").exists()
        )

    if has_supervisor_token:
        return addr in HA_INGRESS_NETWORK or addr.is_loopback
    return addr.is_loopback


def _extract_bearer(request):
    auth = request.headers.get("Authorization", "")
    if not auth.lower().startswith("bearer "):
        return ""
    return auth[7:].strip()


def _save_private_json(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        # Windows does not support POSIX chmod semantics.
        pass


def create_ingress_app(
    storage,
    watcher,
    firebase_save_path,
    allowed_ips=None,
    fcm_client_factory=FcmClient,
):
    @web.middleware
    async def ingress_only(request, handler):
        remote = request.remote or ""
        if not _is_allowed_ingress(remote, allowed_ips=allowed_ips):
            print(f"Blocked non-ingress admin request from {remote}", flush=True)
            raise web.HTTPForbidden(text="Ingress access only.")
        return await handler(request)

    async def index(_request):
        return web.FileResponse(STATIC_DIR / "index.html")

    async def api_status(_request):
        return web.json_response(
            {
                "watcher": watcher.snapshot(),
                "devices": storage.list_devices(),
                "events": storage.recent_events(40),
            }
        )

    async def api_pair_code(_request):
        code = storage.create_pairing_code(ttl_seconds=600)
        storage.add_event("pair_code", "Generated a new 10-minute pairing code.")
        return web.json_response(code)

    async def api_test_push(request):
        body = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        device_id = str(body.get("device_id", "")).strip() or None
        result = await watcher.send_test_ring(device_id=device_id)
        return web.json_response(result, status=200 if result["failed"] == 0 else 502)

    async def api_delete_device(request):
        device_id = request.match_info["device_id"]
        if not storage.remove_device(device_id):
            return web.json_response({"error": "Device not found."}, status=404)
        storage.add_event("unpair", f"Removed device {device_id[:6]} from admin page.")
        return web.json_response({"ok": True})

    async def api_firebase_credentials(request):
        try:
            data = await request.json()
            config = FcmConfig.from_dict(data)
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        _save_private_json(firebase_save_path, data)
        old_client = watcher.fcm_client
        watcher.set_fcm_client(fcm_client_factory(config))
        if old_client is not None:
            await old_client.close()
        storage.add_event("firebase", f"Saved Firebase credentials for project {config.project_id}.")
        return web.json_response({"ok": True, "project_id": config.project_id})

    app = web.Application(middlewares=[ingress_only], client_max_size=128 * 1024)
    app.add_routes(
        [
            web.get("/", index),
            web.get("/api/status", api_status),
            web.post("/api/pair-code", api_pair_code),
            web.post("/api/test-push", api_test_push),
            web.delete("/api/devices/{device_id}", api_delete_device),
            web.post("/api/firebase-credentials", api_firebase_credentials),
        ]
    )
    return app


def create_phone_api_app(storage, watcher):
    def require_device(request):
        device = storage.authenticate(_extract_bearer(request))
        if not device:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "Invalid or revoked device token."}),
                content_type="application/json",
            )
        return device

    async def health(_request):
        return web.json_response(
            {
                "ok": True,
                "status": watcher.status,
                "fcm_configured": watcher.fcm_client is not None,
            }
        )

    async def pair(request):
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        code = str(body.get("code", "")).strip()
        device_name = str(body.get("device_name", "")).strip() or "Android Phone"
        fcm_token = str(body.get("fcm_token", "")).strip()
        if not fcm_token:
            return web.json_response({"error": "fcm_token is required."}, status=400)
        if not storage.consume_pairing_code(code):
            storage.add_event("pair_failed", f"Rejected invalid/expired code from {device_name}.")
            return web.json_response({"error": "Invalid or expired pairing code."}, status=401)
        device_id, raw_token = storage.register_device(device_name, fcm_token)
        storage.add_event("paired", f"Paired device {device_name} ({device_id[:6]}).")
        return web.json_response({"device_id": device_id, "token": raw_token})

    async def device_status(request):
        device = require_device(request)
        return web.json_response(
            {
                "device": device,
                "watcher_status": watcher.status,
                "fcm_configured": watcher.fcm_client is not None,
            }
        )

    async def update_push_token(request):
        device = require_device(request)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        fcm_token = str(body.get("fcm_token", "")).strip()
        if not fcm_token:
            return web.json_response({"error": "fcm_token is required."}, status=400)
        storage.update_push_token(device["id"], fcm_token)
        return web.json_response({"ok": True})

    async def update_alerts(request):
        device = require_device(request)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        if "enabled" not in body:
            return web.json_response({"error": "enabled boolean is required."}, status=400)
        enabled = bool(body["enabled"])
        storage.set_alerts_enabled(device["id"], enabled)
        storage.add_event("alerts", f"{device['name']} set alerts {'ON' if enabled else 'OFF'}.")
        return web.json_response({"ok": True, "alerts_enabled": enabled})

    async def device_test_ring(request):
        device = require_device(request)
        result = await watcher.send_test_ring(device_id=device["id"])
        return web.json_response(result, status=200 if result["failed"] == 0 else 502)

    async def call_handled(request):
        device = require_device(request)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        call_id = str(body.get("call_id", "")).strip()
        outcome = str(body.get("outcome", "handled")).strip()[:32]
        result = await watcher.notify_call_handled(device["id"], call_id, outcome)
        return web.json_response({"ok": True, **result})

    async def unpair(request):
        device = require_device(request)
        storage.remove_device(device["id"])
        storage.add_event("unpair", f"{device['name']} unpaired itself.")
        return web.json_response({"ok": True})

    app = web.Application(client_max_size=64 * 1024)
    app.add_routes(
        [
            web.get("/api/health", health),
            web.post("/api/pair", pair),
            web.get("/api/device/status", device_status),
            web.put("/api/device/push-token", update_push_token),
            web.put("/api/device/alerts", update_alerts),
            web.post("/api/device/test-ring", device_test_ring),
            web.post("/api/call/handled", call_handled),
            web.delete("/api/device", unpair),
        ]
    )
    return app
