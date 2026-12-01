# VPN Taskbar

**English** · [Русский](README.ru.md)

The country and city of your external IP, right on the Windows 11 taskbar, on every monitor. With a VPN on, it shows where the VPN exits; with it off, where you are now.

![VPN Taskbar](docs/widget-en.gif)

## Features

- **Any VPN, no setup.** The VPN is found in the routing table: the network adapter that takes over at least half of the internet. OpenVPN, WireGuard and TUN-based clients all do this. No adapter names to configure.
- **VPN on:** a shield, the exit country and city. A colored wave runs over the text when you connect or switch servers.
- **VPN off:** a globe and your current location. Offline: "No internet".
- **Every monitor with a taskbar.** The label sits in the free part of the taskbar: on the left when the icons are centered, otherwise next to the tray. It hides on a monitor that is running a fullscreen game or video. It comes back after Explorer restarts, monitor changes and sleep.
- **Click for a menu:** IP and provider, Refresh, Copy IP, Open VPN panel (a URL from `config.json`), Close.
- **Split-tunnel line (optional).** If a split-tunnel app writes its state to `%LOCALAPPDATA%\vpn-split-tunnel\state.json` (format in [`split_link.py`](split_link.py)), the second line shows its mode, for example "Split: only Claude, Telegram", and which services have no internet. Several lines take turns with a letter-by-letter animation.
- **No background load.** The process sleeps until Windows reports a route or address change. It asks for the location only on a new connection, and with a VPN on it asks through the tunnel itself.
- English or Russian, following the Windows language.

## Install

You need Windows 11, [Python 3.10+](https://www.python.org/downloads/) with the `py` launcher, and Pillow (installed automatically).

1. Download the repository into a permanent folder.
2. Run **`install.bat`**. It registers a "VPN Taskbar" Task Scheduler task that starts the widget right at sign-in (no admin rights needed; the Startup folder would delay it by a minute or more), adds a Start menu shortcut and starts the widget.

`uninstall.bat` removes the shortcuts. If you move the folder, run `install.bat` again.

## Settings

All settings are optional. To change them, copy `config.example.json` to `config.json` next to the script:

| Key | Values |
|---|---|
| `language` | `auto` (as Windows), `en`, `ru` |
| `show_city` | `true` / `false` |
| `position` | `auto`, `left`, `right` |
| `panel_url` | the web settings page of your VPN service, for the "Open VPN panel" menu item |

## Privacy

The widget asks [ip-api.com](https://ip-api.com) for the country, city and provider of your external IP; if ip-api does not answer (it is unreachable from some networks), it asks [ipwho.is](https://ipwho.is) over HTTPS instead. Requests are made on a new connection, on a network change and on Refresh. The free ip-api tier works over plain HTTP. If Windows DNS fails right after the VPN connects, the widget looks up the service's address itself (public DNS through the same connection, then your router). Nothing else is sent anywhere. Errors are logged to `%LOCALAPPDATA%\vpn-taskbar\taskbar.log`.

## License

[MIT](LICENSE)
