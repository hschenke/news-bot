"""
Unit- & UI-Tests für die ausschließliche `ai_brain`-Anbindung (1-Secret Plug-&-Play,
`tier="auto"` Routing, fail-closed Fehlerverhalten ohne Fallback und AI-Brain Optionen in `ki_tab.py`).
"""

from __future__ import annotations

import logging
import unittest
from pathlib import Path
from typing import Self
from unittest.mock import MagicMock, patch

from ai_brain import (
    AppBrainPolicy,
    AppProfileSpec,
    BrainAuthError,
    BrainGenerationResult,
    BrainProviderError,
    BrainTier,
    BrainVersionStatus,
    ExecutionMode,
    ModelPreference,
    ScrapeMode,
)
from streamlit.testing.v1 import AppTest

from src.__version__ import get_app_version
from src.summarizer import (
    AI_BRAIN_CALLER,
    DEFAULT_SYSTEM_INSTRUCTION,
    AiBrainVersionDisplay,
    BriefingResult,
    build_news_bot_app_profile,
    ensure_app_profile_registered,
    get_last_briefing_result,
    load_ai_brain_policy,
    load_ai_brain_version_status,
    reset_ai_brain_profile_cache,
    save_ai_brain_policy,
    summarize_news_with_gemini,
)
from src.ui.tabs.ki_tab import get_cached_ai_brain_version_status

SAMPLE_NEWS: dict[str, list[dict[str, object]]] = {
    "Tech & AI": [
        {
            "title": "Neues Open-Source-LLM veröffentlicht",
            "link": "https://example.com/llm-release",
            "summary": "Das Modell erreicht hohe Benchmarks bei geringem Speicherbedarf.",
            "source": "Heise Online News",
            "timestamp": 1728000100.0,
            "feedback": 1,
        }
    ],
}


def _make_mock_brain(
    *,
    text: str = "## 🤖 Tech & AI\n- **[Neues Open-Source-LLM veröffentlicht](https://example.com/llm-release)**: Hohe Benchmarks bei geringem Speicherbedarf.",
    model_used: str = "gemini-2.5-flash",
    tier: BrainTier = BrainTier.FREE,
    budget_mode: str = "free",
    policy: AppBrainPolicy | None = None,
    version_status: BrainVersionStatus | None = None,
) -> MagicMock:
    """Erstellt ein Context-Manager-Mock für `ai_brain.connect()`."""
    brain = MagicMock()
    brain.__enter__.return_value = brain
    brain.__exit__.return_value = None
    brain.generate_text.return_value = BrainGenerationResult(
        text=text,
        tier=tier,
        model_used=model_used,
        budget_mode=budget_mode,
    )
    brain.get_app_policy.return_value = policy or AppBrainPolicy(
        llm_tier=BrainTier.FREE,
        search_tier=BrainTier.FREE,
        maps_mode="off",
    )
    brain.set_app_policy.side_effect = lambda p: p
    brain.register_app_profile.side_effect = lambda profile: profile
    brain.get_version_status.return_value = version_status or BrainVersionStatus(
        installed_version="0.45.0",
        latest_version="0.45.0",
        is_up_to_date=True,
        status="Up to date",
        summary="AI-Brain v0.45.0 (Up to date)",
    )
    return brain


