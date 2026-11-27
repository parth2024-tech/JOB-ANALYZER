"""Adapter plugin registry for heterogeneous job sources."""
from app.scraper.adapters.ats import (
    AshbyAdapter,
    BambooHRAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    RecruiteeAdapter,
    SmartRecruitersAdapter,
    WorkableAdapter,
    WorkdayAdapter,
)
from app.scraper.adapters.domestic_ssr import (
    InternshalaAdapter,
    LinkedInGuestAdapter,
    NaukriPlaywrightAdapter,
    WellfoundAdapter,
)
from app.scraper.adapters.github_trackers import GitHubApiDirAdapter, GitHubMarkdownAdapter
from app.scraper.adapters.public_apis import JsonApiAdapter, RemoteOKAdapter, RemotiveAdapter
from app.scraper.adapters.rss import RSSAdapter

__all__ = [
    "AshbyAdapter",
    "BambooHRAdapter",
    "GitHubApiDirAdapter",
    "GitHubMarkdownAdapter",
    "GreenhouseAdapter",
    "InternshalaAdapter",
    "JsonApiAdapter",
    "LeverAdapter",
    "LinkedInGuestAdapter",
    "NaukriPlaywrightAdapter",
    "RSSAdapter",
    "RecruiteeAdapter",
    "RemoteOKAdapter",
    "RemotiveAdapter",
    "SmartRecruitersAdapter",
    "WellfoundAdapter",
    "WorkableAdapter",
    "WorkdayAdapter",
]
