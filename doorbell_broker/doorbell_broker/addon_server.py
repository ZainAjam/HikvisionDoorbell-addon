"""Home Assistant Ingress admin server (8099) and Bearer-authenticated phone API (8080)."""

import asyncio
import ipaddress
import json
import os
import time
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


def _current_audio_owner(storage, watcher, exclude_device_id=""):
    now = time.monotonic()
    if watcher._answered_by_device and watcher._answered_by_device != exclude_device_id:
        dev = storage.get_device_for_push(watcher._answered_by_device)
        return dev["name"] if dev else "another device"
    owner = getattr(watcher, "_test_audio_owner", None)
    if (
        owner
        and owner.get("device_id")
        and owner.get("expires_at", 0.0) > now
        and owner.get("device_id") != exclude_device_id
    ):
        return owner.get("name") or "another device"
    return ""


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
        return web.FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    async def api_status(_request):
        watcher_snap = watcher.snapshot()
        watcher_snap["webrtc_relay_available"] = bool(media_relay and media_relay.available)
        watcher_snap["active_audio_owner"] = _current_audio_owner(storage, watcher)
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
        raw_ids = body.get("device_ids")
        if isinstance(raw_ids, list):
            device_ids = [str(i).strip() for i in raw_ids if str(i).strip()]
            if not device_ids:
                return web.json_response({"error": "Select at least one device."}, status=400)
            result = await watcher.send_test_ring(device_ids=device_ids)
        else:
            result = await watcher.send_test_ring(device_id=device_id)
        return web.json_response(result, status=200 if result["failed"] == 0 else 502)

    async def api_rename_device(request):
        device_id = request.match_info["device_id"]
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        name = str(body.get("name", "")).strip()
        if not name:
            return web.json_response({"error": "Device name is required."}, status=400)
        renamed = storage.rename_device(device_id, name)
        if renamed is None:
            return web.json_response({"error": "Device not found."}, status=404)
        storage.add_event("rename", f"Renamed device {device_id[:6]} to {renamed}.")
        return web.json_response({"ok": True, "name": renamed})

    async def api_delete_device(request):
        device_id = request.match_info["device_id"]
        if not storage.remove_device(device_id):
            return web.json_response({"error": "Device not found."}, status=404)
        storage.add_event("unpair", f"Removed device {device_id[:6]} from admin page.")
        return web.json_response({"ok": True})

    async def api_reorder_devices(request):
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        device_ids = body.get("device_ids")
        if not isinstance(device_ids, list):
            return web.json_response({"error": "device_ids array is required."}, status=400)
        storage.reorder_devices(device_ids)
        storage.add_event("reorder", "Updated device notification order.")
        return web.json_response({"ok": True, "devices": storage.list_devices()})

    def _current_ui_settings():
        return {
            "video_channel": watcher.video_channel,
            "poll_interval_seconds": watcher.poll_interval,
            "fire_ha_events": bool(watcher.fire_ha_events),
            "history_retention_days": watcher.history_retention_days,
            "snapshot_retention_days": watcher.snapshot_retention_days,
            "ring_timeout_seconds": watcher.ring_timeout_seconds,
        }

    async def api_get_settings(_request):
        return web.json_response(_current_ui_settings())

    async def api_save_settings(request):
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        try:
            poll_interval = max(0.5, min(5.0, float(body.get("poll_interval_seconds", watcher.poll_interval))))
            history_days = max(1, min(365, int(body.get("history_retention_days", watcher.history_retention_days))))
            snapshot_days = max(1, min(365, int(body.get("snapshot_retention_days", watcher.snapshot_retention_days))))
            ring_timeout = max(10, min(120, int(body.get("ring_timeout_seconds", watcher.ring_timeout_seconds))))
        except (ValueError, TypeError):
            return web.json_response({"error": "Invalid numeric setting."}, status=400)

        video_channel = str(body.get("video_channel", watcher.video_channel)).strip() or "102"
        fire_ha_events = bool(body.get("fire_ha_events", watcher.fire_ha_events))

        saved_values = {
            "video_channel": video_channel,
            "poll_interval_seconds": poll_interval,
            "fire_ha_events": fire_ha_events,
            "history_retention_days": history_days,
            "snapshot_retention_days": snapshot_days,
            "ring_timeout_seconds": ring_timeout,
        }
        storage.save_settings(saved_values)

        relay_changed = False
        if media_relay is not None:
            relay_changed = media_relay.video_channel != video_channel
            media_relay.video_channel = video_channel
            if relay_changed and media_relay._proc is not None:
                media_relay.stop()
                media_relay.start()

        watcher.video_channel = video_channel
        watcher.poll_interval = poll_interval
        watcher.fire_ha_events = fire_ha_events
        watcher.history_retention_days = history_days
        watcher.snapshot_retention_days = snapshot_days
        watcher.ring_timeout_seconds = ring_timeout
        storage.prune_call_history(history_days, snapshot_days, watcher.snapshots_dir)
        storage.add_event("settings", "Updated runtime broker settings from Web UI.")
        return web.json_response({"ok": True, "settings": _current_ui_settings(), "relay_restarted": relay_changed})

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
            web.put("/api/devices/order", api_reorder_devices),
            web.put("/api/devices/{device_id}", api_rename_device),
            web.delete("/api/devices/{device_id}", api_delete_device),
            web.get("/api/settings", api_get_settings),
            web.put("/api/settings", api_save_settings),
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

    if not hasattr(watcher, "_test_audio_owner"):
        watcher._test_audio_owner = {"device_id": "", "name": "", "expires_at": 0.0}

    async def call_answer(request):
        device = require_device(request)
        body = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        call_id = str(body.get("call_id", "")).strip()
        is_test = bool(body.get("test", False))
        if is_test:
            owner = _current_audio_owner(storage, watcher, exclude_device_id=device["id"])
            if owner:
                storage.add_event(
                    "test_answer_busy",
                    f"{device['name']} answered test ring (sound already in use by {owner}).",
                )
                return web.json_response(
                    {
                        "ok": True,
                        "already_answered": False,
                        "call_id": call_id,
                        "test": True,
                        "audio_busy": True,
                        "audio_owner": owner,
                    }
                )
            watcher._test_audio_owner = {
                "device_id": device["id"],
                "name": device["name"],
                "expires_at": time.monotonic() + 180.0,
            }
            watcher._call_hold_until = time.monotonic() + 240.0
            storage.add_event(
                "test_answer",
                f"{device['name']} answered test ring (token verified; door untouched).",
            )
            others = storage.all_push_devices(exclude_device_id=device["id"])
            if others:
                stop_payload = {
                    "action": "stop",
                    "call_id": call_id,
                    "reason": "answered_elsewhere",
                    "answered_by": device["name"],
                    "sent_at": str(int(time.time() * 1000)),
                }
                asyncio.create_task(watcher._broadcast(others, stop_payload, ttl_seconds=30))
            return web.json_response(
                {
                    "ok": True,
                    "already_answered": False,
                    "call_id": call_id,
                    "test": True,
                    "audio_busy": False,
                    "audio_owner": "",
                }
            )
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
        is_test = bool(body.get("test", False))
        if is_test:
            watcher._test_audio_owner = {"device_id": "", "name": "", "expires_at": 0.0}
            if not watcher._answered_by_device:
                watcher._call_hold_until = 0.0
            storage.add_event(
                "test_rejected",
                f"{device['name']} rejected test ring everywhere (door untouched).",
            )
            others = storage.all_push_devices(exclude_device_id=device["id"])
            if others:
                stop_payload = {
                    "action": "stop",
                    "call_id": call_id,
                    "reason": "rejected",
                    "answered_by": device["name"],
                    "sent_at": str(int(time.time() * 1000)),
                }
                asyncio.create_task(watcher._broadcast(others, stop_payload, ttl_seconds=30))
            return web.json_response({"ok": True, "test": True})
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
        is_test = bool(body.get("test", False))
        owner = getattr(watcher, "_test_audio_owner", None)
        if owner and owner.get("device_id") == device["id"]:
            watcher._test_audio_owner = {"device_id": "", "name": "", "expires_at": 0.0}
            if not watcher._answered_by_device:
                watcher._call_hold_until = 0.0
        if is_test:
            storage.add_event("test_ended", f"{device['name']} ended test call.")
            return web.json_response({"ok": True, "test": True})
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

    def _is_protected_user(user):
        emp = str(user.get("employeeNo", ""))
        name = str(user.get("name", ""))
        if "@" in name or "share" in name.lower():
            return True
        if len(emp) >= 12 and not user.get("localPassword"):
            return True
        return False

    def _fmt_local_iso(unix_sec):
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(int(unix_sec)))

    def _validate_pin(pin):
        clean = str(pin or "").strip()
        if not clean.isdigit() or not (4 <= len(clean) <= 8):
            raise ValueError("PIN must be 4 to 8 digits.")
        return clean

    async def pins_list(request):
        require_device(request)
        if not watcher.is_configured:
            return web.json_response({"error": "Doorbell not configured."}, status=503)
        from .isapi import Doorbell

        async with watcher._cmd_lock:
            async with Doorbell(watcher.doorbell_host, watcher.doorbell_user, watcher.doorbell_password) as db:
                # Auto-purge expired broker-managed temporary/one-time PINs.
                for expired_id in storage.expired_pin_ids():
                    try:
                        await db.delete_access_user(expired_id)
                        storage.delete_pin_meta(expired_id)
                    except DoorbellError:
                        pass
                raw = await db.list_access_users(max_results=30)
        parsed = json.loads(raw)
        users = parsed.get("UserInfoSearch", {}).get("UserInfo", []) or []
        meta_map = storage.get_pin_meta_map()
        out = []
        for u in users:
            emp = str(u.get("employeeNo", ""))
            if not emp or _is_protected_user(u):
                continue
            meta = meta_map.get(emp, {})
            valid = u.get("Valid", {}) or {}
            out.append(
                {
                    "employee_no": emp,
                    "name": str(u.get("name", "")),
                    "pin": str(u.get("localPassword", "")),
                    "door_right": str(u.get("doorRight", "1,2")),
                    "kind": meta.get("kind", "permanent"),
                    "expires_at": meta.get("expires_at", 0),
                    "valid_enable": bool(valid.get("enable", False)),
                    "begin_time": str(valid.get("beginTime", "")),
                    "end_time": str(valid.get("endTime", "")),
                }
            )
        return web.json_response({"pins": out})

    async def pins_create(request):
        device = require_device(request)
        if not watcher.is_configured:
            return web.json_response({"error": "Doorbell not configured."}, status=503)
        try:
            body = await request.json()
            name = str(body.get("name", "")).strip()[:32] or "Guest"
            pin = _validate_pin(body.get("pin", ""))
            door_right = str(body.get("door_right", "1,2")).strip()
            if door_right not in ("1", "2", "1,2"):
                raise ValueError("door_right must be '1', '2', or '1,2'.")
            kind = str(body.get("kind", "permanent")).strip().lower()
            if kind not in ("permanent", "temporary", "one_time"):
                kind = "permanent"
            valid_hours = int(body.get("valid_hours", 0) or 0)
            emp_no = str(body.get("employee_no", "")).strip()[:32]
            if not emp_no:
                prefix = "O" if kind == "one_time" else ("T" if kind == "temporary" else "P")
                emp_no = f"{prefix}{int(time.time()) % 100000:05d}"
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

        now_sec = int(time.time())
        if kind in ("temporary", "one_time"):
            hours = max(1, min(8760, valid_hours if valid_hours > 0 else 24))
            expires_at = now_sec + hours * 3600
            valid_enabled = True
            begin_time = _fmt_local_iso(now_sec - 60)
            end_time = _fmt_local_iso(expires_at)
        else:
            expires_at = 0
            valid_enabled = False
            begin_time = "2026-01-01T00:00:00"
            end_time = "2036-12-31T23:59:59"

        from .isapi import Doorbell

        try:
            async with watcher._cmd_lock:
                async with Doorbell(watcher.doorbell_host, watcher.doorbell_user, watcher.doorbell_password) as db:
                    await db.add_access_user(
                        employee_no=emp_no,
                        name=name,
                        pin=pin,
                        door_right=door_right,
                        begin_time=begin_time,
                        end_time=end_time,
                        valid_enabled=valid_enabled,
                    )
        except DoorbellError as exc:
            return web.json_response({"error": str(exc)}, status=502)

        storage.upsert_pin_meta(emp_no, kind=kind, expires_at=expires_at)
        storage.add_event("pin_added", f"{device['name']} created {kind} PIN '{name}' ({emp_no}).")
        return web.json_response(
            {
                "ok": True,
                "pin": {
                    "employee_no": emp_no,
                    "name": name,
                    "pin": pin,
                    "door_right": door_right,
                    "kind": kind,
                    "expires_at": expires_at,
                },
            }
        )

    async def pins_update(request):
        device = require_device(request)
        emp_no = request.match_info["employee_no"].strip()
        if not emp_no:
            return web.json_response({"error": "employee_no is required."}, status=400)
        try:
            body = await request.json()
            new_emp_no = str(body.get("new_employee_no", "")).strip()[:32]
            update = {"employeeNo": emp_no}
            if "name" in body and body["name"] is not None:
                update["name"] = str(body["name"]).strip()[:32]
            if "pin" in body and body["pin"] is not None:
                update["localPassword"] = _validate_pin(body["pin"])
            if "door_right" in body and body["door_right"] is not None:
                dr = str(body["door_right"]).strip()
                if dr not in ("1", "2", "1,2"):
                    raise ValueError("door_right must be '1', '2', or '1,2'.")
                update["doorRight"] = dr
                update["RightPlan"] = [
                    {"doorNo": int(d.strip()), "planTemplateNo": "1"}
                    for d in dr.split(",")
                    if d.strip().isdigit()
                ]
            kind = str(body.get("kind", "")).strip().lower()
            valid_hours = int(body.get("valid_hours", 0) or 0)
            expires_at = None
            if kind in ("temporary", "one_time") and valid_hours > 0:
                now_sec = int(time.time())
                expires_at = now_sec + max(1, min(8760, valid_hours)) * 3600
                update["Valid"] = {
                    "enable": True,
                    "beginTime": _fmt_local_iso(now_sec - 60),
                    "endTime": _fmt_local_iso(expires_at),
                    "timeType": "local",
                }
            elif kind == "permanent":
                expires_at = 0
                update["Valid"] = {
                    "enable": False,
                    "beginTime": "2026-01-01T00:00:00",
                    "endTime": "2036-12-31T23:59:59",
                    "timeType": "local",
                }
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

        from .isapi import Doorbell

        target_emp = new_emp_no if (new_emp_no and new_emp_no != emp_no) else emp_no
        try:
            async with watcher._cmd_lock:
                async with Doorbell(watcher.doorbell_host, watcher.doorbell_user, watcher.doorbell_password) as db:
                    # DS-KV6124 requires a full UserInfo object for Modify (partial dicts return Invalid Content).
                    raw = await db.list_access_users(max_results=30)
                    existing_users = json.loads(raw).get("UserInfoSearch", {}).get("UserInfo", []) or []
                    existing = next((u for u in existing_users if str(u.get("employeeNo", "")) == emp_no), {})
                    existing_valid = existing.get("Valid") or {
                        "enable": False,
                        "beginTime": "2026-01-01T00:00:00",
                        "endTime": "2036-12-31T23:59:59",
                        "timeType": "local",
                    }
                    final_valid = update.get("Valid") or existing_valid
                    final_name = update.get("name", existing.get("name", target_emp))
                    final_pin = update.get("localPassword", existing.get("localPassword", ""))
                    final_door_right = update.get("doorRight", existing.get("doorRight", "1,2"))
                    # Verified on DS-KV6124: non-empty RightPlan returns Invalid Content / badJsonContent.
                    final_right_plan = []
                    if target_emp != emp_no:
                        await db.add_access_user(
                            employee_no=target_emp,
                            name=final_name,
                            pin=final_pin,
                            door_right=final_door_right,
                            begin_time=final_valid.get("beginTime", "2026-01-01T00:00:00"),
                            end_time=final_valid.get("endTime", "2036-12-31T23:59:59"),
                            valid_enabled=bool(final_valid.get("enable", False)),
                            right_plan=final_right_plan,
                        )
                        await db.delete_access_user(emp_no)
                    else:
                        full_payload = {
                            "employeeNo": emp_no,
                            "name": final_name,
                            "userType": existing.get("userType", "normal"),
                            "Valid": final_valid,
                            "localPassword": final_pin,
                            "doorRight": final_door_right,
                            "RightPlan": final_right_plan,
                            "localUIRight": bool(existing.get("localUIRight", False)),
                        }
                        await db.modify_access_user(full_payload)
        except DoorbellError as exc:
            return web.json_response({"error": str(exc)}, status=502)

        old_meta = storage.get_pin_meta_map().get(emp_no, {})
        if target_emp != emp_no:
            storage.delete_pin_meta(emp_no)
            storage.upsert_pin_meta(
                target_emp,
                kind=(kind if kind in ("permanent", "temporary", "one_time") else old_meta.get("kind", "permanent")),
                expires_at=(expires_at if expires_at is not None else old_meta.get("expires_at", 0)),
            )
        elif kind in ("permanent", "temporary", "one_time") and expires_at is not None:
            storage.upsert_pin_meta(emp_no, kind=kind, expires_at=expires_at)
        storage.add_event("pin_updated", f"{device['name']} updated PIN {emp_no} -> {target_emp}.")
        return web.json_response({"ok": True, "employee_no": target_emp})

    async def pins_delete(request):
        device = require_device(request)
        emp_no = request.match_info["employee_no"].strip()
        if not emp_no:
            return web.json_response({"error": "employee_no is required."}, status=400)
        if len(emp_no) >= 12 and ("@" in emp_no or emp_no.startswith("GD")):
            return web.json_response({"error": "Protected account cannot be deleted."}, status=403)
        from .isapi import Doorbell

        try:
            async with watcher._cmd_lock:
                async with Doorbell(watcher.doorbell_host, watcher.doorbell_user, watcher.doorbell_password) as db:
                    await db.delete_access_user(emp_no)
        except DoorbellError as exc:
            return web.json_response({"error": str(exc)}, status=502)
        storage.delete_pin_meta(emp_no)
        storage.add_event("pin_deleted", f"{device['name']} deleted PIN {emp_no}.")
        return web.json_response({"ok": True})

    async def pins_cleanup(request):
        require_device(request)
        from .isapi import Doorbell

        removed = 0
        async with watcher._cmd_lock:
            async with Doorbell(watcher.doorbell_host, watcher.doorbell_user, watcher.doorbell_password) as db:
                for expired_id in storage.expired_pin_ids():
                    try:
                        await db.delete_access_user(expired_id)
                        storage.delete_pin_meta(expired_id)
                        removed += 1
                    except DoorbellError:
                        pass
        return web.json_response({"ok": True, "removed": removed})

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

    async def delete_call_history_item(request):
        device = require_device(request)
        call_id = request.match_info["call_id"].strip()
        snap = storage.delete_call_history(call_id)
        if snap is None:
            return web.json_response({"error": "Call history entry not found."}, status=404)
        if snap and watcher.snapshots_dir is not None:
            target = watcher.snapshots_dir / Path(snap).name
            try:
                if target.is_file():
                    target.unlink()
            except OSError:
                pass
        storage.add_event("history_deleted", f"{device['name']} deleted call {call_id}.")
        return web.json_response({"ok": True, "call_id": call_id})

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
            web.delete("/api/call-history/{call_id}", delete_call_history_item),
            web.delete("/api/call-history", clear_call_history),
            web.get("/api/pins", pins_list),
            web.post("/api/pins", pins_create),
            web.put("/api/pins/{employee_no}", pins_update),
            web.delete("/api/pins/{employee_no}", pins_delete),
            web.post("/api/pins/cleanup", pins_cleanup),
            web.delete("/api/device", unpair),
        ]
    )
    return app
