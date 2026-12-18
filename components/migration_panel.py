"""Cross-device migration panel: unified portable archive + 10-minute one-time sync code."""
from __future__ import annotations

import sqlite3
from typing import Any
import uuid

import streamlit as st

from core.service_errors import ServiceError


def _format_summary(result: dict[str, Any]) -> str:
    if result.get("already_imported"):
        return "此迁移内容已在当前设备导入过，未重复创建副本。"
    return (
        f"迁移成功：已恢复个人行程 {result.get('personal_trips_added', 0)} 份、"
        f"未保存草案 {result.get('drafts_added', 0)} 份、"
        f"私人游记 {result.get('travelogues_added', 0)} 份、"
        f"巡礼足迹 {result.get('entries_added', 0)} 条、"
        f"照片 {result.get('photos_added', 0)} 张、"
        f"愿望清单 {result.get('wishlist_added', 0)} 项。"
    )


def render_migration_panel(
    store: Any,
    token: str | None,
    catalog: dict[str, Any],
    *,
    key_prefix: str = "aw_mig",
) -> None:
    """Render desktop <-> mobile migration controls inside an expander."""
    with st.expander("跨设备迁移（电脑规划 → 手机使用：一次性迁移码／全量归档包）"):
        if not store or not token or not hasattr(store, "export_portable_bundle"):
            st.info("匿名身份连接完成后即可生成跨设备迁移码或导出全量归档包。")
            return

        st.caption(
            "无需注册账号即可把「已保存 Trip、未保存草案、私人游记、足迹与照片、愿望清单」"
            "完整带到手机。恢复后在目标设备形成独立私人副本，不持久化明文身份凭据。"
        )
        col_code, col_file = st.columns(2)

        with col_code:
            st.markdown("**方式一：10 分钟一次性迁移码（同站点最快）**")
            st.caption("在电脑生成短时加密迁移码，在手机打开同一站点输入即可，使用一次或超时即刻销毁。")
            if st.button("生成 10 分钟一次性迁移码", key=f"{key_prefix}_gen_code"):
                try:
                    issued = store.create_sync_code(token)
                    st.session_state[f"{key_prefix}_issued"] = issued
                except (ServiceError, ValueError, OSError, sqlite3.Error) as exc:
                    st.error(str(exc))

            issued_state = st.session_state.get(f"{key_prefix}_issued")
            if isinstance(issued_state, dict) and issued_state.get("code"):
                st.code(str(issued_state["code"]), language="text")
                st.caption(f"有效期至（UTC）：{issued_state.get('expires_at', '')} · 仅限使用一次")

            code_input = st.text_input(
                "在当前设备接收：输入另一台设备的迁移码",
                placeholder="AW-XXXX-XXXX-XXXX",
                key=f"{key_prefix}_code_input",
                max_chars=32,
            )
            if st.button(
                "使用迁移码恢复到此设备",
                key=f"{key_prefix}_redeem_btn",
                disabled=not code_input.strip(),
            ):
                req_key = f"{key_prefix}_redeem_req"
                req_id = st.session_state.get(req_key) or uuid.uuid4().hex
                st.session_state[req_key] = req_id
                try:
                    outcome = store.redeem_sync_code(
                        token,
                        code_input,
                        request_id=req_id,
                        catalog=catalog,
                    )
                    st.session_state.pop(req_key, None)
                    st.success(_format_summary(outcome))
                except (ServiceError, ValueError, OSError, sqlite3.Error) as exc:
                    st.session_state.pop(req_key, None)
                    st.error(str(exc))

        with col_file:
            st.markdown("**方式二：单文件全量归档包（跨服务器／长期离线备份）**")
            st.caption("合并全部行程、未保存草案、游记、足迹与照片为单个 `.animeway.json` 文件。")
            try:
                bundle_json = store.export_portable_bundle(token)
                st.download_button(
                    "下载全量归档包 (.animeway.json)",
                    data=bundle_json.encode("utf-8"),
                    file_name="animeway-full-archive.animeway.json",
                    mime="application/json",
                    key=f"{key_prefix}_download_bundle",
                )
            except (ServiceError, ValueError, OSError, sqlite3.Error) as exc:
                st.error(str(exc))

            uploaded = st.file_uploader(
                "从全量归档包恢复",
                type=["json"],
                key=f"{key_prefix}_upload_bundle",
            )
            if uploaded is not None:
                try:
                    raw_text = uploaded.getvalue().decode("utf-8")
                    preview = store.import_portable_bundle(
                        token,
                        raw_text,
                        catalog=catalog,
                        preview=True,
                    )
                    counts = preview["counts"]
                    st.caption(
                        f"包内包含：行程 {counts['personal_trips']} 份、草案 {counts['drafts']} 份、"
                        f"游记 {counts['travelogues']} 份、足迹 {counts['entries']} 条、"
                        f"照片 {counts['photos']} 张、愿望 {counts['wishlist']} 项。"
                    )
                    if preview["already_imported"]:
                        st.info("该归档包已在此设备导入过。")
                    elif st.button("确认导入全量归档包", key=f"{key_prefix}_import_btn"):
                        outcome = store.import_portable_bundle(
                            token,
                            raw_text,
                            request_id=uuid.uuid4().hex,
                            catalog=catalog,
                        )
                        st.success(_format_summary(outcome))
                except (UnicodeDecodeError, ServiceError, ValueError, OSError, sqlite3.Error) as exc:
                    st.error(str(exc))
