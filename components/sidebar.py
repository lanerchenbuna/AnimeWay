import html
import os

import streamlit as st

from components.i18n import LANGUAGE_OPTIONS, current_locale, tr
from components.state import MAX_ITINERARY_ITEMS
from components.ui import render_direction_icon


def render_sidebar() -> tuple[str, str]:
    with st.sidebar:
        locale = current_locale()
        st.markdown(
            f"""
<div class="sidebar-brand">
    <div class="sidebar-brand__mark" aria-hidden="true">{render_direction_icon()}</div>
    <div>
        <div class="sidebar-brand__kicker">{tr("sidebar_kicker", locale=locale)}</div>
        <div class="sidebar-brand__title">{tr("sidebar_title", locale=locale)}</div>
    </div>
</div>
""",
            unsafe_allow_html=True,
        )

        labels_by_locale = {value: label for label, value in LANGUAGE_OPTIONS.items()}
        st.selectbox(
            tr("language", locale=locale),
            options=list(labels_by_locale),
            format_func=labels_by_locale.get,
            key="locale",
        )

        theme_labels = {
            "明亮": tr("theme_light", locale=locale),
            "深色": tr("theme_dark", locale=locale),
        }
        st.radio(tr("appearance_label", locale=locale), list(theme_labels), format_func=theme_labels.get,
                 horizontal=True, key="aw_theme")
        with st.expander(tr("connect_title", locale=locale), expanded=False):
            st.caption(tr("connect_help", locale=locale))
            dashscope_key_input = st.text_input(tr("dashscope_input_label", locale=locale), type="password", key="dashscope_key")
            amap_key_input = st.text_input(tr("amap_input_label", locale=locale), type="password", key="amap_key")
            st.caption(tr("connect_note", locale=locale))

        amap_key = amap_key_input.strip() if amap_key_input else ""
        user_dashscope_key = str(dashscope_key_input).strip() if dashscope_key_input else ""
        dashscope_key = user_dashscope_key
        if not amap_key:
            amap_key = os.getenv("AMAP_API_KEY", "").strip()
        if not dashscope_key:
            dashscope_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
        if user_dashscope_key:
            st.caption(tr("byok_key_active", locale=locale))
        elif os.getenv("DASHSCOPE_API_KEY"):
            st.caption(tr("server_key", locale=locale))

        st.divider()
        bag_header = tr("bag_count", locale=locale, count=len(st.session_state["itinerary"]), limit=MAX_ITINERARY_ITEMS)
        with st.expander(bag_header, expanded=bool(st.session_state["itinerary"])):
            if st.session_state["itinerary"]:
                for idx, item in enumerate(st.session_state["itinerary"], start=1):
                    name = html.escape(str(item.get("cn") or item.get("name") or "—"))
                    anime = html.escape(str(item.get("_anime_name") or tr("unknown_anime", locale=locale)))
                    st.markdown(
                        f'<div class="bag-item"><b>{idx:02d}</b><span>{name}<small>{anime}</small></span></div>',
                        unsafe_allow_html=True,
                    )
                st.success(tr("bag_ready", locale=locale))
            else:
                st.caption(tr("bag_empty", locale=locale))

        footer_sub = html.escape(tr("sidebar_footer_sub", locale=locale))
        st.markdown(
            '<div class="sidebar-footer"><span class="signal-dot"></span>'
            f"AnimeWay · Tokyo Pilot<br><small>{footer_sub}</small></div>",
            unsafe_allow_html=True,
        )

    return amap_key, dashscope_key
