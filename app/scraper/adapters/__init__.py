"""20 standalone adapter plugins — one file per ingestion source protocol."""
from app.scraper.adapters.ashby import AshbyAdapter
from app.scraper.adapters.bamboohr import BambooHRAdapter
from app.scraper.adapters.euraxess import EuraxessAdapter
from app.scraper.adapters.github_api_dir import GitHubApiDirAdapter
from app.scraper.adapters.github_markdown import GitHubMarkdownAdapter
from app.scraper.adapters.gradcracker import GradcrackerAdapter
from app.scraper.adapters.greenhouse import GreenhouseAdapter
from app.scraper.adapters.internshala_ajax import InternshalaAdapter
from app.scraper.adapters.json_api import JsonApiAdapter
from app.scraper.adapters.lever import LeverAdapter
from app.scraper.adapters.linkedin_guest import LinkedInGuestAdapter
from app.scraper.adapters.naukri_playwright import NaukriPlaywrightAdapter
from app.scraper.adapters.recruitee import RecruiteeAdapter
from app.scraper.adapters.remoteok import RemoteOKAdapter
from app.scraper.adapters.remotive import RemotiveAdapter
from app.scraper.adapters.rss import RSSAdapter
from app.scraper.adapters.smartrecruiters import SmartRecruitersAdapter
from app.scraper.adapters.wellfound_seo import WellfoundAdapter
from app.scraper.adapters.workable import WorkableAdapter
from app.scraper.adapters.workday import WorkdayAdapter

__all__ = [
    "AshbyAdapter",
    "BambooHRAdapter",
    "EuraxessAdapter",
    "GitHubApiDirAdapter",
    "GitHubMarkdownAdapter",
    "GradcrackerAdapter",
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
