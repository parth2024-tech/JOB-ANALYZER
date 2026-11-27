"""Abstract adapter contract, three-state crawl outcome, and shared configuration types."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from app.domain.models import JobEntry

FetchCallable = Callable[..., Awaitable[str | None]]


class CrawlOutcome(str, Enum):
    """Exact outcome semantics for authoritative lifecycle miss-tracking."""

    COMPLETE_VALID = "complete_valid"
    UNCHANGED_304 = "unchanged_304"
    DEGRADED_OR_BLOCKED = "degraded_or_blocked"


@dataclass
class SourceConfig:
    name: str
    url: str
    type: str


@dataclass(frozen=True)
class AdapterMetadata:
    family: str
    authoritative: bool = False
    supports_conditional_http: bool = True
    lane: str = "fast"  # "fast" | "slow"


class BaseAdapter(ABC):
    """Contract for isolated source ingestion plugins."""

    metadata: AdapterMetadata

    @abstractmethod
    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> Any:
        """Fetch raw payload from remote source."""

    @abstractmethod
    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        """Transform raw source payload into domain JobEntry records and return (entries, raw_total)."""
