"""Private recap, concrete public preview, manual photo assistance and next Trip."""
from datetime import timedelta
import os
import sqlite3
import uuid

import streamlit as st

from core.after_trip import AfterTripService
from core.journal import today
from core.service_errors import service_error


def _attempt(action):
    try:
        return action()
    except (ValueError, OSError, sqlite3.Error) as exc:
        st.warning(str(service_error(exc)))
        return None


def _open_records(trip_id, entry_id=None):
    from components.map_trip import open_handbook
    values = {"awj_mode": "足迹", "awj_import_trip": trip_id}
    if entry_id:
        values["awj_pending_entry"] = entry_id
    open_handbook("journal", **values)


def render_after_trip(store, token, record, catalog, runtime, session_id, pending):
    service = AfterTripService(store, catalog)
    facts = service.facts(token, record["id"])
    prefix = f"awa_after_{session_id}_{record['id']}"
    with st.expander("巡礼回顾、游记与下一次出发", expanded=record["state"] == "ended"):
        st.write(facts["summary"])
        st.caption(facts["warning"])
        for fact in facts["evidence"][:30]:
            stay = "实际停留未知" if fact["stay_min"] is None else f"实际停留 {fact['stay_min']} 分钟"
            st.write(f"{fact['date']} · {fact['name']} · {stay}")
        if st.button("整理本次私人游记（无需 AI Key）", key=f"{prefix}_generate", disabled=bool(pending) or not facts["evidence"]):
            result = _attempt(lambda: runtime.run(token, "整理这次巡礼的游记", session_id=session_id, request_id=uuid.uuid4().hex, api_key=""))
            if result and not result.get("error"):
                st.rerun()
        if st.button("管理本次足迹与照片", key=f"{prefix}_records"):
            _open_records(record["id"])
        media = service.media(token, record["id"])
        for item in media["locations"]:
            st.caption(f"{item['name']}：{item['photo_count']} 张已附照片；{len(item['scene_candidates'])} 个已有来源场景。图片识别与上传 AI 均未启用。")
            if item["entry_id"] and st.button("核对照片与场景配对", key=f"{prefix}_media_{item['entry_id']}"):
                _open_records(record["id"], item["entry_id"])
        drafts = sorted(service.store.travelogues(token, record["id"]), key=lambda d: d["updated_at"], reverse=True)
        if drafts:
            ids = [d["id"] for d in drafts]
            titles = {d["id"]: d["title"] for d in drafts}
            selected = st.selectbox("已保存的私人游记", ids, format_func=titles.get, key=f"{prefix}_draft")
            item = next(d for d in drafts if d["id"] == selected)
            stale = item["basis_hash"] != facts["basis_hash"]
            if stale:
                st.warning("这份旧稿的确认依据已变化；可私密查看和下载，重新整理后才能分享。")
            st.text(item["text"])
            key = f"{prefix}_{item['id']}_{item['revision']}"
            with st.form(f"{key}_edit"):
                title = st.text_input("私人游记标题", item["title"], max_chars=120, key=f"{key}_title")
                reflection = st.text_area("私人感想（不发送 AI，不进入默认分享）", item["reflection"], max_chars=3000, key=f"{key}_reflection")
                submit = st.form_submit_button("保存标题与私人感想")
            if submit and _attempt(lambda: service.store.edit_travelogue(token, item["id"], item["revision"], title=title, reflection=reflection)):
                st.rerun()
            download = item["title"] + "\n\n" + item["text"] + ("\n\n私人感想：\n" + item["reflection"] if item["reflection"] else "")
            st.download_button("下载私人游记文本", download, file_name="animeway-travelogue.txt", key=f"{key}_download")
            _sharing(service, token, item, catalog, key, stale)
            if st.button("删除此私人游记并撤下关联分享", key=f"{key}_delete"):
                service.store.delete_travelogue(token, item["id"], item["revision"])
                st.rerun()
        _rediscovery(service, token, record, catalog, runtime, session_id, prefix, pending)
        shares = service.store.travelogue_shares(token, record["id"], catalog)
        for shared in shares:
            st.caption("游记公开副本 · " + ("已发布" if shared["active"] else "已撤下"))
            if shared["active"]:
                if not shared["available"]:
                    st.caption("原确认依据已变化，公开副本当前不可读；可撤下旧副本并重新整理。")
                base = os.getenv("ANIMEWAY_PUBLIC_URL", "").rstrip("/")
                st.code(f"{base}/?share={shared['id']}" if base else f"?share={shared['id']}", language=None)
                if st.button("撤下此游记分享", key=f"{prefix}_revoke_{shared['id']}"):
                    service.store.revoke_share(token, shared["id"])
                    st.rerun()


