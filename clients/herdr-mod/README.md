# Autofixer Herdr Desktop Mod (Optional Client)

Lightweight standalone `gpui-kit` client panel for Herdr Desktop (`herdr-app`) consuming the Autofixer HTTP Control API (`/api/v1/*`).

## Setup

1. Copy this directory into `~/.config/herdr-app/mods/autofixer-panel/`.
2. Start Autofixer Control API (`autofixer control --port 8420`).
3. Validate with `herdr-app check ~/.config/herdr-app/mods/autofixer-panel`.
4. Open a pane with props `{"url": "http://127.0.0.1:8420", "token": "<control-or-read-token>"}`.

Core `autofixer` has zero dependency on Herdr Desktop.