class _LegacyBrain:
    """Simulates an older `ai_brain < 0.45.0` client without task/profile/version APIs."""

    def __init__(self, text: str) -> None:
        self._text = text
        self.generate_calls: list[dict[str, object]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def generate_text(
        self,
        prompt: str,
        *,
        tier: str = "free",
        system_instruction: str = "",
    ) -> BrainGenerationResult:
        self.generate_calls.append(
            {
                "prompt": prompt,
                "tier": tier,
                "system_instruction": system_instruction,
            }
        )
        return BrainGenerationResult(
            text=self._text,
            tier=BrainTier.FREE,
            model_used="gemini-2.5-flash",
            budget_mode="free",
        )


class TestAiBrainSummarizerIntegration(unittest.TestCase):
    """Prüft `summarize_news_with_gemini` im reinen `ai_brain`-Betrieb ohne Fallback."""

    def setUp(self) -> None:
        reset_ai_brain_profile_cache()

    def tearDown(self) -> None:
        reset_ai_brain_profile_cache()

    def test_summarize_uses_ai_brain_tier_auto_and_returns_model_metadata(self) -> None:
        mock_brain = _make_mock_brain(model_used="gemini-2.5-flash", tier=BrainTier.FREE)

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain) as mock_connect,
            self.assertLogs("src.summarizer", level=logging.INFO) as log_cm,
        ):
            summary_md = summarize_news_with_gemini(SAMPLE_NEWS)

        mock_connect.assert_called_once_with(caller=AI_BRAIN_CALLER)
        mock_brain.register_app_profile.assert_called_once()
        registered_profile = mock_brain.register_app_profile.call_args.args[0]
        self.assertIsInstance(registered_profile, AppProfileSpec)
        self.assertEqual(registered_profile.app_id, "news-bot")
        mock_brain.generate_text.assert_called_once()
        args, kwargs = mock_brain.generate_text.call_args
        self.assertIn("Neues Open-Source-LLM veröffentlicht", args[0])
        self.assertEqual(kwargs["tier"], "auto")
        self.assertEqual(kwargs["task"], "briefing")
        self.assertEqual(kwargs["system_instruction"], DEFAULT_SYSTEM_INSTRUCTION)
        self.assertNotIn("allow_paid", kwargs)

        self.assertIsInstance(summary_md, str)
        self.assertIn("Neues Open-Source-LLM veröffentlicht", summary_md)
        self.assertIn("https://example.com/llm-release", summary_md)

        meta = get_last_briefing_result()
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta.backend, "ai_brain")
        self.assertEqual(meta.model_used, "gemini-2.5-flash")
        self.assertEqual(meta.tier_used, "free")
        self.assertEqual(meta.budget_mode, "free")
        self.assertEqual(meta.budget_badge, "🆓 Free")
        self.assertEqual(meta.display_label, "gemini-2.5-flash · AI-Brain (🆓 Free)")
        self.assertTrue(any("gemini-2.5-flash" in msg and "free" in msg for msg in log_cm.output))

    def test_summarize_return_result_true_returns_briefing_result_dataclass(self) -> None:
        mock_brain = _make_mock_brain(
            model_used="gemini-3.8-flash + gemini-4-hydrogen",
            tier=BrainTier.PAID,
            budget_mode="hybrid",
        )

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
        ):
            res = summarize_news_with_gemini(SAMPLE_NEWS, return_result=True)

        self.assertIsInstance(res, BriefingResult)
        self.assertEqual(res.backend, "ai_brain")
        self.assertEqual(res.model_used, "gemini-3.8-flash + gemini-4-hydrogen")
        self.assertEqual(res.tier_used, "paid")
        self.assertEqual(res.budget_mode, "hybrid")
        self.assertEqual(res.budget_badge, "⚡ Hybrid")
        self.assertEqual(
            res.display_label,
            "gemini-3.8-flash + gemini-4-hydrogen · AI-Brain (Paid) · ⚡ Hybrid",
        )
        self.assertIn("Neues Open-Source-LLM veröffentlicht", res.markdown)

    def test_briefing_result_display_label_formats_free_and_paid_compactly(self) -> None:
        self.assertEqual(
            BriefingResult(markdown="x", model_used="gemini-2.5-flash", tier_used="free", budget_mode="free").display_label,
            "gemini-2.5-flash · AI-Brain (🆓 Free)",
        )
        self.assertEqual(
            BriefingResult(markdown="x", model_used="gemini-2.5-pro", tier_used="paid", budget_mode="paid").display_label,
            "gemini-2.5-pro · AI-Brain (💳 Paid)",
        )
        self.assertEqual(
            BriefingResult(markdown="x", model_used="gemini-2.5-flash", tier_used="paid", budget_mode="free").display_label,
            "gemini-2.5-flash · AI-Brain (Paid) · 🆓 Free",
        )
        self.assertEqual(
            BriefingResult(markdown="x", model_used="gemini-2.5-flash", tier_used="free", budget_mode="").display_label,
            "gemini-2.5-flash · AI-Brain (Free)",
        )

    def test_raises_brain_auth_error_when_not_configured(self) -> None:
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=False),
            patch("src.summarizer.ai_brain.connect") as mock_connect,
            self.assertRaises(BrainAuthError),
        ):
            summarize_news_with_gemini(SAMPLE_NEWS, return_result=True)

        mock_connect.assert_not_called()

    def test_propagates_brain_provider_error_without_fallback(self) -> None:
        mock_brain = _make_mock_brain()
        mock_brain.generate_text.side_effect = BrainProviderError("Alle Provider ausgelastet")

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
            self.assertLogs("src.summarizer", level=logging.ERROR),
            self.assertRaises(BrainProviderError),
        ):
            summarize_news_with_gemini(SAMPLE_NEWS, return_result=True)

    def test_raises_brain_provider_error_on_empty_response(self) -> None:
        mock_brain = _make_mock_brain(text="   ")

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
            self.assertRaises(BrainProviderError),
        ):
            summarize_news_with_gemini(SAMPLE_NEWS, return_result=True)

    def test_build_news_bot_app_profile_matches_briefing_spec(self) -> None:
        profile = build_news_bot_app_profile()
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.app_id, "news-bot")
        self.assertEqual(profile.display_name, "News-Bot")
        self.assertEqual(profile.icon, "📰")
        self.assertEqual(profile.app_version, get_app_version())
        self.assertEqual(len(profile.tasks), 1)
        task = profile.get_task("briefing")
        self.assertIsNotNone(task)
        assert task is not None
        self.assertEqual(task.label, "Daily News Briefing")
        self.assertEqual(task.model_preference, ModelPreference.QUALITY)
        self.assertEqual(task.paid_execution_mode, ExecutionMode.SINGLE)
        self.assertFalse(task.search.enabled)
        self.assertEqual(task.search.scrape_mode, ScrapeMode.OFF)

    def test_ensure_app_profile_registered_is_idempotent_per_process(self) -> None:
        mock_brain = _make_mock_brain()
        with patch("src.summarizer.ai_brain.is_configured", return_value=True):
            self.assertTrue(ensure_app_profile_registered(mock_brain))
            self.assertTrue(ensure_app_profile_registered(mock_brain))
            self.assertEqual(mock_brain.register_app_profile.call_count, 1)

            reset_ai_brain_profile_cache()
            self.assertTrue(ensure_app_profile_registered(mock_brain))
            self.assertEqual(mock_brain.register_app_profile.call_count, 2)

            self.assertTrue(ensure_app_profile_registered(mock_brain, force=True))
            self.assertEqual(mock_brain.register_app_profile.call_count, 3)

    def test_profile_registration_error_does_not_abort_briefing(self) -> None:
        mock_brain = _make_mock_brain()
        mock_brain.register_app_profile.side_effect = BrainProviderError("profile error")

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
            self.assertLogs("src.summarizer", level=logging.WARNING) as log_cm,
        ):
            res = summarize_news_with_gemini(SAMPLE_NEWS, return_result=True)

        self.assertIn("Neues Open-Source-LLM veröffentlicht", res.markdown)
        self.assertTrue(any("registration skipped" in msg for msg in log_cm.output))

    def test_backward_compat_with_legacy_ai_brain_without_task_or_profile(self) -> None:
        legacy_brain = _LegacyBrain(
            "## 🤖 Tech & AI\n- **[Neues Open-Source-LLM veröffentlicht](https://example.com/llm-release)**: Legacy Ok."
        )

        def _legacy_connect() -> _LegacyBrain:
            return legacy_brain

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", _legacy_connect),
        ):
            res = summarize_news_with_gemini(SAMPLE_NEWS, return_result=True)

        self.assertIn("Legacy Ok", res.markdown)
        self.assertEqual(len(legacy_brain.generate_calls), 1)
        self.assertEqual(legacy_brain.generate_calls[0]["tier"], "auto")

    def test_backward_compat_when_profile_helpers_missing(self) -> None:
        mock_brain = _make_mock_brain()
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch.object(
                __import__("src.summarizer", fromlist=["ai_brain"]).ai_brain,
                "AppProfileSpec",
                None,
            ),
        ):
            self.assertIsNone(build_news_bot_app_profile())
            self.assertFalse(ensure_app_profile_registered(mock_brain))


