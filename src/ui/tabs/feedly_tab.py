"""
Feedly & RSS Exposure tab module for News Bot UI.
Provides streamlined access to the two core RSS feeds:
1. Gesamt-Feed (all.xml)
2. KI-Briefing Feed (briefing.xml)
"""

from __future__ import annotations

import logging
from typing import Any

import streamlit as st

from src.summarizer import get_streamlit_app_url
from src.aggregator import (
    sync_sources_to_github,
    trigger_rss_update_workflow,
)
from src.rss_generator import export_all_rss_feeds
from src.ui.state import get_news_data
from src.ui.styles import render_dismissible_notice, set_dismissible_notice

logger = logging.getLogger(__name__)


def render_feedly_tab(
    news_data: dict[str, list[dict[str, Any]]],
    working_config: dict[str, Any],
    is_admin: bool,
) -> None:
    """Renders the Feedly RSS tab with strictly the 2 core feeds (Gesamt and KI Briefing)."""
    st.subheader("📡 RSS Feeds")
    st.caption("RSS 2.0 XML-Feeds für Feedly, Inoreader und alle Newsreader.")

    if not is_admin:
        st.info("🔒 Die RSS-Feeds und Feedly-Integration sind im Administrator-Modus verfügbar. Bitte melde dich in der linken Navigationsleiste an.")
        return

    if st.session_state.get("feedly_notice"):
        render_dismissible_notice(st.session_state["feedly_notice"], notice_key="feedly_notice", icon="📡")

    app_base_url = (get_streamlit_app_url() or "").rstrip("/")

    # Export / build feeds (gecached im session_state, um Festplatten-I/O bei jedem Rerun zu vermeiden)
    if "cached_rss_registry" not in st.session_state:
        briefing_md = st.session_state.get("cached_summary", "")
        st.session_state["cached_rss_registry"] = export_all_rss_feeds(
            news_data,
            config=working_config,
            base_url=app_base_url,
            briefing_markdown=briefing_md,
        )
    rss_registry = st.session_state["cached_rss_registry"]

    # Admin controls
    if is_admin:
        is_publishing_rss = bool(st.session_state.get("is_publishing_rss", False))

        if st.button(
            "🔄 Feeds neu generieren & publizieren",
            key="btn_refresh_and_push_rss",
            type="primary",
            use_container_width=True,
            disabled=is_publishing_rss,
            help="Generiert alle RSS-Feeds neu und pusht sie anschließend direkt zu GitHub & jsDelivr CDN.",
        ):
            st.session_state["is_publishing_rss"] = True
            with st.spinner("Generiere RSS-Feeds neu und synchronisiere mit GitHub & jsDelivr CDN..."):
                st.cache_data.clear()
                st.session_state.pop("cached_news_data", None)
                st.session_state.pop("cached_rss_registry", None)
                fresh_news = get_news_data(force_live_fetch=False)
                st.session_state["cached_news_data"] = fresh_news
                briefing_md = st.session_state.get("cached_summary", "")
                st.session_state["cached_rss_registry"] = export_all_rss_feeds(
                    fresh_news,
                    config=working_config,
                    base_url=app_base_url,
                    briefing_markdown=briefing_md,
                )
                push_res = sync_sources_to_github(
                    config_dict=None,
                    commit_message="chore(rss): update RSS feeds via web dashboard",
                    include_rss_feeds=True,
                )
                st.session_state["is_publishing_rss"] = False
                cdn_ok = bool((push_res.get("jsdelivr_purge") or {}).get("success", True))
                if push_res.get("success") and cdn_ok:
                    set_dismissible_notice(
                        "feedly_notice",
                        "Feeds erfolgreich neu generiert & zu GitHub & CDN synchronisiert!",
                        icon="✅",
                        level="success",
                    )
                elif push_res.get("success") and not cdn_ok:
                    set_dismissible_notice(
                        "feedly_notice",
                        "RSS-Feeds neu generiert & GitHub-Push OK, aber CDN-Cache-Purge fehlgeschlagen – bitte später erneut prüfen.",
                        icon="❌",
                        level="error",
                    )
                else:
                    trig_res = trigger_rss_update_workflow()
                    if trig_res.get("success"):
                        set_dismissible_notice(
                            "feedly_notice",
                            "Feeds neu generiert & GitHub Action 'Update RSS Feeds' wurde angestoßen!",
                            icon="✅",
                            level="success",
                        )
                    else:
                        set_dismissible_notice(
                            "feedly_notice",
                            f"Fehler beim Synchronisieren: {push_res.get('error')}",
                            icon="❌",
                            level="error",
                        )
                st.rerun()

    # 1. Gesamt-Feed (Alle Nachrichten)
    all_info = rss_registry.get("all", {})
    all_url = all_info.get("url") or all_info.get("cdn_url", "")
    all_count = all_info.get("item_count", sum(len(v) for v in news_data.values()))

    with st.container(border=True):
        st.markdown(f"#### 🌟 Gesamt-Feed (Alle Nachrichten) — **{all_count}** Artikel")
        st.caption("Alle aggregierten Nachrichten der letzten 24 Stunden.")
        if all_url:
            st.code(all_url, language="text")
            st.link_button("↗️ Im Browser öffnen", all_url, use_container_width=True)

    # 2. KI-Briefing Feed
    briefing_info = rss_registry.get("briefing", {})
    briefing_url = briefing_info.get("url") or briefing_info.get("cdn_url", "")
    briefing_count = briefing_info.get("item_count", 1)

    with st.container(border=True):
        st.markdown(f"#### 🧠 KI-Briefing Feed — **{briefing_count}** Eintrag / Top-Meldungen")
        st.caption("Kuriertes Tages-Briefing und Top-Empfehlungen.")
        if briefing_url:
            st.code(briefing_url, language="text")
            st.link_button("↗️ Im Browser öffnen", briefing_url, use_container_width=True)
