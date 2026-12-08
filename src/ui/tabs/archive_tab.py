"""
Offline-Archiv tab module for News Bot UI.
Renders archived webpage snapshots (text & images) with fast caching,
3-month (90 days) retention, lazy HTML export via st.download_button,
and collapsible management & settings-backups blocks at the bottom of the page.
"""

from __future__ import annotations

import base64
import hashlib
import functools
import html
import logging
import re
import time
from typing import Any

@functools.lru_cache(maxsize=4096)
def _fast_hash(val: str, length: int = 8) -> str:
    """Berechnet einen gecachten MD5-Hex-Präfix für stabile UI-Keys."""
    return hashlib.md5(val.encode("utf-8")).hexdigest()[:length]

import streamlit as st
import yaml

from src.aggregator import (
    get_offline_enabled_feeds,
    update_feed,
)
from src.models import OfflineArticle
from src.offline_archiver import (
    ensure_feed_archive_static_file,
    enrich_short_offline_article,
    generate_offline_article_html,
    generate_offline_article_text,
    generate_offline_feed_html,
    get_offline_cache_version,
    get_offline_task_status,
    sync_offline_archive_now,
)
from src.sources_manager import PROMPT_KEYS, save_settings
from src.storage import OFFLINE_RETENTION_DAYS, get_storage
from src.ui.state import format_local_dt
from src.ui.styles import render_dismissible_notice, set_dismissible_notice

logger = logging.getLogger(__name__)

DEFAULT_ARCHIVE_PAGE_SIZE: int = 20


