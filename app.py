"""
AnimeWay - AI-Powered Anime Pilgrimage Planner
"""

import base64
from functools import lru_cache
import os
from pathlib import Path
import sqlite3
from typing import Any

import streamlit as st

from components.discover import render_discover
from components.ui import render_app_header, render_planner_hero
from components.i18n import current_locale, tr
from components.identity import private_identity
from components.legacy_transfer import render_legacy_transfer
from components.pilgrimage import render_pilgrimage
from components.backpack import render_backpack
from components.map_explorer import render_map_explorer
from components.map_runtime import map_resource, pilot_index
from components.map_i18n import mtext
from components.sidebar import render_sidebar
from components.state import init_session_state
from components.trip_planner import render_personal_trips, render_trip_creation
from core.ai_service import use_byok_key
from core.private_store import PrivateStore
from core.travelogue_store import TravelogueStore
from core.pilot import load_pilot

ROOT_DIR = Path(__file__).resolve().parent


st.set_page_config(
    page_title="AnimeWay | 次元航线",
    layout="wide",
    page_icon=str(ROOT_DIR / "assets/images/favicon.svg"),
    initial_sidebar_state="auto",
)


@st.cache_resource
def load_agent_resources(resource_key: tuple[str, bytes, str | None]) -> tuple[Any, bool]:
    from core.agent import AnimeRagAgent

    try:
        agent = AnimeRagAgent()
        return agent.retriever, False
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        # A broken explicit snapshot must not stop the handbook/map shell or mix
        # unrelated legacy data into a claimed full snapshot.
        from core.sqlite_retrieval import SQLiteRetriever

        _, path = pilot_index(load_pilot().get("version"))
        return SQLiteRetriever(path), True


@lru_cache(maxsize=2)
def _compiled_css(css_mtime_ns: int, font_mtime_ns: int) -> str:
    del css_mtime_ns, font_mtime_ns
    css = (ROOT_DIR / "assets/style.css").read_text(encoding="utf-8")
    font = ROOT_DIR / "assets/fonts/Geist-variable.woff2"
    if font.exists():
        css = css.replace("__AW_FONT__", base64.b64encode(font.read_bytes()).decode("ascii"))
    return css


def load_css() -> None:
    css_path = ROOT_DIR / "assets/style.css"
    font_path = ROOT_DIR / "assets/fonts/Geist-variable.woff2"
    css_mtime = css_path.stat().st_mtime_ns
    font_mtime = font_path.stat().st_mtime_ns if font_path.exists() else 0
    css = _compiled_css(css_mtime, font_mtime)
    theme = "dark" if st.session_state.get("aw_theme") == "深色" else "light"
    st.markdown(f'<style>{css}</style><span class="aw-theme-{theme}" hidden></span>', unsafe_allow_html=True)


@st.cache_resource
def load_private_store(data_dir: str) -> PrivateStore:
    return TravelogueStore(Path(data_dir) / "private.sqlite3")


def _legacy_trip_count(store: PrivateStore | None, token: str | None) -> int:
    if not store or not token:
        return 0
    try:
        return len(store.list_trips(token))
    except (OSError, sqlite3.Error, ValueError):
        return 0


