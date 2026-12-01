"""Capture sources: the swappable first rung of the fallback chain (Track A #2).

The orchestrator's chain is source → public page in Chromium → /embed/ page →
"add it manually" (`IngestionPipeline._capture`). Anything that can answer
`fetch_url(url)` can be the source: the logged-in Instagram client (`ig_authed`,
deprecated), the store of reels DM'd to SpotBot (`ig_webhook`), or later a paid lookup.
"""

from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable

from src.ingestion.schemas.snapshot import RawPostSnapshot


@runtime_checkable
class CaptureSource(Protocol):
    """One fetch interface for the first rung.

    fetch_url returns the post, or None to pass the URL down the chain (never raise
    for "not found"; a raise is logged and treated as None). Optional attributes:

    - capture_path: the rung name stats and the harness show (default "authed")
    - counts_misses: False when a None is normal (a store that only has what it was
      given), so the circuit breaker for a flagged account doesn't trip on it
    """

    def fetch_url(self, url: str) -> Optional[RawPostSnapshot]: ...