def _slugify_filename(value: str, fallback: str = "offline-archiv") -> str:
    """Creates a safe filename slug from a feed or article title."""
    cleaned = re.sub(r"[^a-zA-Z0-9äöüÄÖÜß_-]+", "_", (value or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return (cleaned[:60] or fallback).lower()


def _load_cached_offline_articles() -> list[OfflineArticle]:
    """Loads offline articles from in-memory session cache or fetches once from storage with WAF enrichment."""
    curr_ver = get_offline_cache_version()
    if (
        "cached_offline_articles" in st.session_state
        and st.session_state.get("_offline_cache_ver") == curr_ver
    ):
        return st.session_state["cached_offline_articles"]

    storage = get_storage()
    raw_articles = storage.get_offline_articles(limit=500)
    articles = [enrich_short_offline_article(a) for a in raw_articles]
    st.session_state["cached_offline_articles"] = articles
    st.session_state["_offline_cache_ver"] = curr_ver
    return articles


def on_clear_archive_search() -> None:
    """Resets the archive search term."""
    st.session_state["inp_archive_search"] = ""


def on_reset_archive_filters() -> None:
    """Resets category and feed filter selections in the Archive tab."""
    st.session_state["sel_archive_cat"] = "Alle Kategorien"
    st.session_state["sel_archive_feed"] = "Alle Feeds"


def on_delete_offline_article(article_url: str, category: str = "", feed_name: str = "") -> None:
    """Removes an offline article from session cache and storage."""
    clean_url = (article_url or "").strip()
    if not clean_url:
        return

    if "cached_offline_articles" in st.session_state:
        st.session_state["cached_offline_articles"] = [
            a for a in st.session_state["cached_offline_articles"]
            if a.url.strip() != clean_url
        ]

    if category:
        st.session_state.setdefault("persisted_open_archive_cats", set()).add(category)
    if feed_name:
        st.session_state.setdefault("persisted_open_archive_feeds", set()).add(feed_name)

    get_storage().delete_offline_article(clean_url)


def on_clear_feed_archive(feed_name: str, category: str = "") -> None:
    """Clears all offline articles of a feed from session cache and storage."""
    if not feed_name:
        return

    if "cached_offline_articles" in st.session_state:
        st.session_state["cached_offline_articles"] = [
            a for a in st.session_state["cached_offline_articles"]
            if a.feed_name != feed_name
        ]

    if category:
        st.session_state.setdefault("persisted_open_archive_cats", set()).add(category)

    get_storage().delete_offline_articles_by_feed(feed_name)
    set_dismissible_notice("archive_notice", f"Offline-Archiv für '{feed_name}' wurde geleert.", icon="🗑️")


def on_sync_and_refresh_archive(working_config: dict[str, Any]) -> None:
    """Synchronizes all active offline feeds and refreshes cache."""
    st.session_state["archive_mgmt_expanded"] = True
    result = sync_offline_archive_now(config=working_config)
    st.session_state.pop("cached_offline_articles", None)
    st.session_state.pop("_offline_cache_ver", None)
    saved_cnt = int(result.get("saved", 0))
    if saved_cnt > 0:
        set_dismissible_notice(
            "archive_notice",
            f"Offline-Archiv aktualisiert — {saved_cnt} neue Artikel gespeichert!",
            icon="📦",
        )
    else:
        set_dismissible_notice(
            "archive_notice",
            "Offline-Archiv ist auf dem neuesten Stand.",
            icon="📦",
        )


def on_cleanup_expired_offline() -> None:
    """Removes expired (>90 days) offline articles and updates cache."""
    st.session_state["archive_mgmt_expanded"] = True
    cutoff_ts = time.time() - (float(OFFLINE_RETENTION_DAYS) * 86400.0)
    if "cached_offline_articles" in st.session_state:
        before_cnt = len(st.session_state["cached_offline_articles"])
        st.session_state["cached_offline_articles"] = [
            a for a in st.session_state["cached_offline_articles"]
            if not (a.timestamp > 0.0 and a.timestamp < cutoff_ts)
        ]
        removed_est = max(0, before_cnt - len(st.session_state["cached_offline_articles"]))
    else:
        removed_est = 0

    get_storage().cleanup_offline_articles(max_age_days=OFFLINE_RETENTION_DAYS)
    set_dismissible_notice(
        "archive_notice",
        f"Bereinigung abgeschlossen ({removed_est} abgelaufene Artikel > {OFFLINE_RETENTION_DAYS} Tage entfernt).",
        icon="🧹",
    )


def on_toggle_feed_offline(
    cat_name: str,
    f_name: str,
    f_url: str,
    new_state: bool,
    working_config: dict[str, Any],
) -> None:
    """Toggles offline_download, saves directly & atomically to DB, and rolls back on any error."""
    import copy
    from src.aggregator import invalidate_config_cache, load_sources, save_sources

    st.session_state["archive_mgmt_expanded"] = True
    candidate = copy.deepcopy(working_config)
    update_feed(
        cat_name,
        f_url,
        offline_download=new_state,
        config=candidate,
        save_to_disk=False,
    )
    save_res = save_sources(candidate, sync_github=False, persist_db=True)
    is_ok = (
        not isinstance(save_res, dict)
        or (bool(save_res.get("success")) and bool(save_res.get("db_saved")) and bool(save_res.get("db_verified", True)))
    )
    if not is_ok:
        invalidate_config_cache()
        try:
            old_cfg = load_sources()
            if isinstance(old_cfg, dict) and "categories" in old_cfg:
                st.session_state["working_sources_config"] = old_cfg
        except Exception:
            pass
        err_msg = str(save_res.get("error") or save_res.get("db_error") or "Unbekannter Speicherfehler")
        set_dismissible_notice(
            "archive_notice",
            f"Speichern fehlgeschlagen – alte Einstellung wurde beibehalten. ({err_msg})",
            icon="❌",
            level="error",
        )
        return

    update_feed(
        cat_name,
        f_url,
        offline_download=new_state,
        config=working_config,
        save_to_disk=False,
    )
    st.session_state["working_sources_config"] = copy.deepcopy(working_config)
    if new_state:
        res = sync_offline_archive_now(config=working_config, target_feed_url=f_url)
        st.session_state.pop("cached_offline_articles", None)
        st.session_state.pop("_offline_cache_ver", None)
        saved_cnt = int(res.get("saved", 0))
        set_dismissible_notice(
            "archive_notice",
            f"Offline-Download für '{f_name}' aktiviert & gespeichert ({saved_cnt} neue Artikel archiviert)!",
            icon="✅",
            level="success",
        )
    else:
        set_dismissible_notice(
            "archive_notice",
            f"Offline-Download für '{f_name}' deaktiviert & gespeichert.",
            icon="✅",
            level="success",
        )


def _render_archive_management_block(
    working_config: dict[str, Any],
    offline_feeds: list[dict[str, Any]],
) -> None:
    """Renders the collapsible management block: Sync & Refresh, 90d cleanup, and feed selection."""
    st.markdown("---")
    mgmt_expanded = bool(st.session_state.pop("archive_mgmt_expanded", False)) or (len(offline_feeds) == 0)
    with st.expander(
        f"⚙️ Archiv-Verwaltung & Offline-Feeds ({len(offline_feeds)} aktiv)",
        expanded=mgmt_expanded,
    ):
        col_act1, col_act2 = st.columns([2.2, 1.2], vertical_alignment="center")
        with col_act1:
            st.button(
                "🔄 Archiv aktualisieren & synchronisieren",
                key="btn_archive_sync_refresh",
                type="primary",
                use_container_width=True,
                disabled=len(offline_feeds) == 0,
                on_click=on_sync_and_refresh_archive,
                args=(working_config,),
                help="Synchronisiert alle aktiven Offline-Feeds und aktualisiert sofort die Archiv-Ansicht.",
            )
        with col_act2:
            st.button(
                f"🧹 Älter als {OFFLINE_RETENTION_DAYS}T bereinigen",
                key="btn_archive_cleanup_90d",
                use_container_width=True,
                on_click=on_cleanup_expired_offline,
                help=f"Entfernt alle Offline-Artikel älter als {OFFLINE_RETENTION_DAYS} Tage (3 Monate).",
            )

        st.markdown("##### 📡 Offline-Feeds auswählen")
        categories_cfg = sorted(
            working_config.get("categories", []),
            key=lambda c: c.get("name", "").strip().lower(),
        )
        for cat in categories_cfg:
            cat_name = cat.get("name", "Allgemein")
            feeds_list = sorted(cat.get("feeds", []), key=lambda f: f.get("name", "").strip().lower())
            if not feeds_list:
                continue
            st.caption(f"📁 **{cat_name}**")
            for feed in feeds_list:
                f_name = feed.get("name", "Unbenannt")
                f_url = feed.get("url", "")
                f_off = bool(feed.get("offline_download", False))
                f_hash = _fast_hash(f_url, 8)

                c_qf1, c_qf2 = st.columns([2.8, 1.2], vertical_alignment="center")
                with c_qf1:
                    status_dot = "🟢" if f_off else "⚪"
                    st.markdown(f"{status_dot} **{f_name}**")
                with c_qf2:
                    st.button(
                        "Deaktivieren" if f_off else "📥 Aktivieren",
                        key=f"arch_toggle_off_{f_hash}",
                        type="secondary" if f_off else "primary",
                        use_container_width=True,
                        on_click=on_toggle_feed_offline,
                        args=(cat_name, f_name, f_url, not f_off, working_config),
                    )


def _render_settings_backups_block(working_config: dict[str, Any]) -> None:
    """Renders historical settings snapshots at the very bottom of the archive tab."""
    st.markdown("---")
    storage = get_storage()

    if "cached_settings_backups" not in st.session_state or st.session_state.get("_reload_settings_backups"):
        st.session_state["cached_settings_backups"] = storage.get_settings_backups(limit=50)
        st.session_state["_reload_settings_backups"] = False

    backups = st.session_state.get("cached_settings_backups", [])
    is_expanded = bool(st.session_state.get("settings_backups_expanded", False))

    with st.expander(f"📁 Gespeicherte Settings-Backups ({len(backups)} Versionen im Archiv)", expanded=is_expanded):
        st.caption("Verwalte historische Snapshots deiner Einstellungen (Ad-Filter, Patterns).")

        if not backups:
            st.info("Noch keine Settings-Backups in der Datenbank gespeichert.")
            return

        for b in backups:
            b_id = b["id"]
            created_str = format_local_dt(b["timestamp"]) if b.get("timestamp") else b.get("created_at", "")
            lbl = b.get("label") or "Backup"

            with st.container(border=True):
                c_head1, c_head2 = st.columns([3.6, 1.4], vertical_alignment="center")
                with c_head1:
                    st.markdown(f"**Backup #{b_id}** · `{created_str}` — *{lbl}*")
                with c_head2:
                    col_b_act1, col_b_act2 = st.columns(2)
                    with col_b_act1:
                        if st.button("🔄 Laden", key=f"btn_restore_sb_{b_id}", help="Dieses Backup in den aktuellen Einstellungen laden"):
                            restored_dict = yaml.safe_load(b["settings_yaml"]) or {}
                            save_res = save_settings(
                                restored_dict,
                                sync_github=False,
                                backup_label=f"Auto-Backup vor Wiederherstellung von #{b_id}",
                            )
                            is_ok = (
                                not isinstance(save_res, dict)
                                or (bool(save_res.get("success")) and bool(save_res.get("db_saved")) and bool(save_res.get("db_verified", True)))
                            )
                            st.session_state["settings_backups_expanded"] = True
                            if is_ok:
                                preserved_prompts = {
                                    k: v for k, v in working_config.get("settings", {}).items() if k in PROMPT_KEYS
                                }
                                working_config["settings"] = {**restored_dict, **preserved_prompts}
                                st.session_state["_reload_settings_backups"] = True
                                set_dismissible_notice(
                                    "archive_notice",
                                    f"Settings aus Backup #{b_id} wiederhergestellt & gespeichert!",
                                    icon="✅",
                                    level="success",
                                )
                            else:
                                err_msg = str(save_res.get("error") or save_res.get("db_error") or "Unbekannter Fehler")
                                set_dismissible_notice(
                                    "archive_notice",
                                    f"Wiederherstellung fehlgeschlagen – alte Einstellungen blieben erhalten. ({err_msg})",
                                    icon="❌",
                                    level="error",
                                )
                            st.rerun()
                    with col_b_act2:
                        with st.popover("", icon=":material/delete:", key=f"pop_del_sb_{b_id}", help="Dieses Backup löschen..."):
                            st.markdown(f"Backup **#{b_id}** (`{lbl}`) wirklich unwiderruflich löschen?")
                            if st.button(
                                "🗑️ Unwiderruflich löschen",
                                key=f"btn_confirm_del_sb_{b_id}",
                                type="primary",
                                use_container_width=True,
                            ):
                                storage.delete_settings_backup(b_id)
                                st.session_state["_reload_settings_backups"] = True
                                st.session_state["settings_backups_expanded"] = True
                                set_dismissible_notice("archive_notice", f"Settings-Backup #{b_id} erfolgreich gelöscht!", icon="🗑️")
                                st.rerun()

                with st.expander("👁️ YAML-Inhalt anzeigen & herunterladen", expanded=False):
                    st.code(b["settings_yaml"], language="yaml")
                    st.download_button(
                        "⬇️ Als settings.yaml herunterladen",
                        data=b["settings_yaml"],
                        file_name=f"settings_backup_{b_id}.yaml",
                        mime="text/yaml",
                        key=f"dl_sb_{b_id}",
                    )


def render_archive_tab(
    working_config: dict[str, Any],
    is_admin: bool,
) -> None:
    """Renders the Offline Archive tab with fast cached articles, HTML download, and management at the bottom."""
    st.subheader("📦 Offline-Archiv")
    st.caption(
        f"Gespeicherte Webseiten-Abbilder (Text & Bilder) pro Feed · "
        f"3 Monate ({OFFLINE_RETENTION_DAYS} Tage) Aufbewahrung."
    )

    if not is_admin:
        st.info("🔒 Das Offline-Archiv erfordert eine Administrator-Anmeldung. Bitte melde dich links in der Leiste an.")
        return

    if st.session_state.get("archive_notice"):
        render_dismissible_notice(st.session_state["archive_notice"], notice_key="archive_notice", icon="📦")

    task_status = get_offline_task_status()
    offline_feeds = get_offline_enabled_feeds(working_config)
    all_offline_articles = _load_cached_offline_articles()
    is_running = bool(task_status.get("is_running", False))

    # --- 1. Kompakte Statuszeile ---
    if is_running:
        curr_feed = task_status.get("current_feed") or "Initialisiere..."
        processed_a = int(task_status.get("processed_articles", 0))
        total_a = int(task_status.get("total_articles", 0))
        saved_a = int(task_status.get("saved_articles", 0))
        st.caption(
            f"🔄 **Hintergrund-Sync aktiv:** `{curr_feed}` ({processed_a}/{total_a} geprüft · {saved_a} gespeichert)"
        )
    else:
        last_finished = task_status.get("last_run_at")
        last_str = f" · Letzter Lauf: {format_local_dt(last_finished)}" if last_finished else ""
        st.caption(
            f"✅ **{len(offline_feeds)} Offline-Feeds aktiv** · **{len(all_offline_articles)} Artikel im Archiv**{last_str}"
        )

    # --- 2. Filter & Suche ---
    available_cats = sorted({art.category for art in all_offline_articles if art.category}, key=lambda x: x.lower())
    available_feeds = sorted({art.feed_name for art in all_offline_articles if art.feed_name}, key=lambda x: x.lower())

    with st.expander("🔍 Filter & Suche", expanded=False):
        f_col1, f_col2, f_col3 = st.columns([1.5, 1.5, 0.8], vertical_alignment="bottom")
        with f_col1:
            selected_cat = st.selectbox(
                "Kategorie:",
                options=["Alle Kategorien"] + available_cats,
                key="sel_archive_cat",
            )
        with f_col2:
            selected_feed = st.selectbox(
                "Feed / Quelle:",
                options=["Alle Feeds"] + available_feeds,
                key="sel_archive_feed",
            )
        with f_col3:
            st.button(
                "Reset",
                key="btn_reset_archive_filters",
                use_container_width=True,
                on_click=on_reset_archive_filters,
            )

        s_col1, s_col2 = st.columns([12, 1], vertical_alignment="bottom", gap="small")
        with s_col1:
            search_query = st.text_input(
                "Volltext- & Titelsuche:",
                placeholder="Im gespeicherten Artikeltext suchen...",
                key="inp_archive_search",
            )
        with s_col2:
            st.button(
                "X",
                key="btn_clear_archive_search",
                use_container_width=False,
                on_click=on_clear_archive_search,
                help="Suchbegriff löschen",
            )

    if not all_offline_articles:
        st.info(
            "📭 **Noch keine gespeicherten Offline-Artikel im Archiv.**  \n"
            "Aktiviere unten unter **⚙️ Archiv-Verwaltung & Offline-Feeds** (oder im Tab **⚙️ Verwalten**) einen Feed für den Offline-Download."
        )
        _render_archive_management_block(working_config, offline_feeds)
        _render_settings_backups_block(working_config)
        return

    # --- 3. Filterung & Kategorien-/Feed-Hierarchie ---
    q_norm = (search_query or "").strip().lower()
    is_filtering = bool(selected_cat != "Alle Kategorien" or selected_feed != "Alle Feeds" or q_norm)

    by_category: dict[str, list[OfflineArticle]] = {}
    for art in all_offline_articles:
        cat_label = (art.category or "Allgemein").strip()
        if selected_cat != "Alle Kategorien" and cat_label != selected_cat:
            continue
        if selected_feed != "Alle Feeds" and art.feed_name != selected_feed:
            continue
        if q_norm:
            haystack = f"{art.title} {art.content_text} {art.feed_name} {cat_label}".lower()
            if q_norm not in haystack:
                continue
        by_category.setdefault(cat_label, []).append(art)

    total_displayed = sum(len(v) for v in by_category.values())
    if total_displayed == 0:
        st.warning("Keine passenden Offline-Artikel für die gewählten Filter gefunden.")
        _render_archive_management_block(working_config, offline_feeds)
        _render_settings_backups_block(working_config)
        return

    st.caption(f"Zeige **{total_displayed}** Offline-Artikel in **{len(by_category)}** Kategorien")

    persisted_cats: set[str] = st.session_state.get("persisted_open_archive_cats", set())
    persisted_feeds: set[str] = st.session_state.get("persisted_open_archive_feeds", set())

    for category in sorted(by_category.keys(), key=lambda x: x.lower()):
        cat_articles = by_category[category]
        feeds_in_cat: dict[str, list[OfflineArticle]] = {}
        for art in cat_articles:
            feeds_in_cat.setdefault(art.feed_name or "Unbekannt", []).append(art)

        feed_cnt = len(feeds_in_cat)
        feed_lbl = "1 Feed" if feed_cnt == 1 else f"{feed_cnt} Feeds"
        item_lbl = "1 Artikel" if len(cat_articles) == 1 else f"{len(cat_articles)} Artikel"
        cat_open = is_filtering or (category in persisted_cats) or len(by_category) == 1

        with st.expander(f"📁 **{category}** ({feed_lbl}, {item_lbl})", expanded=cat_open):
            for feed_name in sorted(feeds_in_cat.keys(), key=lambda x: x.lower()):
                feed_articles = feeds_in_cat[feed_name]
                feed_articles.sort(key=lambda a: a.timestamp if a.timestamp > 0 else 0.0, reverse=True)

                feed_hash = _fast_hash(f"{category}_{feed_name}", 8)
                feed_slug = _slugify_filename(feed_name, fallback="feed")
                feed_open = is_filtering or (feed_name in persisted_feeds) or len(feeds_in_cat) == 1

                with st.expander(f"📡 **{feed_name}** ({len(feed_articles)} Artikel)", expanded=feed_open):
                    col_fh1, col_fh2, col_fh3 = st.columns([2.3, 2.1, 0.9], vertical_alignment="center")
                    with col_fh1:
                        st.download_button(
                            label=f"⬇️ Feed-Archiv herunterladen ({len(feed_articles)} Artikel)",
                            data=lambda fn=feed_name, fa=feed_articles: generate_offline_feed_html(fn, fa),
                            file_name=f"offline_feed_{feed_slug}.html",
                            mime="text/html",
                            on_click="ignore",
                            key=f"dl_feed_btn_{feed_hash}",
                            use_container_width=True,
                            help="Gesamtes Feed-Abbild als eigenständige HTML-Datei herunterladen.",
                        )
                    with col_fh2:
                        static_url = ensure_feed_archive_static_file(
                            feed_name=feed_name,
                            articles=feed_articles,
                            feed_slug=feed_slug,
                        )
                        st.link_button(
                            "↗️ Im neuen Tab anzeigen",
                            url=static_url,
                            use_container_width=True,
                            help="Gesamtes Feed-Abbild direkt in einem neuen Browser-Tab öffnen.",
                        )
                    with col_fh3:
                        st.button(
                            "🗑️ Feed leeren",
                            key=f"del_all_feed_{feed_hash}",
                            use_container_width=True,
                            on_click=on_clear_feed_archive,
                            args=(feed_name, category),
                            help=f"Alle gespeicherten Offline-Artikel von '{feed_name}' löschen.",
                        )

                    # Paginierung pro Feed (max. 20 Cards initial wie im Artikel-Tab)
                    limit_key = f"archive_feed_limit_{feed_hash}"
                    curr_limit = int(st.session_state.get(limit_key, DEFAULT_ARCHIVE_PAGE_SIZE))
                    visible_articles = feed_articles if q_norm else feed_articles[:curr_limit]

                    # 2-Spalten Grid zeilenweise (Row-by-Row) aufbauen
                    for row_start in range(0, len(visible_articles), 2):
                        row_cols = st.columns(2)
                        for col_offset in range(2):
                            idx = row_start + col_offset
                            if idx >= len(visible_articles):
                                break
                            art = visible_articles[idx]
                            art_hash = _fast_hash(art.url, 10)
                            art_slug = _slugify_filename(art.title, fallback=f"artikel_{idx}")
                            pub_str = format_local_dt(art.timestamp) if art.timestamp else art.published
                            img_cnt = len(art.images)
                            char_cnt = len(art.content_text or "")

                            with row_cols[col_offset]:
                                with st.container(border=True):
                                    clean_title = html.escape(art.title)
                                    safe_link = html.escape(art.url)
                                    meta_parts = [f"🕒 {html.escape(pub_str)}"] if pub_str else []
                                    if img_cnt > 0:
                                        meta_parts.append(f"🖼️ {img_cnt} Bild(er)")
                                    meta_parts.append(f"📝 {char_cnt} Zeichen")
                                    meta_line = " · ".join(meta_parts)

                                    st.markdown(
                                        f"**[{clean_title}]({safe_link})**\n\n"
                                        f"<div style='font-size:0.8rem; color:#64748b; margin-top:0.15rem; margin-bottom:0.4rem;'>{meta_line}</div>",
                                        unsafe_allow_html=True,
                                    )

                                    with st.expander("📖 Gespeichertes anzeigen", expanded=False):
                                        if art.images:
                                            img_cols = st.columns(min(len(art.images), 2))
                                            for i_idx, img_entry in enumerate(art.images):
                                                if isinstance(img_entry, dict):
                                                    b64 = img_entry.get("data_b64", "")
                                                    mime = img_entry.get("mime_type", "image/jpeg")
                                                    data_uri = f"data:{mime};base64,{b64}" if b64 else ""
                                                else:
                                                    data_uri = str(img_entry)
                                                if data_uri:
                                                    with img_cols[i_idx % len(img_cols)]:
                                                        st.markdown(
                                                            f'<img src="{data_uri}" style="max-width:100%; border-radius:8px; margin-bottom:6px;" alt="Archivbild {i_idx + 1}" />',
                                                            unsafe_allow_html=True,
                                                        )
                                        if art.content_text:
                                            for paragraph in art.content_text.split("\n\n"):
                                                p_clean = paragraph.strip()
                                                if p_clean:
                                                    st.markdown(p_clean)
                                        else:
                                            st.caption("Kein Textinhalt gespeichert.")

                                    col_act_dl, col_act_del = st.columns([4.2, 0.8], vertical_alignment="center", wrap=False)
                                    with col_act_dl:
                                        st.download_button(
                                            label="⬇️ Download",
                                            data=lambda a=art: generate_offline_article_html(a),
                                            file_name=f"artikel_{art_slug}.html",
                                            mime="text/html",
                                            on_click="ignore",
                                            key=f"dl_art_{art_hash}_{idx}",
                                            help="Diesen Offline-Artikel als eigenständige HTML-Datei herunterladen.",
                                        )
                                    with col_act_del:
                                        st.button(
                                            "",
                                            icon=":material/delete:",
                                            key=f"read_del_arch_{art_hash}_{idx}",
                                            type="tertiary",
                                            help="Diesen Offline-Artikel aus dem Archiv entfernen",
                                            on_click=on_delete_offline_article,
                                            args=(art.url, category, feed_name),
                                        )

                    if len(feed_articles) > len(visible_articles):
                        rem = len(feed_articles) - len(visible_articles)
                        nxt = min(DEFAULT_ARCHIVE_PAGE_SIZE, rem)
                        c_m1, c_m2, c_m3 = st.columns([1, 2, 1])
                        with c_m2:
                            if st.button(
                                f"▼ Weitere {nxt} von {rem} Offline-Artikeln laden",
                                key=f"btn_more_arch_{feed_hash}",
                                use_container_width=True,
                            ):
                                st.session_state[limit_key] = curr_limit + DEFAULT_ARCHIVE_PAGE_SIZE
                                st.session_state.setdefault("persisted_open_archive_cats", set()).add(category)
                                st.session_state.setdefault("persisted_open_archive_feeds", set()).add(feed_name)
                                st.rerun()

    # --- 4. Aufklappbarer Verwaltungs-Block & Settings-Backups ganz unten ---
    _render_archive_management_block(working_config, offline_feeds)
    _render_settings_backups_block(working_config)