def _sharing(service, token, item, catalog, key, stale):
    entries = {b["entry_id"] for b in item["blocks"] if b["entry_id"]}
    photos = {p["id"]: p for p in service.store.photos(token) if p["entry_id"] in entries and p["rights"] == "own" and p["scope"] == "share_allowed"}
    with st.form(f"{key}_sharing"):
        selected = st.multiselect("明确选择本次公开照片（至多四张）", list(photos), format_func=lambda pid: f"本人照片 {pid[:8]}", key=f"{key}_photos")
        submit = st.form_submit_button("预览游记公开副本", disabled=stale)
    preview_key = f"{key}_share_preview"
    if submit:
        preview = _attempt(lambda: service.store.preview_travelogue_share(token, item["id"], item["revision"], catalog, photo_ids=selected))
        if preview:
            st.session_state[preview_key] = {"public": preview, "request_id": uuid.uuid4().hex}
    saved = st.session_state.get(preview_key)
    if saved:
        public = saved["public"]
        st.text(public["title"])
        st.text(public["text"])
        st.write([{ "回顾日序": d["day"], "确认地点": [s["name"] for s in d["stops"]]} for d in public["days"]])
        for pid in public["photo_ids"]:
            if pid in photos:
                from components.journal import photo_inline
                photo_inline(photos[pid]["image"], label="即将公开的本人照片")
        st.caption(public["warning"])
        confirm = st.checkbox("我已核对公开标题、确认事实和所选照片权利", key=f"{key}_share_confirm")
        if st.button("发布这份游记公开副本", key=f"{key}_publish", disabled=not confirm or stale):
            result = _attempt(lambda: service.store.publish_travelogue(token, item["id"], item["revision"], public, catalog, request_id=saved["request_id"]))
            if result:
                st.session_state.pop(preview_key, None)
                st.rerun()


def _rediscovery(service, token, record, catalog, runtime, session_id, prefix, pending):
    suggestions = service.rediscovery(token, record["id"])
    candidates = {r["location_id"]: r for r in suggestions["candidates"]}
    st.subheader("下一次巡礼候选")
    if not candidates:
        st.caption("当前没有符合明确兴趣与未访条件的精选候选；可先去探索地点关注或收藏。")
        return
    for candidate in candidates.values():
        st.write(candidate["name"])
        st.caption(candidate["reason"] + "；访问条件仍需核查。")
    with st.form(f"{prefix}_next_form"):
        ids = st.multiselect("选择下一次想去的 1—3 个地点", list(candidates), format_func=lambda i: candidates[i]["name"], key=f"{prefix}_next_ids")
        day = st.date_input("下一次出发日期（日本时间）", today() + timedelta(days=1), min_value=today(), key=f"{prefix}_next_date")
        submit = st.form_submit_button("生成下一次方案预览（保留原行程）", disabled=bool(pending))
    if submit:
        result = _attempt(lambda: runtime.propose_next_trip(token, session_id=session_id, request_id=uuid.uuid4().hex, date=day.isoformat(), location_ids=ids))
        if result and not result.get("error"):
            st.rerun()
