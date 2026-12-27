# WiFi Gauntlet

A Home Assistant app that makes guests win their WiFi. It is an external captive portal
for UniFi: four trials, a question only someone in your house can answer, and an
internet pass that lasts longer the harder you play.

## Install

1. In Home Assistant, open **Settings > Apps** and the app store.
2. From the three-dot menu, choose **Repositories** and add this repository's address.
3. Install **WiFi Gauntlet**, then follow its Documentation tab.

To install without GitHub, copy the `wifi_gauntlet` folder into Home Assistant's local
apps folder (the `addons` share in Samba) and check the store for updates.

## Tests

    python3 tests/test_app.py

QR codes use [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator) by
Kazuhiko Arase, under the MIT licence.
