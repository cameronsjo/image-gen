"""Uvicorn entrypoint — run with `python -m image_gen`."""

import uvicorn

from image_gen.app import create_app
from image_gen.config import Settings


def main() -> None:
    settings = Settings()
    app = create_app(settings)
    # proxy_headers=False: otherwise uvicorn may replace the peer address with a value
    # from X-Forwarded-For, and auth.py would check a client-supplied address.
    uvicorn.run(app, host="0.0.0.0", port=settings.port, proxy_headers=False)


if __name__ == "__main__":
    main()
