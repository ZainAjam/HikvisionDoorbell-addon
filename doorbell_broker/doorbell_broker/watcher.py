"""Continuous callStatus watcher that dispatches high-priority FCM pushes."""

import asyncio
import os
import time
import uuid
from pathlib import Path

import aiohttp

from .isapi import AuthError, Doorbell, DoorbellError


def _now_ms():
    return int(time.time() * 1000)


def _read_supervisor_token():
    env_tok = os.environ.get("SUPERVISOR_TOKEN", "")
    if env_tok:
        return env_tok
    s6_path = Path("/run/s6/container_environment/SUPERVISOR_TOKEN")
    if s6_path.is_file():
        return s6_path.read_text(encoding="utf-8").strip()
    return ""


class DoorbellWatcher:
    def __init__(
        self,
        storage,
        doorbell_host="",
        doorbell_user="",
        doorbell_password="",
        phone_doorbell_user="",
        phone_doorbell_password="",
        video_channel="102",
        poll_interval=1.0,
        fcm_client=None,
        fire_ha_events=True,
        supervisor_token=None,
        ha_event_url="http://supervisor/core/api/events/doorbell_ring",
        snapshots_dir=None,
        history_retention_days=30,
        snapshot_retention_days=7,
        ring_timeout_seconds=30,
        log_fn=None,
    ):
        self.storage = storage
        self.doorbell_host = (doorbell_host or "").strip()
        self.doorbell_user = (doorbell_user or "").strip()
        self.doorbell_password = doorbell_password or ""
        self.phone_doorbell_user = (phone_doorbell_user or "").strip()
        self.phone_doorbell_password = phone_doorbell_password or ""
        self.video_channel = (video_channel or "102").strip() or "102"
        self.poll_interval = max(0.5, min(5.0, float(poll_interval)))
        self.fcm_client = fcm_client
        self.fire_ha_events = bool(fire_ha_events)
        self.supervisor_token = (
            supervisor_token if supervisor_token is not None else _read_supervisor_token()
        )
        self.ha_event_url = ha_event_url
        self.snapshots_dir = Path(snapshots_dir) if snapshots_dir else None
        self.history_retention_days = max(1, min(365, int(history_retention_days)))
        self.snapshot_retention_days = max(1, min(365, int(snapshot_retention_days)))
        self.ring_timeout_seconds = max(10, min(120, int(ring_timeout_seconds)))
        self._log = log_fn or (lambda msg: print(msg, flush=True))

        self.status = "not_configured" if not self.is_configured else "connecting"
        self.last_poll_at = None
        self.last_error = ""
        self.active_call_id = ""
        self._task = None
        self._stop_event = asyncio.Event()
        self._handled_by_call = {}
        self._call_lock = asyncio.Lock()
        self._cmd_lock = asyncio.Lock()
        self._answered_call_id = ""
        self._answered_by_device = ""
        self._media_holds = 0
        self._call_hold_until = 0.0

    @property
    def is_configured(self):
        return bool(self.doorbell_host and self.doorbell_user and self.doorbell_password)

    @property
    def has_phone_credentials(self):
        return bool(self.phone_doorbell_user and self.phone_doorbell_password)

    @property
    def is_polling_paused(self):
        return self._media_holds > 0 or time.monotonic() < self._call_hold_until

    def acquire_media_hold(self):
        self._media_holds += 1

    def release_media_hold(self):
        self._media_holds = max(0, self._media_holds - 1)

    def client_config(self, ice_servers=None):
        """Returns safe media config for paired phones. Never includes admin credentials."""
        direct_ready = bool(self.doorbell_host and self.has_phone_credentials)
        return {
            "doorbell_host": self.doorbell_host,
            "video_channel": self.video_channel,
            "phone_doorbell_user": self.phone_doorbell_user if direct_ready else "",
            "phone_doorbell_password": self.phone_doorbell_password if direct_ready else "",
            "direct_media_available": direct_ready,
            "ice_servers": list(ice_servers or []),
        }

    def set_fcm_client(self, fcm_client):
        self.fcm_client = fcm_client

    def snapshot(self):
        return {
            "configured": self.is_configured,
            "doorbell_host": self.doorbell_host,
            "video_channel": self.video_channel,
            "direct_media_available": bool(self.doorbell_host and self.has_phone_credentials),
            "status": self.status,
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
            "active_call_id": self.active_call_id,
            "poll_interval_seconds": self.poll_interval,
            "polling_paused": self.is_polling_paused,
            "history_retention_days": self.history_retention_days,
            "snapshot_retention_days": self.snapshot_retention_days,
            "ring_timeout_seconds": self.ring_timeout_seconds,
            "call_history_count": self.storage.count_call_history(),
            "fcm_configured": self.fcm_client is not None,
            "fcm_project_id": self.fcm_client.config.project_id if self.fcm_client else "",
        }

    def start(self):
        if self._task and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self):
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run_loop(self):
        if not self.is_configured:
            self.status = "not_configured"
            self.last_error = "Set doorbell_host, doorbell_user, and doorbell_password in add-on config."
            self._log(self.last_error)
            return

        has_logged_in = False
        auth_failures = 0
        previous_status = None
        async with Doorbell(self.doorbell_host, self.doorbell_user, self.doorbell_password) as doorbell:
            while not self._stop_event.is_set():
                wait = self.poll_interval
                if self.is_polling_paused:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass
                    continue
                try:
                    current = await doorbell.call_status()
                    has_logged_in = True
                    auth_failures = 0
                    self.last_poll_at = int(time.time())
                    self.last_error = ""
                    await self._handle_status(previous_status, current, doorbell=doorbell)
                    previous_status = current
                    self.status = current
                except AuthError as exc:
                    auth_failures += 1
                    self.last_error = str(exc)
                    self._log(f"Doorbell auth rejected ({auth_failures}): {exc}")
                    # Never keep trying bad credentials (avoids DS-KV6124 lockout).
                    if not has_logged_in or auth_failures >= 2:
                        self.status = "auth_error"
                        self.storage.add_event("auth_error", "Doorbell login rejected; polling stopped.")
                        return
                    doorbell.login_blocked = False
                    wait = 5.0
                except DoorbellError as exc:
                    self.last_error = str(exc)
                    if previous_status == "ring":
                        # Keep polling quietly without clearing active ring on one blip.
                        self._log(f"Doorbell poll blip during ring: {exc}")
                    else:
                        self.status = "unreachable"
                    wait = 3.0
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass

    async def _capture_ring_snapshot(self, doorbell, call_id):
        if self.snapshots_dir is None:
            return ""
        try:
            data = await doorbell.snapshot(self.video_channel)
            if not data:
                return ""
            self.snapshots_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{call_id}.jpg"
            (self.snapshots_dir / filename).write_bytes(data)
            return filename
        except DoorbellError as exc:
            self._log(f"Snapshot capture failed for call {call_id}: {exc}")
            return ""
        except OSError as exc:
            self._log(f"Snapshot save failed for call {call_id}: {exc}")
            return ""

    async def _handle_status(self, previous_status, current, doorbell=None):
        if current == previous_status:
            return
        self._log(f"Doorbell status: {previous_status or 'start'} -> {current}")

        if current == "ring":
            call_id = uuid.uuid4().hex[:12]
            self.active_call_id = call_id
            self._handled_by_call.pop(call_id, None)
            self.storage.record_call_history(call_id, outcome="missed")
            self.storage.add_event("ring", f"Doorbell ringing (call {call_id}).")
            devices = self.storage.active_push_devices()
            payload = {
                "action": "ring",
                "call_id": call_id,
                "ring_timeout_seconds": str(self.ring_timeout_seconds),
                "sent_at": str(_now_ms()),
            }
            tasks = [
                self._broadcast(devices, payload, ttl_seconds=45),
                self._fire_ha_event(call_id),
            ]
            if doorbell is not None and self.snapshots_dir is not None:
                async def _snap_and_store():
                    fname = await self._capture_ring_snapshot(doorbell, call_id)
                    if fname:
                        self.storage.update_call_snapshot(call_id, fname)
                tasks.append(_snap_and_store())
            await asyncio.gather(*tasks)
            self.storage.prune_call_history(
                self.history_retention_days,
                self.snapshot_retention_days,
                self.snapshots_dir,
            )
        elif previous_status == "ring" and current in ("idle", "onCall"):
            call_id = self.active_call_id
            self.active_call_id = ""
            reason = "answered_elsewhere" if current == "onCall" else "missed"
            if call_id:
                if current == "onCall":
                    self.storage.update_call_outcome(
                        call_id, "answered", answered_by="Indoor Station / Hik-Connect"
                    )
                self.storage.add_event("stop", f"Ring ended ({reason}, call {call_id}).")
                exclude = self._handled_by_call.pop(call_id, None)
                devices = self.storage.all_push_devices(exclude_device_id=exclude)
                payload = {
                    "action": "stop",
                    "call_id": call_id,
                    "reason": reason,
                    "sent_at": str(_now_ms()),
                }
                await self._broadcast(devices, payload, ttl_seconds=30)

    async def answer_call(self, device, call_id=""):
        if not self.is_configured:
            raise DoorbellError("Doorbell is not configured on the broker.")
        effective_id = call_id or self.active_call_id or "active"
        async with self._call_lock:
            if (
                self._answered_call_id == effective_id
                and self._answered_by_device
                and self._answered_by_device != device["id"]
            ):
                return {"ok": False, "already_answered": True, "call_id": effective_id}
            self._answered_call_id = effective_id
            self._answered_by_device = device["id"]
            self._handled_by_call[effective_id] = device["id"]
            self._call_hold_until = time.monotonic() + 240.0

        self.storage.update_call_outcome(effective_id, "answered", answered_by=device["name"])
        self.storage.add_event("answered", f"{device['name']} answered call {effective_id}.")
        others = self.storage.all_push_devices(exclude_device_id=device["id"])
        stop_payload = {
            "action": "stop",
            "call_id": effective_id,
            "reason": "answered_elsewhere",
            "answered_by": device["name"],
            "sent_at": str(_now_ms()),
        }
        # Notify other phones promptly while running the S3 answer->hangUp sequence.
        async with self._cmd_lock:
            async with Doorbell(self.doorbell_host, self.doorbell_user, self.doorbell_password) as doorbell:
                try:
                    await asyncio.gather(
                        self._broadcast(others, stop_payload, ttl_seconds=30),
                        self._run_s3_answer(doorbell),
                    )
                except Exception:
                    async with self._call_lock:
                        if self._answered_by_device == device["id"]:
                            self._answered_call_id = ""
                            self._answered_by_device = ""
                            self._call_hold_until = 0.0
                    raise
        return {"ok": True, "already_answered": False, "call_id": effective_id}

    async def _run_s3_answer(self, doorbell):
        # Verified S3 sequence on DS-KV6124: answer -> 500 ms -> hangUp frees TwoWayAudio.
        await doorbell.call_signal("answer")
        await asyncio.sleep(0.5)
        await doorbell.call_signal("hangUp")
        # Wait briefly for the doorbell (and indoor station) to release the call before
        # letting the phone open TwoWayAudio, avoiding false deviceBusy errors.
        retried_hangup = False
        for attempt in range(7):
            await asyncio.sleep(0.35)
            try:
                status = await doorbell.call_status()
            except DoorbellError:
                continue
            if status == "idle":
                return
            if not retried_hangup and attempt >= 2 and status in ("ring", "onCall"):
                retried_hangup = True
                try:
                    await doorbell.call_signal("hangUp")
                except DoorbellError:
                    pass

    async def reject_call(self, device, call_id=""):
        if not self.is_configured:
            raise DoorbellError("Doorbell is not configured on the broker.")
        effective_id = call_id or self.active_call_id
        async with self._cmd_lock:
            async with Doorbell(self.doorbell_host, self.doorbell_user, self.doorbell_password) as doorbell:
                await doorbell.call_signal("reject")
        async with self._call_lock:
            self._call_hold_until = 0.0
            if effective_id and self._answered_call_id == effective_id:
                self._answered_call_id = ""
                self._answered_by_device = ""
        self.storage.update_call_outcome(effective_id or "active", "rejected")
        self.storage.add_event("rejected", f"{device['name']} rejected call {effective_id or 'active'}.")
        if effective_id:
            self._handled_by_call[effective_id] = device["id"]
            others = self.storage.all_push_devices(exclude_device_id=device["id"])
            payload = {
                "action": "stop",
                "call_id": effective_id,
                "reason": "rejected",
                "answered_by": device["name"],
                "sent_at": str(_now_ms()),
            }
            await self._broadcast(others, payload, ttl_seconds=30)
        return {"ok": True}

    async def end_call(self, device, call_id=""):
        async with self._call_lock:
            self._call_hold_until = 0.0
            if not call_id or self._answered_call_id == call_id:
                self._answered_call_id = ""
                self._answered_by_device = ""
        if self.is_configured:
            async with self._cmd_lock:
                async with Doorbell(self.doorbell_host, self.doorbell_user, self.doorbell_password) as doorbell:
                    try:
                        await doorbell.close_two_way_audio()
                    except DoorbellError:
                        pass
        self.storage.add_event("ended", f"{device['name']} ended call {call_id or 'active'}.")
        return {"ok": True}

    async def open_relay(self, device, number):
        if number not in (1, 2):
            raise ValueError(f"invalid relay number: {number}")
        if not self.is_configured:
            raise DoorbellError("Doorbell is not configured on the broker.")
        async with self._cmd_lock:
            async with Doorbell(self.doorbell_host, self.doorbell_user, self.doorbell_password) as doorbell:
                await doorbell.open_relay(number)
        self.storage.add_event("relay", f"{device['name']} opened Relay {number}.")
        return {"ok": True, "relay": number}

    def set_live_talk(self, device, active):
        if active:
            self._call_hold_until = time.monotonic() + 240.0
            self.storage.add_event("live_talk", f"{device['name']} started live talk.")
        else:
            if not self._answered_by_device:
                self._call_hold_until = 0.0
            self.storage.add_event("live_talk", f"{device['name']} stopped live talk.")
        return {"ok": True, "active": bool(active)}

    async def notify_call_handled(self, by_device_id, call_id, outcome):
        if not call_id:
            return {"sent": 0, "failed": 0}
        self._handled_by_call[call_id] = by_device_id
        self.storage.add_event("handled", f"Call {call_id} {outcome} by device {by_device_id[:6]}.")
        devices = self.storage.all_push_devices(exclude_device_id=by_device_id)
        payload = {
            "action": "stop",
            "call_id": call_id,
            "reason": "answered_elsewhere",
            "sent_at": str(_now_ms()),
        }
        return await self._broadcast(devices, payload, ttl_seconds=30)

    async def send_test_ring(self, device_id=None, device_ids=None):
        if device_ids is not None:
            wanted = {str(i).strip() for i in device_ids if str(i).strip()}
            # Preserve the user-configured sort_order when sending to multiple selected devices.
            devices = [d for d in self.storage.all_push_devices() if d["id"] in wanted]
        elif device_id:
            target = self.storage.get_device_for_push(device_id)
            devices = [target] if target else []
        else:
            devices = self.storage.active_push_devices()
        call_id = f"test-{uuid.uuid4().hex[:8]}"
        payload = {
            "action": "test_ring",
            "call_id": call_id,
            "ring_timeout_seconds": str(self.ring_timeout_seconds),
            "sent_at": str(_now_ms()),
        }
        result = await self._broadcast(devices, payload, ttl_seconds=self.ring_timeout_seconds)
        self.storage.add_event(
            "test_push",
            f"Test push sent={result['sent']} failed={result['failed']} (call {call_id}).",
        )
        return result

    async def _broadcast(self, devices, data, ttl_seconds):
        if not devices:
            return {"sent": 0, "failed": 0, "errors": ["No paired devices with push tokens."]}
        if self.fcm_client is None:
            msg = "Firebase credentials are not configured yet."
            self.storage.add_event("push_error", msg)
            return {"sent": 0, "failed": len(devices), "errors": [msg]}

        # Send strictly in the user-configured device priority order so the top device
        # receives the push notification first on ring and "Send test push to all".
        results = []
        for device in devices:
            results.append(await self.fcm_client.send_data(device["fcm_token"], data, ttl_seconds=ttl_seconds))
        sent = 0
        failed = 0
        errors = []
        for device, result in zip(devices, results):
            if result.ok:
                sent += 1
            else:
                failed += 1
                err_msg = f"{device['name']}: {result.error or f'HTTP {result.status}'}"
                errors.append(err_msg)
                self.storage.add_event("push_error", err_msg)
                if result.invalid_token:
                    self.storage.clear_push_token(device["id"])
                    self._log(f"Cleared invalid FCM token for {device['name']}")
        return {"sent": sent, "failed": failed, "errors": errors}

    async def _fire_ha_event(self, call_id):
        if not self.fire_ha_events or not self.supervisor_token:
            return
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                async with session.post(
                    self.ha_event_url,
                    json={"call_id": call_id, "doorbell_host": self.doorbell_host},
                    headers={"Authorization": f"Bearer {self.supervisor_token}"},
                ) as resp:
                    if resp.status >= 300:
                        self._log(f"HA doorbell_ring event returned HTTP {resp.status}")
        except aiohttp.ClientError as exc:
            self._log(f"HA doorbell_ring event failed: {exc}")
