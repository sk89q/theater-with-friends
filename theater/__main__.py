"""Run the app and the player: ``python -m theater``."""

from __future__ import annotations

import logging
import signal
import sys

import uvicorn

from .config import Settings
from .player import Player
from .video_settings import SettingsStore
from .web import ChatServer, create_app


def build_player(settings: Settings) -> Player:
    """The player with its persistent settings store (the data directory may be unwritable)."""
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logging.warning("Cannot create %s (%s): settings will not be saved", settings.data_dir, exc)
    store = SettingsStore(settings, settings.data_dir / "settings.json")
    return Player(settings, store)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    settings = Settings.from_env()
    settings.content_dir.mkdir(parents=True, exist_ok=True)
    player = build_player(settings)
    player.start()
    app = create_app(player, settings)
    server = ChatServer(
        uvicorn.Config(
            app,
            host=settings.host,
            port=settings.port,
            log_level="warning",
            proxy_headers=False,
            timeout_graceful_shutdown=5,
            limit_concurrency=500,
        ),
        app.state.chat,
    )
    logging.info("Viewer on :%d, management page at /manage", settings.port)
    # Python's default SIGTERM kills the process inside server.run(), skipping player.stop().
    # uvicorn restores this handler and re-raises the signal, which becomes SystemExit.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        server.run()
    finally:
        player.stop()
        logging.info("player stopped")


if __name__ == "__main__":
    main()