class TestAiBrainPolicyPersistence(unittest.TestCase):
    """Prüft Laden, Validieren und Speichern der `AppBrainPolicy` über `ai_brain`."""

    def setUp(self) -> None:
        reset_ai_brain_profile_cache()

    def tearDown(self) -> None:
        reset_ai_brain_profile_cache()

    def test_load_policy_returns_news_bot_defaults_when_offline(self) -> None:
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=False),
            patch("src.summarizer.ai_brain.connect") as mock_connect,
        ):
            policy, err = load_ai_brain_policy()

        mock_connect.assert_not_called()
        self.assertIsNone(err)
        self.assertEqual(policy.llm_tier, BrainTier.FREE)
        self.assertEqual(policy.search_tier, BrainTier.FREE)
        self.assertEqual(policy.maps_mode, "off")

    def test_load_policy_reads_from_brain_when_online(self) -> None:
        stored = AppBrainPolicy(
            llm_tier=BrainTier.PAID,
            search_tier=BrainTier.FREE,
            maps_mode="off",
        )
        mock_brain = _make_mock_brain(policy=stored)

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain) as mock_connect,
        ):
            policy, err = load_ai_brain_policy()

        mock_connect.assert_called_once_with(caller=AI_BRAIN_CALLER)
        self.assertIsNone(err)
        self.assertEqual(policy, stored)
        mock_brain.get_app_policy.assert_called_once_with()

    def test_load_policy_handles_brain_error_with_safe_defaults(self) -> None:
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", side_effect=BrainAuthError("Auth fehlgeschlagen")),
            self.assertLogs("src.summarizer", level=logging.WARNING),
        ):
            policy, err = load_ai_brain_policy()

        self.assertEqual(err, "Auth fehlgeschlagen")
        self.assertEqual(policy.llm_tier, BrainTier.FREE)
        self.assertEqual(policy.search_tier, BrainTier.FREE)
        self.assertEqual(policy.maps_mode, "off")

    def test_save_policy_persists_all_tiers_and_normalizes_legacy_strings(self) -> None:
        for llm_t, search_t, expected_llm, expected_search in (
            (BrainTier.FREE, BrainTier.FREE, BrainTier.FREE, BrainTier.FREE),
            (BrainTier.PAID, BrainTier.FREE, BrainTier.PAID, BrainTier.FREE),
            ("paid", "free", BrainTier.PAID, BrainTier.FREE),
            ("standard", "fast", BrainTier.PAID, BrainTier.FREE),
            ("deep", "standard", BrainTier.PAID, BrainTier.PAID),
        ):
            mock_brain = _make_mock_brain()
            with (
                patch("src.summarizer.ai_brain.is_configured", return_value=True),
                patch("src.summarizer.ai_brain.connect", return_value=mock_brain) as mock_connect,
            ):
                saved = save_ai_brain_policy(llm_tier=llm_t, search_tier=search_t)

            mock_connect.assert_called_once_with(caller=AI_BRAIN_CALLER)

            expected = AppBrainPolicy(
                llm_tier=expected_llm,
                search_tier=expected_search,
                maps_mode="off",
            )
            mock_brain.set_app_policy.assert_called_once_with(expected)
            self.assertEqual(saved, expected)

    def test_save_policy_rejects_invalid_tier(self) -> None:
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            self.assertRaises(ValueError),
        ):
            save_ai_brain_policy(llm_tier="ultra", search_tier="free")


