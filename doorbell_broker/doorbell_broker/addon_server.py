"""Home Assistant Ingress admin server (8099) and Bearer-authenticated phone API (8080)."""

import ipaddress
import json
import os
from pathlib import Path

from aiohttp import web

from .fcm import FcmClient, FcmConfig
from .isapi import DoorbellError
from .media_relay import RelayError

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
    media_relay=None,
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
        watcher_snap = watcher.snapshot()
        watcher_snap["webrtc_relay_available"] = bool(media_relay and media_relay.available)
        return web.json_response(
            {
                "watcher": watcher_snap,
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


def create_phone_api_app(storage, watcher, media_relay=None, audio_bridge=None):
    def require_device(request):
        device = storage.authenticate(_extract_bearer(request))
        if not device:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "Invalid or revoked device token."}),
                content_type="application/json",
            )
        return device

    def client_config():
        ice = media_relay.client_ice_servers() if media_relay is not None else []
        cfg = watcher.client_config(ice_servers=ice)
        cfg["webrtc_relay_available"] = bool(media_relay and media_relay.available)
        return cfg

    async def health(_request):
        return web.json_response(
            {
                "ok": True,
                "status": watcher.status,
                "fcm_configured": watcher.fcm_client is not None,
                "webrtc_relay_available": bool(media_relay and media_relay.available),
                "direct_media_available": bool(watcher.doorbell_host and watcher.has_phone_credentials),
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
        return web.json_response(
            {"device_id": device_id, "token": raw_token, "config": client_config()}
        )

    async def device_config(request):
        require_device(request)
        return web.json_response(client_config())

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

    async def call_answer(request):
        device = require_device(request)
        body = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        call_id = str(body.get("call_id", "")).strip()
        try:
            result = await watcher.answer_call(device, call_id=call_id)
        except DoorbellError as exc:
            return web.json_response({"error": str(exc)}, status=502)
        if result.get("already_answered"):
            return web.json_response(
                {"error": "Call already answered on another device.", **result},
                status=409,
            )
        return web.json_response(result)

    async def call_reject(request):
        device = require_device(request)
        body = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        call_id = str(body.get("call_id", "")).strip()
        try:
            result = await watcher.reject_call(device, call_id=call_id)
        except DoorbellError as exc:
            return web.json_response({"error": str(exc)}, status=502)
        return web.json_response(result)

    async def call_end(request):
        device = require_device(request)
        body = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        call_id = str(body.get("call_id", "")).strip()
        result = await watcher.end_call(device, call_id=call_id)
        return web.json_response(result)

    async def open_relay(request):
        device = require_device(request)
        try:
            number = int(request.match_info["number"])
        except ValueError:
            return web.json_response({"error": "Invalid relay number."}, status=400)
        if number not in (1, 2):
            return web.json_response({"error": "Relay number must be 1 or 2."}, status=400)
        try:
            result = await watcher.open_relay(device, number)
        except DoorbellError as exc:
            return web.json_response({"error": str(exc)}, status=502)
        return web.json_response(result)

    async def live_talk(request):
        device = require_device(request)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        return web.json_response(watcher.set_live_talk(device, bool(body.get("active"))))

    async def call_webrtc(request):
        require_device(request)
        if media_relay is None or not media_relay.available:
            return web.json_response({"error": "WebRTC relay is not available on this broker."}, status=503)
        offer_sdp = await request.text()
        if not offer_sdp.strip():
            return web.json_response({"error": "SDP offer body is required."}, status=400)
        try:
            answer_sdp = await media_relay.exchange_sdp(offer_sdp)
        except RelayError as exc:
            return web.json_response({"error": str(exc)}, status=502)
        return web.Response(text=answer_sdp, content_type="application/sdp")

    async def call_video_token(request):
        device = require_device(request)
        if media_relay is None or not media_relay.available:
            return web.json_response({"error": "Video relay is not available on this broker."}, status=503)
        return web.json_response({"token": media_relay.issue_video_token(device["id"])})

    async def call_video_stream(request):
        if media_relay is None or not media_relay.available:
            return web.json_response({"error": "Video relay is not available on this broker."}, status=503)
        bearer_device = storage.authenticate(_extract_bearer(request))
        video_tok = request.query.get("t", "").strip()
        if bearer_device is None and media_relay.validate_video_token(video_tok) is None:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "Invalid or expired video token."}),
                content_type="application/json",
            )
        return await media_relay.stream_ts(request)

    async def call_audio_ws(request):
        device = require_device(request)
        if audio_bridge is None:
            return web.json_response({"error": "Audio relay is not available on this broker."}, status=503)
        return await audio_bridge.handle_websocket(request, device)

    async def call_history(request):
        require_device(request)
        try:
            limit = int(request.query.get("limit", "100"))
        except ValueError:
            limit = 100
        return web.json_response({"history": storage.list_call_history(limit=limit)})

    async def call_history_snapshot(request):
        require_device(request)
        call_id = request.match_info["call_id"]
        filename = storage.get_call_snapshot_file(call_id)
        if not filename or watcher.snapshots_dir is None:
            return web.json_response({"error": "Snapshot not found."}, status=404)
        target = watcher.snapshots_dir / Path(filename).name
        if not target.is_file():
            return web.json_response({"error": "Snapshot file missing."}, status=404)
        return web.FileResponse(target, headers={"Content-Type": "image/jpeg"})

    async def clear_call_history(request):
        device = require_device(request)
        files = storage.clear_call_history()
        if watcher.snapshots_dir is not None:
            for name in files:
                target = watcher.snapshots_dir / Path(name).name
                try:
                    if target.is_file():
                        target.unlink()
                except OSError:
                    pass
        storage.add_event("history_cleared", f"{device['name']} cleared shared call history.")
        return web.json_response({"ok": True})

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
            web.get("/api/device/config", device_config),
            web.get("/api/device/status", device_status),
            web.put("/api/device/push-token", update_push_token),
            web.put("/api/device/alerts", update_alerts),
            web.post("/api/device/test-ring", device_test_ring),
            web.post("/api/call/handled", call_handled),
            web.post("/api/call/answer", call_answer),
            web.post("/api/call/reject", call_reject),
            web.post("/api/call/end", call_end),
            web.post("/api/relay/{number}", open_relay),
            web.post("/api/live/talk", live_talk),
            web.post("/api/call/webrtc", call_webrtc),
            web.post("/api/call/video-token", call_video_token),
            web.get("/api/call/video", call_video_stream),
            web.get("/api/call/audio", call_audio_ws),
            web.get("/api/call-history", call_history),
            web.get("/api/call-history/{call_id}/snapshot", call_history_snapshot),
            web.delete("/api/call-history", clear_call_history),
            web.delete("/api/device", unpair),
        ]
    )
    return app
