"""Comprehensive tests for TelegramNotifier, HTML escaping, cold-start/spike caps, muted canonical checks, and OutboxRelay."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.events import EventBus
from app.domain.models import JobEntry
from app.services.outbox import OutboxRelay
from notifier import TelegramConfig, TelegramNotifier, load_config, validate_telegram_config


class TestTelegramNotifier:
    def test_init(self):
        cfg = TelegramConfig(bot_token="12345:abc", chat_id="123456")
        n = TelegramNotifier(cfg)
        assert n.config.bot_token == "12345:abc"
        assert "12345:abc" in n.base_url

    def test_validate_telegram_config_fail_loud(self):
        half = TelegramConfig(bot_token="123:xyz", chat_id="")
        assert len(validate_telegram_config(half, strict=False)) == 1
        with pytest.raises(ValueError):
            validate_telegram_config(half, strict=True)

        bad_tok = TelegramConfig(bot_token="YOUR_TOKEN_HERE", chat_id="123")
        assert len(validate_telegram_config(bad_tok, strict=False)) >= 1
        assert validate_telegram_config(TelegramConfig(bot_token="", chat_id="")) == []

    def test_html_escaping_prevents_injection(self):
        n = TelegramNotifier(TelegramConfig("123:abc", "999"))
        hostile = [
            {
                "title": "<script>alert(1)</script> Security Intern",
                "company": "Evil & Co <Corp>",
                "location": "Bengaluru <br> India",
                "job_type": "internship",
                "domain_tags": ["<img src=x>"],
                "apply_url": "javascript:alert(1)",
            }
        ]
        msg = n.format_india_alert(hostile)
        assert "<script>" not in msg
        assert "&lt;script&gt;" in msg
        assert "javascript:alert" not in msg

    def test_chunk_message(self):
        n = TelegramNotifier(TelegramConfig("123:abc", "999"))
        assert n._chunk_message("Short") == ["Short"]
        chunks = n._chunk_message("\n".join(["Line item"] * 1000))
        assert len(chunks) > 1
        assert all(len(c) <= n.MAX_MSG_LEN for c in chunks)

    @pytest.mark.asyncio
    async def test_cold_start_and_spike_cap_suppression(self, temp_db):
        n = TelegramNotifier(TelegramConfig("123:abc", "999"))
        many_jobs = [
            {"id": f"j{i}", "title": f"Security Intern {i}", "company": "TestCorp", "location": "Bengaluru, India", "remote": False, "job_type": "internship", "match_score": i, "apply_url": f"https://example.com/{i}"}
            for i in range(25)
        ]

        # Cold-start suppresses all messages
        with patch.object(n, "send_message", new_callable=AsyncMock) as mock_send:
            assert await n.send_job_alert(many_jobs, temp_db, cold_start=True) is True
            mock_send.assert_not_called()

        # Normal spike (> MAX_CYCLE_ALERTS) caps & sends top-ranked slice, then deduplicates second call
        with patch.object(n, "send_message", new_callable=AsyncMock, return_value=True) as mock_send:
            assert await n.send_job_alert(many_jobs, temp_db, cold_start=False) is True
            assert mock_send.call_count >= 1
            sent_text = mock_send.call_args[0][0]
            assert "Digest summary" in sent_text
            # Duplicate batch blocked
            mock_send.reset_mock()
            assert await n.send_job_alert(many_jobs, temp_db, cold_start=False) is True
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_canonical_muted_company_blocked_in_outbox_and_notifier(self, temp_db):
        # User mutes "Infosys" -> should suppress "Infosys Limited"
        temp_db.mute_company("Infosys")
        temp_db.add_subscription("*", "Security Intern", notify_telegram=True)

        temp_db.insert_job(
            JobEntry(
                id="muted_co_1",
                source="LinkedIn",
                source_url="https://linkedin.com",
                title="Security Intern",
                company="Infosys Limited",
                location="Bengaluru, India",
                remote=False,
                job_type="internship",
                domain_tags=[],
                apply_url="https://linkedin.com/jobs/view/9999999",
            ),
            ["soc"],
        )

        bus = EventBus()
        n = TelegramNotifier(TelegramConfig("123:abc", "999"))
        with patch.object(n, "send_job_alert", new_callable=AsyncMock) as mock_alert:
            relay = OutboxRelay(temp_db, bus, notifier=n)
            await relay.drain_once()
            mock_alert.assert_not_called()

        # Direct notifier call also filters muted canonical company
        with patch.object(n, "send_message", new_callable=AsyncMock) as mock_msg:
            await n.send_job_alert(
                [{"id": "x1", "title": "Security Intern", "company": "Infosys BPM", "location": "India", "job_type": "internship"}],
                db=temp_db,
            )
            mock_msg.assert_not_called()

    @pytest.mark.asyncio
    async def test_429_retry_after_handled(self):
        n = TelegramNotifier(TelegramConfig("123:abc", "999"), min_interval_seconds=0.0)
        resp_429 = MagicMock()
        resp_429.status = 429
        resp_429.headers = {"Retry-After": "0"}
        resp_200 = MagicMock()
        resp_200.status = 200

        cm_429 = AsyncMock()
        cm_429.__aenter__.return_value = resp_429
        cm_200 = AsyncMock()
        cm_200.__aenter__.return_value = resp_200

        with patch("aiohttp.ClientSession.post", side_effect=[cm_429, cm_200]), patch("asyncio.sleep", new_callable=AsyncMock):
            ok = await n._send_chunk("hello", "HTML")
            assert ok is True


class TestLoadConfig:
    def test_load_config_from_yaml_and_env_override(self, tmp_path, monkeypatch):
        config_file = tmp_path / "test_config.yaml"
        config_file.write_text('telegram:\n  bot_token: "yaml:token"\n  chat_id: "999999"\n')
        cfg = load_config(str(config_file))
        assert cfg.bot_token == "yaml:token" and cfg.chat_id == "999999"

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env:token")
        assert load_config(str(config_file)).bot_token == "env:token"