class TestAiBrainVersionStatusAndCache(unittest.TestCase):
    """Prüft Live-Versionsstatus, Legacy-Fallback und den 300s `st.session_state`-Cache."""

    def setUp(self) -> None:
        reset_ai_brain_profile_cache()

    def tearDown(self) -> None:
        reset_ai_brain_profile_cache()

    def test_version_status_offline(self) -> None:
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=False),
            patch("src.summarizer.ai_brain.connect") as mock_connect,
        ):
            display = load_ai_brain_version_status()

        mock_connect.assert_not_called()
        self.assertIsNotNone(display)
        assert display is not None
        self.assertEqual(display.status, "Offline")
        self.assertIn("Offline", display.caption)
        self.assertIsNone(display.warning)

    def test_version_status_online_up_to_date(self) -> None:
        status = BrainVersionStatus(
            installed_version="0.45.0",
            latest_version="0.45.0",
            is_up_to_date=True,
            status="Up to date",
            summary="AI-Brain v0.45.0 (Up to date)",
        )
        mock_brain = _make_mock_brain(version_status=status)
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain) as mock_connect,
        ):
            display = load_ai_brain_version_status()

        mock_connect.assert_called_once_with(caller=AI_BRAIN_CALLER)
        self.assertIsNotNone(display)
        assert display is not None
        self.assertEqual(display.status, "Up to date")
        self.assertIn("v0.45.0", display.caption)
        self.assertIn("Up to date", display.caption)
        self.assertIsNone(display.warning)

    def test_version_status_online_update_available(self) -> None:
        status = BrainVersionStatus(
            installed_version="0.44.0",
            latest_version="0.45.0",
            is_up_to_date=False,
            status="Update available",
            summary="AI-Brain v0.44.0 (latest: v0.45.0)",
        )
        mock_brain = _make_mock_brain(version_status=status)
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
        ):
            display = load_ai_brain_version_status()

        self.assertIsNotNone(display)
        assert display is not None
        self.assertEqual(display.status, "Update available")
        self.assertIn("Update available", display.caption)
        self.assertIsNotNone(display.warning)
        assert display.warning is not None
        self.assertIn("Reboot app", display.warning)

    def test_version_status_legacy_brain_without_get_version_status(self) -> None:
        legacy_brain = _LegacyBrain("ok")
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=legacy_brain),
        ):
            display = load_ai_brain_version_status()

        self.assertIsNotNone(display)
        assert display is not None
        self.assertEqual(display.status, "Legacy")
        self.assertIsNone(display.warning)
        self.assertIn("AI-Brain", display.caption)

    def test_session_state_version_status_cache_ttl_300s(self) -> None:
        fake_state: dict[str, object] = {}
        sample_display = AiBrainVersionDisplay(
            caption="AI-Brain `v0.45.0` · Up to date",
            warning=None,
            installed_version="0.45.0",
            latest_version="0.45.0",
            status="Up to date",
            is_up_to_date=True,
        )
        with (
            patch("src.ui.tabs.ki_tab.st.session_state", fake_state),
            patch("src.ui.tabs.ki_tab.is_ai_brain_configured", return_value=True),
            patch(
                "src.ui.tabs.ki_tab.load_ai_brain_version_status",
                return_value=sample_display,
            ) as mock_load,
            patch("src.ui.tabs.ki_tab.time.monotonic", side_effect=[100.0, 250.0, 401.0]),
        ):
            res1 = get_cached_ai_brain_version_status()
            res2 = get_cached_ai_brain_version_status()
            res3 = get_cached_ai_brain_version_status()

        self.assertEqual(res1, sample_display)
        self.assertEqual(res2, sample_display)
        self.assertEqual(res3, sample_display)
        self.assertEqual(mock_load.call_count, 2)


