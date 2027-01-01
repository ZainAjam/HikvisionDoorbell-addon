# Hikvision Doorbell Broker (Home Assistant Add-on)

Home Assistant add-on repository for **Doorbell Broker**, which watches a Hikvision DS-KV6124 door station and sends high-priority Firebase Cloud Messaging (FCM) pushes to paired Android phones.

## Install in Home Assistant

1. Go to **Settings → Apps (Add-ons) → Add-on Store → ⋮ → Repositories**.
2. Add: `https://github.com/ZainAjam/HikvisionDoorbell-addon`
3. Reload the store, open **Doorbell Broker**, and click **Install**.
4. Configure your doorbell host, username, and password under **Configuration**, then start the add-on.
5. Open **Doorbell Broker** (Ingress) to upload your Firebase service account JSON and generate pairing codes for your Android devices.

*This repository contains only the Home Assistant add-on.*