def main() -> None:
    init_session_state()
    load_css()

    root = os.getenv("ANIMEWAY_SNAPSHOT_DIR") or "knowledge_base/releases"
    try:
        pointer = (Path(root) / "current.json").read_bytes()
    except OSError:
        pointer = b"missing"
    resource_key = (root, pointer, os.getenv("ANIMEWAY_INDEX_DB"))
    retriever, public_fallback = load_agent_resources(resource_key)
    if public_fallback:
        st.warning(mtext("fallback"))
    if (
        "rag_agent" not in st.session_state
        or st.session_state.get("aw_public_resource_key") != resource_key
    ):
        from core.agent import AnimeRagAgent

        st.session_state["rag_agent"] = AnimeRagAgent(retriever=retriever)
        st.session_state["aw_public_resource_key"] = resource_key
    agent = st.session_state["rag_agent"]

    amap_key, dashscope_key = render_sidebar()
    user_byok = bool(str(st.session_state.get("dashscope_key", "")).strip())

    locale = current_locale()
    st.markdown(render_app_header(locale), unsafe_allow_html=True)
    data_dir = os.getenv("ANIMEWAY_DATA_DIR") or str(ROOT_DIR / ".animeway")
    try:
        store = load_private_store(data_dir)
        token = private_identity(store)
    except (OSError, sqlite3.Error, ValueError):
        store, token = None, None
        st.error(tr("private_storage_error", locale=locale))
    catalog = store.catalog(load_pilot()) if store else load_pilot()
    service, version, scope, fallback = map_resource(store, catalog)
    from core.place_links import current_catalog
    extra_ids: set[str] = set()
    if token and store:
        if st.session_state.get("aw_page") == "wishlist":
            extra_ids.update(p["id"] for p in store.list_wishlist(token))
        if st.session_state.get("aw_page") == "location":
            extra_ids.add(st.session_state.get("aw_selected_location", ""))
        if st.session_state.get("aw_page") == "journal":
            extra_ids.update(e["location_id"] for e in store.entries(token))
        if st.session_state.get("aw_selected_trip"):
            saved_trip = store.get_trip(token, st.session_state["aw_selected_trip"])
            extra_ids.update(p["id"] for p in (saved_trip or {}).get("stops", []))
    catalog = current_catalog(service, catalog, extra_ids)
    if st.query_params.get("share"):
        from components.journal import render_public_share

        render_public_share(store, token, catalog, st.query_params.get("share"))
        return
    map_enabled = os.getenv("ANIMEWAY_MAP_ENABLED", "1").lower() not in {"0", "false", "off"}
    tab_catalog = {
        loc: (
            tr("tab_plan", locale=loc),
            tr("tab_explore", locale=loc),
            tr("tab_trips", locale=loc),
        )
        for loc in ("zh_CN", "en_US", "ja_JP")
    }
    label_to_index = {
        text: idx
        for group in tab_catalog.values()
        for idx, text in enumerate(group)
    }
    labels = tab_catalog.get(locale, tab_catalog["zh_CN"])
    planning, exploring, _my_trips = labels
    pending = st.session_state.pop("aw_pending_tab", None)
    if pending:
        tab_idx = (
            1 if pending in {"map", "explore"}
            else 2 if pending in {"handbook", "trips", "personal", "journal"}
            else 0
        )
        st.session_state["aw_active_tab_index"] = tab_idx
        st.session_state["aw_active_tab"] = labels[tab_idx]
    else:
        current_tab = st.session_state.get("aw_active_tab")
        if current_tab in labels:
            st.session_state["aw_active_tab_index"] = labels.index(current_tab)
        elif current_tab in label_to_index:
            tab_idx = label_to_index[current_tab]
            st.session_state["aw_active_tab_index"] = tab_idx
            st.session_state["aw_active_tab"] = labels[tab_idx]
        else:
            tab_idx = st.session_state.get("aw_active_tab_index", 0)
            if type(tab_idx) is not int or not 0 <= tab_idx < len(labels):
                tab_idx = 0
            st.session_state["aw_active_tab_index"] = tab_idx
            st.session_state["aw_active_tab"] = labels[tab_idx]
    tabs = st.tabs(labels, key="aw_active_tab", on_change="rerun")
    active = st.session_state["aw_active_tab"]
    with use_byok_key(user_byok):
        if active == planning:
            with tabs[0]:
                st.markdown(render_planner_hero(load_pilot(), locale), unsafe_allow_html=True)
                pending_plan = st.session_state.pop("aw_pending_plan_view", None)
                if pending_plan == "一句话路书":
                    st.session_state["aw_show_one_liner"] = True
                    st.session_state["aw_plan_view"] = "一句话路书"
                elif pending_plan in {"Agent 连续规划", "表单规划"}:
                    st.session_state["aw_plan_view"] = pending_plan
                show_one_liner = bool(
                    st.session_state.get("aw_show_one_liner")
                    or st.session_state.get("aw_plan_view") == "一句话路书"
                )
                plan_labels = {
                    "Agent 连续规划": tr("plan_mode_agent", locale=locale),
                    "表单规划": tr("plan_mode_form", locale=locale),
                }
                if show_one_liner:
                    plan_labels["一句话路书"] = tr("plan_mode_one_liner", locale=locale)
                if st.session_state.get("aw_plan_view") not in plan_labels:
                    st.session_state["aw_plan_view"] = "Agent 连续规划"
                method = st.radio(
                    tr("plan_method", locale=locale),
                    list(plan_labels),
                    format_func=plan_labels.get,
                    horizontal=True,
                    key="aw_plan_view",
                )
                if method == "Agent 连续规划":
                    from components.agent_workspace import render_agent_workspace
                    render_agent_workspace(agent, store, token, catalog, dashscope_key,
                                           retriever=retriever, amap_key=amap_key)
                elif method == "表单规划":
                    render_trip_creation(store, token, catalog, dashscope_key)
                else:
                    if st.button(tr("plan_return_primary", locale=locale), key="aw_close_one_liner"):
                        st.session_state["aw_show_one_liner"] = False
                        st.session_state["aw_pending_plan_view"] = "Agent 连续规划"
                        st.rerun()
                    st.header(tr("one_liner_title", locale=locale))
                    render_discover(agent, retriever, amap_key, dashscope_key, catalog,
                                    store=store, token=token)
                if method != "一句话路书":
                    with st.expander(tr("plan_more_tools_expander", locale=locale), expanded=False):
                        st.caption(tr("plan_more_tools_hint", locale=locale))
                        if st.button(tr("plan_open_one_liner", locale=locale), key="aw_open_one_liner"):
                            st.session_state["aw_show_one_liner"] = True
                            st.session_state["aw_pending_plan_view"] = "一句话路书"
                            st.rerun()
        elif active == exploring:
            with tabs[1]:
                explore_labels = {
                    "地图探索": tr("explore_mode_map", locale=locale),
                    "手册与地点": tr("explore_mode_handbook", locale=locale),
                    "临时背包": tr("explore_mode_bag", locale=locale),
                }
                choices = (["地图探索"] if map_enabled else []) + ["手册与地点", "临时背包"]
                pending_view = st.session_state.pop("aw_pending_explore_view", None)
                if pending_view in choices:
                    st.session_state["aw_explore_view"] = pending_view
                if st.session_state.get("aw_explore_view") not in choices:
                    st.session_state["aw_explore_view"] = choices[0]
                mode = st.radio(
                    tr("explore_method", locale=locale),
                    choices,
                    format_func=explore_labels.get,
                    horizontal=True,
                    key="aw_explore_view",
                )
                if mode == "地图探索":
                    render_map_explorer(service, store, token, catalog, version, scope, fallback)
                elif mode == "手册与地点":
                    if st.session_state.get("aw_page") not in {"discover", "anime", "location", "route"}:
                        st.session_state["aw_page"] = "discover"
                    render_pilgrimage(store, token, catalog, api_key=dashscope_key,
                                      show_navigation=False)
                else:
                    render_backpack(catalog, store=store, token=token)
        else:
            with tabs[2]:
                if map_enabled and st.session_state.get("awmap_return"):
                    if st.button(tr("return_to_map", locale=locale), key="awmap_return_button"):
                        st.session_state.update(aw_explore_view="地图探索", aw_pending_tab="map")
                        st.rerun()
                if st.session_state.get("aw_my_view", "personal") == "personal":
                    legacy_count = _legacy_trip_count(store, token)
                    if legacy_count > 0:
                        st.info(tr("legacy_detected_notice", locale=locale, count=legacy_count))
                        if st.button(tr("legacy_detected_open", locale=locale), key="aw_top_legacy_notice"):
                            st.session_state.update(aw_my_view="legacy", aw_page="trips", aw_pending_tab="trips")
                            st.rerun()
                    render_personal_trips(store, token, catalog, dashscope_key)
                    with st.expander(tr("my_trips_secondary_expander", locale=locale), expanded=False):
                        st.caption(tr("my_trips_secondary_hint", locale=locale))
                        c_journal, c_wish, c_legacy = st.columns(3)
                        with c_journal:
                            if st.button(tr("legacy_page_journal", locale=locale), key="aw_quick_journal", width="stretch"):
                                st.session_state.update(aw_my_view="legacy", aw_page="journal", aw_pending_tab="trips")
                                st.rerun()
                        with c_wish:
                            if st.button(tr("legacy_page_wishlist", locale=locale), key="aw_quick_wishlist", width="stretch"):
                                st.session_state.update(aw_my_view="legacy", aw_page="wishlist", aw_pending_tab="trips")
                                st.rerun()
                        with c_legacy:
                            if st.button(tr("my_trips_legacy", locale=locale), key="aw_top_legacy", width="stretch"):
                                st.session_state.update(aw_my_view="legacy", aw_page="trips", aw_pending_tab="trips")
                                st.rerun()
                else:
                    if st.button(tr("my_trips_primary", locale=locale), key="aw_top_my_trips"):
                        st.session_state.update(aw_my_view="personal", aw_pending_tab="trips")
                        st.rerun()
                    st.caption(tr("legacy_caption", locale=locale))
                    legacy_pages = [
                        (tr("legacy_page_trips", locale=locale), "trips"),
                        (tr("legacy_page_wishlist", locale=locale), "wishlist"),
                        (tr("legacy_page_journal", locale=locale), "journal"),
                        (tr("legacy_page_rediscovery", locale=locale), "rediscovery"),
                        (tr("legacy_page_settings", locale=locale), "settings"),
                    ]
                    for column, (title, page) in zip(st.columns(len(legacy_pages)), legacy_pages):
                        with column:
                            if st.button(title, key=f"aw_secondary_{page}", width="stretch"):
                                st.session_state.update(aw_page=page, aw_pending_tab="trips")
                                st.rerun()
                    if st.session_state.get("aw_page") not in {"trip", "trips", "wishlist", "settings",
                                                                "journal", "rediscovery", "personal"}:
                        st.session_state["aw_page"] = "trips"
                    render_legacy_transfer(store, token)
                    render_pilgrimage(store, token, catalog, api_key=dashscope_key,
                                      show_navigation=False)


if __name__ == "__main__":
    main()