class TestKiTabAiBrainOptionsUi(unittest.TestCase):
    """Prüft '⚙️ AI-Brain Optionen' und den alleinstehenden Generieren-Button in `ki_tab.py`."""

    def setUp(self) -> None:
        reset_ai_brain_profile_cache()

    def tearDown(self) -> None:
        reset_ai_brain_profile_cache()

    @staticmethod
    def _run_ki_tab_script() -> None:
        import streamlit as st

        from src.ui.tabs.ki_tab import render_ki_tab

        is_admin = bool(st.session_state.get("_test_is_admin", True))
        render_ki_tab({"Tech & AI": []}, is_admin=is_admin)

    def test_ki_tab_shows_offline_badge_and_disables_generate_button(self) -> None:
        with patch("src.summarizer.ai_brain.is_configured", return_value=False):
            at = AppTest.from_function(self._run_ki_tab_script, default_timeout=20)
            at.session_state["_test_is_admin"] = True
            at.session_state["cached_summary"] = "## Tech & AI\n- **[A](https://example.com)**: Ok"
            at.run()

        self.assertFalse(at.exception, f"Unexpected UI exception: {at.exception}")
        md_texts = " ".join(m.value for m in at.markdown)
        self.assertIn("⚪ AI-Brain Offline", md_texts)
        self.assertNotIn("Fallback (lokaler API-Key)", md_texts)
        save_btns = [b for b in at.button if b.key == "btn_save_ai_brain_policy"]
        self.assertEqual(len(save_btns), 0)

        # Standalone generate button exists below expanders, disabled when AI-Brain is offline
        gen_btn = next(b for b in at.button if b.key == "btn_generate_briefing")
        self.assertTrue(gen_btn.disabled)
        # Only 2 expanders exist (AI-Brain Optionen & KI-Prompt-Konfiguration)
        self.assertEqual(len(at.expander), 2)

    def test_ki_tab_online_admin_can_load_and_save_policy(self) -> None:
        initial_policy = AppBrainPolicy(
            llm_tier=BrainTier.FREE,
            search_tier=BrainTier.FREE,
            maps_mode="off",
        )
        mock_brain = _make_mock_brain(policy=initial_policy)

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
        ):
            at = AppTest.from_function(self._run_ki_tab_script, default_timeout=20)
            at.session_state["_test_is_admin"] = True
            at.session_state["cached_summary"] = "## Tech & AI\n- **[A](https://example.com)**: Ok"
            at.run()

            self.assertFalse(at.exception, f"Unexpected UI exception: {at.exception}")
            md_texts = " ".join(m.value for m in at.markdown)
            self.assertIn("🟢 AI-Brain Online", md_texts)
            cap_texts = " ".join(c.value for c in at.caption)
            self.assertIn("Up to date", cap_texts)
            mock_brain.get_app_policy.assert_called_once()
            self.assertEqual(len(at.expander), 2)

            gen_btn = next(b for b in at.button if b.key == "btn_generate_briefing")
            self.assertFalse(gen_btn.disabled)

            llm_sel = next(s for s in at.selectbox if s.key == "sel_ai_brain_llm_tier")
            search_sel = next(s for s in at.selectbox if s.key == "sel_ai_brain_search_tier")
            self.assertEqual(
                len([c for c in at.checkbox if c.key == "chk_ai_brain_allow_paid"]),
                0,
            )
            self.assertEqual(llm_sel.value, BrainTier.FREE)
            self.assertEqual(search_sel.value, BrainTier.FREE)

            llm_sel.set_value(BrainTier.PAID)
            search_sel.set_value(BrainTier.FREE)

            save_btn = next(b for b in at.button if b.key == "btn_save_ai_brain_policy")
            save_btn.click().run()

        self.assertFalse(at.exception, f"Unexpected UI exception on save: {at.exception}")
        mock_brain.set_app_policy.assert_called_once_with(
            AppBrainPolicy(
                llm_tier=BrainTier.PAID,
                search_tier=BrainTier.FREE,
                maps_mode="off",
            )
        )
        self.assertIn("Paid", str(at.session_state["ki_notice"]))
        self.assertIn("Free", str(at.session_state["ki_notice"]))

    def test_ki_tab_non_admin_cannot_edit_save_or_generate(self) -> None:
        mock_brain = _make_mock_brain()

        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
        ):
            at = AppTest.from_function(self._run_ki_tab_script, default_timeout=20)
            at.session_state["_test_is_admin"] = False
            at.session_state["cached_summary"] = "## Tech & AI\n- **[A](https://example.com)**: Ok"
            at.run()

        self.assertFalse(at.exception, f"Unexpected UI exception: {at.exception}")
        llm_sel = next(s for s in at.selectbox if s.key == "sel_ai_brain_llm_tier")
        search_sel = next(s for s in at.selectbox if s.key == "sel_ai_brain_search_tier")
        self.assertEqual(
            len([c for c in at.checkbox if c.key == "chk_ai_brain_allow_paid"]),
            0,
        )
        self.assertTrue(llm_sel.disabled)
        self.assertTrue(search_sel.disabled)
        self.assertEqual(len([b for b in at.button if b.key == "btn_save_ai_brain_policy"]), 0)
        self.assertEqual(len([b for b in at.button if b.key == "btn_generate_briefing"]), 0)

    def test_ki_tab_shows_stale_version_warning_when_update_available(self) -> None:
        stale_status = BrainVersionStatus(
            installed_version="0.44.0",
            latest_version="0.45.0",
            is_up_to_date=False,
            status="Update available",
            summary="AI-Brain v0.44.0 (latest: v0.45.0)",
        )
        mock_brain = _make_mock_brain(version_status=stale_status)
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain),
        ):
            at = AppTest.from_function(self._run_ki_tab_script, default_timeout=20)
            at.session_state["_test_is_admin"] = True
            at.session_state["cached_summary"] = "## Tech & AI\n- **[A](https://example.com)**: Ok"
            at.run()

        self.assertFalse(at.exception, f"Unexpected UI exception: {at.exception}")
        cap_texts = " ".join(c.value for c in at.caption)
        warn_texts = " ".join(w.value for w in at.warning)
        self.assertIn("Update available", cap_texts)
        self.assertIn("Reboot app", warn_texts)


