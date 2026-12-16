"""Lazy Qdrant connectivity for dependency health checks."""

import os
from contextlib import contextmanager


@contextmanager
def client(*, timeout=2):
    # Import and construct only when Qdrant is actually probed. The SDK's
    # compatibility check performs a request during construction unless disabled.
    from qdrant_client import QdrantClient

    url = os.getenv("QDRANT_URL", "").strip()
    if not url:
        raise ValueError("QDRANT_URL is required for the Qdrant health check")
    connection = QdrantClient(url=url, api_key=os.getenv("QDRANT_API_KEY") or None,
                              timeout=timeout, check_compatibility=False)
    try:
        yield connection
    finally:
        connection.close()


def check_health():
    with client() as connection:
        connection.get_collections()
