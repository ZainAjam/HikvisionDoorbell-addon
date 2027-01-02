"""Entrypoint for the Home Assistant Hik Doorbell Broker add-on."""

import argparse
import asyncio
import json
import signal
from pathlib import Path

from aiohttp import web

from doorbell_broker.addon_server import create_ingress_app, create_phone_api_app
from doorbell_broker.fcm import FcmClient, FcmConfig
from doorbell_broker.media_relay import AudioRelayBridge, Go2RtcRelay
from doorbell_broker.storage import BrokerStorage
from doorbell_broker.watcher import DoorbellWatcher

DEFAULT_OPTIONS_FILE = Path("/data/options.json")
DEFAULT_DATA_DIR = Path("/data")


def load_options(args):
    opts = {}
    if DEFAULT_OPTIONS_FILE.exists():
        opts = json.loads(DEFAULT_OPTIONS_FILE.read_text(encoding="utf-8"))
    return {
        "doorbell_host": args.host if args.host is not None else opts.get("doorbell_host", ""),
        "doorbell_user": args.user if args.user is not None else opts.get("doorbell_user", ""),
        "doorbell_password": args.password if args.password is not None else opts.get("doorbell_password", ""),
        "phone_doorbell_user": opts.get("phone_doorbell_user", "") or "",
        "phone_doorbell_password": opts.get("phone_doorbell_password", "") or "",
        "video_channel": str(opts.get("video_channel", "102") or "102"),
        "webrtc_public_host": opts.get("webrtc_public_host", "") or "",
        "turn_url": opts.get("turn_url", "") or "",
        "turn_username": opts.get("turn_username", "") or "",
        "turn_password": opts.get("turn_password", "") or "",
        "poll_interval": float(opts.get("poll_interval_seconds", 1.0)),
        "fire_ha_events": bool(opts.get("fire_ha_events", True)),
        "history_retention_days": max(1, min(365, int(opts.get("history_retention_days", 30)))),
        "snapshot_retention_days": max(1, min(365, int(opts.get("snapshot_retention_days", 7)))),
        "ring_timeout_seconds": max(10, min(120, int(opts.get("ring_timeout_seconds", 30)))),
        "firebase_credentials_file": (
            args.firebase_json if args.firebase_json is not None else opts.get("firebase_credentials_file", "")
        ),
    }


def load_fcm_client(configured_path, fallback_path):
    for candidate in (configured_path, str(fallback_path)):
        if not candidate:
            continue
        path = Path(candidate)
        if not path.is_file():
            continue
        try:
            config = FcmConfig.from_file(path)
            print(f"Loaded Firebase credentials for project {config.project_id}", flush=True)
            return FcmClient(config)
        except (OSError, ValueError) as exc:
            print(f"Could not load Firebase credentials from {path}: {exc}", flush=True)
    print("Firebase credentials not found yet; upload them in the Hik Doorbell Broker page.", flush=True)
    return None


async def run(args):
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    firebase_save_path = data_dir / "firebase-service-account.json"
    opts = load_options(args)

    storage = BrokerStorage(data_dir / "broker.db")
    saved = storage.get_settings()
    if saved:
        if "video_channel" in saved and saved["video_channel"] is not None:
            opts["video_channel"] = str(saved["video_channel"])
        if "poll_interval_seconds" in saved:
            opts["poll_interval"] = max(0.5, min(5.0, float(saved["poll_interval_seconds"])))
        if "fire_ha_events" in saved:
            opts["fire_ha_events"] = bool(saved["fire_ha_events"])
        if "history_retention_days" in saved:
            opts["history_retention_days"] = max(1, min(365, int(saved["history_retention_days"])))
        if "snapshot_retention_days" in saved:
            opts["snapshot_retention_days"] = max(1, min(365, int(saved["snapshot_retention_days"])))
        if "ring_timeout_seconds" in saved:
            opts["ring_timeout_seconds"] = max(10, min(120, int(saved["ring_timeout_seconds"])))
    snapshots_dir = data_dir / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    storage.prune_call_history(
        opts["history_retention_days"],
        opts["snapshot_retention_days"],
        snapshots_dir,
    )
    fcm_client = load_fcm_client(opts["firebase_credentials_file"], firebase_save_path)
    watcher = DoorbellWatcher(
        storage=storage,
        doorbell_host=opts["doorbell_host"],
        doorbell_user=opts["doorbell_user"],
        doorbell_password=opts["doorbell_password"],
        phone_doorbell_user=opts["phone_doorbell_user"],
        phone_doorbell_password=opts["phone_doorbell_password"],
        video_channel=opts["video_channel"],
        poll_interval=opts["poll_interval"],
        fcm_client=fcm_client,
        fire_ha_events=opts["fire_ha_events"],
        snapshots_dir=snapshots_dir,
        history_retention_days=opts["history_retention_days"],
        snapshot_retention_days=opts["snapshot_retention_days"],
        ring_timeout_seconds=opts["ring_timeout_seconds"],
    )
    media_relay = Go2RtcRelay(
        data_dir=data_dir,
        doorbell_host=opts["doorbell_host"],
        doorbell_user=opts["doorbell_user"],
        doorbell_password=opts["doorbell_password"],
        video_channel=opts["video_channel"],
        webrtc_public_host=opts["webrtc_public_host"],
        turn_url=opts["turn_url"],
        turn_username=opts["turn_username"],
        turn_password=opts["turn_password"],
    )
    media_relay.start()
    audio_bridge = AudioRelayBridge(watcher)

    ingress_runner = web.AppRunner(
        create_ingress_app(storage, watcher, firebase_save_path, media_relay=media_relay)
    )
    api_runner = web.AppRunner(
        create_phone_api_app(storage, watcher, media_relay=media_relay, audio_bridge=audio_bridge)
    )
    await ingress_runner.setup()
    await api_runner.setup()

    ingress_host = "0.0.0.0" if DEFAULT_OPTIONS_FILE.exists() else "127.0.0.1"
    await web.TCPSite(ingress_runner, ingress_host, args.ingress_port).start()
    await web.TCPSite(api_runner, "0.0.0.0", args.api_port).start()
    print(f"Hik Doorbell Broker ready (ingress :{args.ingress_port}, phone API :{args.api_port})", flush=True)

    watcher.start()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    try:
        await stop_event.wait()
    finally:
        await watcher.stop()
        media_relay.stop()
        if watcher.fcm_client is not None:
            await watcher.fcm_client.close()
        await ingress_runner.cleanup()
        await api_runner.cleanup()
        storage.close()


def main():
    parser = argparse.ArgumentParser(description="Run the Hik Doorbell Broker add-on")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--ingress-port", type=int, default=8099)
    parser.add_argument("--api-port", type=int, default=8080)
    parser.add_argument("--host", default=None)
    parser.add_argument("--user", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--firebase-json", default=None)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
