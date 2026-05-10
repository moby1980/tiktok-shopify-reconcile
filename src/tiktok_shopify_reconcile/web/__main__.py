from __future__ import annotations


def main() -> None:
    import os

    import uvicorn

    host = os.environ.get("TSR_HOST", "127.0.0.1")
    port = int(os.environ.get("TSR_PORT", "8765"))
    uvicorn.run(
        "tiktok_shopify_reconcile.web.app:app",
        host=host,
        port=port,
        reload=False,
    )


if __name__ == "__main__":
    main()