class TestSidebarAiBrainVersionStatusUi(unittest.TestCase):
    """Smoke-Tests für die AI-Brain-Versionsanzeige in der Sidebar von `src/webapp.py`."""

    def setUp(self) -> None:
        reset_ai_brain_profile_cache()

    def tearDown(self) -> None:
        reset_ai_brain_profile_cache()

    @staticmethod
    def _create_app_test() -> AppTest:
        app_path = str(Path(__file__).resolve().parent.parent / "streamlit_app.py")
        at = AppTest.from_file(app_path, default_timeout=30)
        at.session_state["authenticated"] = True
        at.session_state["auth_role"] = "admin"
        at.session_state["cached_news_data"] = SAMPLE_NEWS
        at.session_state["cached_rss_registry"] = {
            "all": {"url": "https://example.com/all.xml", "item_count": 1},
            "briefing": {"url": "https://example.com/briefing.xml", "item_count": 1},
        }
        return at

    def test_sidebar_renders_up_to_date_and_stale_warning(self) -> None:
        up_to_date = BrainVersionStatus(
            installed_version="0.45.0",
            latest_version="0.45.0",
            is_up_to_date=True,
            status="Up to date",
        )
        mock_brain_ok = _make_mock_brain(version_status=up_to_date)
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain_ok),
        ):
            at_ok = self._create_app_test()
            at_ok.run()

        self.assertFalse(at_ok.exception, f"Unexpected sidebar exception: {at_ok.exception}")
        self.assertIn("Up to date", " ".join(c.value for c in at_ok.sidebar.caption))
        self.assertEqual(len(at_ok.sidebar.warning), 0)

        stale = BrainVersionStatus(
            installed_version="0.44.0",
            latest_version="0.45.0",
            is_up_to_date=False,
            status="Update available",
        )
        mock_brain_stale = _make_mock_brain(version_status=stale)
        with (
            patch("src.summarizer.ai_brain.is_configured", return_value=True),
            patch("src.summarizer.ai_brain.connect", return_value=mock_brain_stale),
        ):
            at_stale = self._create_app_test()
            at_stale.run()

        self.assertFalse(at_stale.exception, f"Unexpected sidebar exception: {at_stale.exception}")
        self.assertIn("Update available", " ".join(c.value for c in at_stale.sidebar.caption))
        self.assertIn("Reboot app", " ".join(w.value for w in at_stale.sidebar.warning))


