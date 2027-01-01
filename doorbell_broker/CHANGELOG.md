# Changelog

## 0.2.0

- Added Home Assistant add-on packaging (`config.yaml`, `build.yaml`, `Dockerfile`, `run.sh`).
- Added SQLite device registry, single-use pairing codes, and recent event log.
- Added FCM HTTP v1 high-priority data push sender (`ring`, `stop`, `test_ring`).
- Added continuous `callStatus` watcher with fresh HTTP Digest challenges and lockout protection.
- Added Ingress admin page (`8099`) and Bearer-authenticated phone API (`8080`).
