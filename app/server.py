from __future__ import annotations

import uvicorn

from app.config import load_settings


def main() -> None:
    settings = load_settings()
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=settings.port,
        timeout_keep_alive=settings.http_keep_alive_seconds,
    )


if __name__ == "__main__":
    main()