class TestAiBrainOnlyArchitecture(unittest.TestCase):
    """Prüft, dass keine Gemini-Fallback-Reste mehr in Code, Dependencies & Workflow existieren."""

    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parent.parent

    def test_summarizer_has_no_direct_gemini_or_fallback_code(self) -> None:
        summarizer_src = (self.root / "src" / "summarizer.py").read_text(encoding="utf-8")
        for forbidden in (
            "google.genai",
            "from google import",
            "GEMINI_API_KEY",
            "GEMINI_MODEL",
            "AVAILABLE_GEMINI_MODELS",
            "get_candidate_models",
            "_generate_via_direct_gemini",
            "_generate_fallback_summary",
            "allow_paid",
        ):
            self.assertNotIn(forbidden, summarizer_src)

        ki_tab_src = (self.root / "src" / "ui" / "tabs" / "ki_tab.py").read_text(encoding="utf-8")
        self.assertNotIn("allow_paid", ki_tab_src)

    def test_requirements_files_use_bot_dashboard_without_direct_google_genai(self) -> None:
        expected = "bot-dashboard @ git+https://github.com/hschenke/bot-dashboard.git@main"
        req = (self.root / "requirements.txt").read_text(encoding="utf-8")
        req_bot = (self.root / "requirements-bot.txt").read_text(encoding="utf-8")
        self.assertIn(expected, req)
        self.assertIn(expected, req_bot)
        self.assertNotIn("google-genai", req)
        self.assertNotIn("google-genai", req_bot)

    def test_daily_digest_workflow_uses_ai_brain_only(self) -> None:
        workflow = (self.root / ".github" / "workflows" / "daily_digest.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            'pip install --upgrade --no-cache-dir "bot-dashboard @ git+https://github.com/hschenke/bot-dashboard.git@main"',
            workflow,
        )
        self.assertIn("AI_BRAIN_KEY: ${{ secrets.AI_BRAIN_KEY }}", workflow)
        self.assertNotIn("GEMINI_API_KEY", workflow)
        self.assertNotIn("GEMINI_MODEL", workflow)


if __name__ == "__main__":
    unittest.main()
