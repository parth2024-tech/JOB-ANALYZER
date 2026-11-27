"""Abstract adapter contract and shared configuration types."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from database import JobEntry

FetchCallable = Callable[..., Awaitable[str | None]]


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


class BaseAdapter(ABC):
    """Contract for isolated source ingestion plugins."""

    metadata: AdapterMetadata

    @abstractmethod
    async def fetch_raw(self, src: SourceConfig, fetch_fn: FetchCallable, **kwargs: Any) -> Any:
        """Fetch raw payload from remote source."""

    @abstractmethod
    def parse(self, raw_payload: Any, src: SourceConfig) -> tuple[list[JobEntry], int]:
        """Transform raw source payload into domain JobEntry records and return (entries, raw_total)."""
