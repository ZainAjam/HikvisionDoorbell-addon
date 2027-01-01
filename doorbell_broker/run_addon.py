"""Entrypoint for the Home Assistant Doorbell Broker add-on."""

import argparse
import asyncio
import json
import signal
from pathlib import Path

from aiohttp import web

from doorbell_broker.addon_server import create_ingress_app, create_phone_api_app
from doorbell_broker.fcm import FcmClient, FcmConfig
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
        "poll_interval": float(opts.get("poll_interval_seconds", 1.0)),
        "fire_ha_events": bool(opts.get("fire_ha_events", True)),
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
    print("Firebase credentials not found yet; upload them in the Doorbell Broker page.", flush=True)
    return None


async def run(args):
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    firebase_save_path = data_dir / "firebase-service-account.json"
    opts = load_options(args)

    storage = BrokerStorage(data_dir / "broker.db")
    fcm_client = load_fcm_client(opts["firebase_credentials_file"], firebase_save_path)
    watcher = DoorbellWatcher(
        storage=storage,
        doorbell_host=opts["doorbell_host"],
        doorbell_user=opts["doorbell_user"],
        doorbell_password=opts["doorbell_password"],
        poll_interval=opts["poll_interval"],
        fcm_client=fcm_client,
        fire_ha_events=opts["fire_ha_events"],
    )

    ingress_runner = web.AppRunner(create_ingress_app(storage, watcher, firebase_save_path))
    api_runner = web.AppRunner(create_phone_api_app(storage, watcher))
    await ingress_runner.setup()
    await api_runner.setup()

    ingress_host = "0.0.0.0" if DEFAULT_OPTIONS_FILE.exists() else "127.0.0.1"
    await web.TCPSite(ingress_runner, ingress_host, args.ingress_port).start()
    await web.TCPSite(api_runner, "0.0.0.0", args.api_port).start()
    print(f"Doorbell Broker ready (ingress :{args.ingress_port}, phone API :{args.api_port})", flush=True)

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
        if watcher.fcm_client is not None:
            await watcher.fcm_client.close()
        await ingress_runner.cleanup()
        await api_runner.cleanup()
        storage.close()


def main():
    parser = argparse.ArgumentParser(description="Run the Doorbell Broker add-on")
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
