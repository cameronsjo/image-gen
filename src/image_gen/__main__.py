"""Uvicorn entrypoint — run with `python -m image_gen`."""

import os

import uvicorn
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from image_gen.app import create_app
from image_gen.config import Settings
from image_gen.middleware import SocketPeerMiddleware


def main() -> None:
    settings = Settings()
    app = create_app(settings)
    # ProxyHeadersMiddleware may replace the client address with one from X-Forwarded-For.
    # uvicorn would add it outermost, so turn that off and add it here, inside
    # SocketPeerMiddleware, which first records the real peer for auth.py.
    forwarded_allow_ips = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
    server_app = SocketPeerMiddleware(
        ProxyHeadersMiddleware(app, trusted_hosts=forwarded_allow_ips)  # type: ignore[arg-type]
    )
    uvicorn.run(server_app, host="0.0.0.0", port=settings.port, proxy_headers=False)


if __name__ == "__main__":
    main()
