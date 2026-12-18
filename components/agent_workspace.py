"""Durable planning conversation with active Trip and proposal cards."""
from __future__ import annotations

import sqlite3
import uuid

import streamlit as st

from components.i18n import current_locale, tr
from core.agent_runtime import AgentRuntime
from core.agent_store import AgentStore
from core.ai_service import AIPolicy, is_byok_active
from core.service_errors import service_error
from core.trip import evaluate


def _attempt(action):
    try:
        return action()
    except (ValueError, OSError, sqlite3.Error) as exc:
        st.error(str(service_error(exc)))
    return None


def _queue_review(proposal_id, choice, reject, session_id):
    st.session_state["awa_review_action"] = {"proposal_id": proposal_id, "choice": choice,
                                           "reject": reject, "session_id": session_id}


def _proposal(proposal, catalog, locale: str = "zh_CN"):
    from components.trip_planner import render_draft_preview

    with st.container(border=True):
        if proposal["kind"] == "create":
            st.subheader(tr("awa_prop_create_title", locale=locale))
            options = proposal["preview"]["alternatives"]
            choice = st.radio(tr("awa_prop_choose", locale=locale), list(range(len(options))),
                              format_func=lambda i: options[i]["label"], key=f"awa_choice_{proposal['id']}")
            st.write(options[choice]["reason"])
            render_draft_preview(options[choice]["plan"], catalog)
            label = tr("awa_prop_adopt_draft", locale=locale)
        elif proposal["kind"] == "travelogue":
            st.subheader(tr("awa_prop_travelogue_title", locale=locale))
            choice = 0
            st.text(proposal["preview"]["title"])
            st.text(proposal["preview"]["text"])
            st.caption(proposal["preview"]["warning"])
            for block in proposal["preview"]["blocks"]:
                st.caption(tr("awa_prop_fact_basis", locale=locale, date=block["date"], name=block["name"], source=block["source"]))
            label = tr("awa_prop_adopt_travelogue", locale=locale)
        else:
            st.subheader(tr("awa_prop_edit_title", locale=locale))
            choice = 0
            names = {p["id"]: p["name"] for p in catalog["locations"]}
            for diff in proposal["preview"]["diffs"]:
                for before, after in zip(diff["before"]["days"], diff["after"]["days"]):
                    if before != after:
                        st.write(before["date"])
                        for title, day in ((tr("awa_prop_before", locale=locale), before), (tr("awa_prop_after", locale=locale), after)):
                            st.write(title + "：" + " → ".join(
                                f"{names.get(s['location_id'], s['location_id'])} {tr('awa_prop_min_unit', locale=locale, minutes=s['stay_min'])}" for s in day["stops"]))
                        before_end = f"{before['end_min']//60:02d}:{before['end_min']%60:02d}"
                        after_end = f"{after['end_min']//60:02d}:{after['end_min']%60:02d}"
                        st.caption(tr("awa_prop_end_time", locale=locale, before=before_end, after=after_end))
            render_draft_preview(proposal["preview"]["plan"], catalog)
            label = tr("awa_prop_apply_edit", locale=locale)
        adopt, cancel = st.columns(2)
        with adopt:
            st.button(label, key=f"awa_approve_{proposal['id']}", type="primary", width="stretch",
                      on_click=_queue_review, args=(proposal["id"], choice, False, proposal["session_id"]))
        with cancel:
            st.button(tr("awa_prop_cancel", locale=locale), key=f"awa_reject_{proposal['id']}", width="stretch",
                      on_click=_queue_review, args=(proposal["id"], 0, True, proposal["session_id"]))


def render_agent_workspace(agent, store, token, catalog, api_key="", *, retriever=None, amap_key=""):
    locale = current_locale()
    st.header(tr("awa_title", locale=locale))
    st.caption(tr("awa_subtitle", locale=locale))
    if not store or not token:
        st.info(tr("awa_identity_wait", locale=locale))
        from components.discover import render_discover
        render_discover(agent, retriever or agent.retriever, amap_key, api_key, catalog,
                        store=store, token=token)
        return
    persistence = _attempt(lambda: AgentStore(store))
    if persistence is None:
        return
    sessions = _attempt(lambda: persistence.sessions(token))
    if sessions is None:
        return
    if not sessions:
        session = _attempt(lambda: persistence.new_session(token))
        if session is None:
            return
        sessions = [session]
    ids = [s["id"] for s in sessions]
    titles = {s["id"]: s["title"] for s in sessions}
    if st.session_state.get("awa_session") not in ids:
        st.session_state["awa_session"] = ids[0]
    next_session = st.session_state.pop("awa_next_session", None)
    if next_session in ids:
        st.session_state["awa_session"] = next_session
    left, right = st.columns([3, 1])
    with left:
        session_id = st.selectbox(tr("awa_continue_chat", locale=locale), ids, format_func=titles.get, key="awa_session")
    with right:
        if st.button(tr("awa_new_chat", locale=locale), key="awa_new_session", width="stretch"):
            session = _attempt(lambda: persistence.new_session(token))
            if session:
                # The selectbox key can only change before its next render.
                st.session_state["awa_next_session"] = session["id"]
                st.rerun()
    session = _attempt(lambda: persistence.session(token, session_id))
    if session is None:
        return
    runtime = AgentRuntime(store, catalog, search=agent.search_service, persistence=persistence)
    if api_key:
        usage = store.ai_usage(token)
        if is_byok_active():
            st.caption(tr("awa_usage_byok", locale=locale, calls=usage.get("byok_calls", 0)))
        else:
            policy = AIPolicy.from_environment()
            st.caption(tr("awa_usage_server", locale=locale, calls=usage["calls"], limit=policy.owner_limit))
    review = st.session_state.pop("awa_review_action", None)
    if review:
        if review["session_id"] != session_id:
            st.error(tr("awa_session_changed", locale=locale))
        else:
            result = _attempt(lambda: runtime.approve(token, review["proposal_id"],
                               choice=review["choice"], reject=review["reject"]))
            if result and result.get("error"):
                st.error(result["error"]["message"])
            session = persistence.session(token, session_id)
    pending_request = st.session_state.get("awa_pending_request")
    if pending_request and pending_request["session_id"] == session_id:
        received = persistence.find_request(token, session_id, pending_request["request_id"], pending_request["query"])
        if received:
            st.session_state.pop("awa_pending_request", None)
        elif st.button(tr("awa_retry_last", locale=locale), key="awa_retry_submission"):
            result = agent.run(pending_request["query"], api_key=api_key, store=store, token=token,
                               catalog=catalog, session_id=session_id, request_id=pending_request["request_id"])
            if not result.get("error") or result.get("task_id"):
                st.session_state.pop("awa_pending_request", None)
                st.rerun()
            else:
                st.error(result["response"])
    trips = store.list_personal_trips(token)
    drafts = store.list_personal_drafts(token)
    choices = {f"draft:{r['id']}": (r, True) for r in drafts}
    choices.update({f"trip:{r['id']}": (r, False) for r in trips})
    with st.expander(tr("awa_pick_trip_expander", locale=locale)):
        if choices:
            draft_prefix = tr("awa_draft_prefix", locale=locale)
            saved_prefix = tr("awa_saved_prefix", locale=locale)
            labels = {key: (draft_prefix if draft else saved_prefix) + r["plan"]["requirements"]["title"]
                      for key, (r, draft) in choices.items()}
            selected = st.selectbox(tr("awa_my_trips_label", locale=locale), list(choices), format_func=labels.get,
                                    key=f"awa_trip_picker_{session_id}")
            if st.button(tr("awa_bind_here", locale=locale), key=f"awa_bind_{session_id}"):
                record, draft = choices[selected]
                if _attempt(lambda: persistence.bind_trip(token, session_id, record["id"], draft=draft)):
                    st.rerun()
        else:
            st.caption(tr("awa_pick_trip_empty", locale=locale))
    for message in session["messages"]:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
            result = message.get("result", {})
            if result.get("candidates"):
                for row in result["candidates"][:8]:
                    st.write(row.get("cn", ""))
                    st.caption(row.get("summary", ""))
            if result.get("spots"):
                for row in result["spots"][:8]:
                    st.write(row.get("name", ""))
    active = session["active_trip"]
    proposals = _attempt(lambda: persistence.proposals(token, session_id)) or []
    pending_proposals = [p for p in proposals if p["state"] == "pending"]
    if active:
        record = (store.get_personal_draft(token, active["id"]) if active["draft"]
                  else store.get_personal_trip(token, active["id"]))
        if record:
            with st.container(border=True):
                st.subheader(record["plan"]["requirements"]["title"])
                st.caption(tr("awa_status_draft", locale=locale) if active["draft"] else tr("awa_status_saved", locale=locale))
                names = {p["id"]: p["name"] for p in catalog["locations"]}
                if active["draft"]:
                    check = evaluate(record["plan"], catalog, record.get("events", []))
                else:
                    from core.journey import JourneyService
                    check = JourneyService(store, catalog).check(token, record)
                for day in check["days"]:
                    st.write(day["date"] + "：" + " → ".join(names.get(r["location_id"], r["location_id"]) for r in day["rows"]))
                for issue in check["issues"][:4]:
                    st.caption(issue["message"])
                open_editor, save = st.columns(2)
                with open_editor:
                    if st.button(tr("awa_open_editor", locale=locale), key=f"awa_open_{session_id}"):
                        from components.map_trip import open_handbook
                        values = ({"awp_mode": "draft", "awp_draft_id": active["id"]} if active["draft"]
                                  else {"awp_mode": "detail", "awp_selected": active["id"]})
                        open_handbook("personal", **values)
                with save:
                    if pending_proposals:
                        st.caption(tr("awa_resolve_proposal_first", locale=locale))
                    if active["draft"] and st.button(tr("awa_save_trip", locale=locale), key=f"awa_save_{session_id}", disabled=bool(pending_proposals)):
                        result = _attempt(lambda: runtime.run(token, "保存这份行程", session_id=session_id,
                                          request_id=uuid.uuid4().hex, api_key=api_key))
                        if result and not result.get("error"):
                            st.rerun()
                        elif result:
                            st.error(result["response"])
        else:
            st.warning(tr("awa_trip_deleted", locale=locale))
    if active and not active["draft"] and record:
        from components.after_trip import render_after_trip
        render_after_trip(store, token, record, catalog, runtime, session_id, pending_proposals)
    for proposal in pending_proposals:
        _proposal(proposal, catalog, locale=locale)
    if session["active_task"]:
        task = persistence.task(token, session["active_task"])
        retryable = task.get("response", {}).get("error", {}).get("code") not in {"budget_exceeded", "proposal_stale", "version_conflict", "not_found"} if task.get("response") else True
        if task["status"] in {"running", "blocked"} and retryable:
            st.caption(tr("awa_resume_hint", locale=locale))
            if st.button(tr("awa_resume_btn", locale=locale), key=f"awa_resume_{task['id']}"):
                result = _attempt(lambda: runtime.resume(token, task["id"], api_key=api_key))
                if result and not result.get("error"):
                    st.rerun()
                elif result:
                    st.error(result["response"])
    if not api_key:
        st.info(tr("awa_no_key_info", locale=locale))
    st.caption(tr("awa_example_hint", locale=locale))
    prompt = st.chat_input(tr("awa_chat_placeholder", locale=locale), key="awa_chat_input")
    if prompt:
        request_id = uuid.uuid4().hex
        st.session_state["awa_pending_request"] = {"session_id": session_id, "request_id": request_id, "query": prompt}
        with st.spinner(tr("awa_spinner", locale=locale)):
            result = agent.run(prompt, api_key=api_key, store=store, token=token, catalog=catalog,
                               session_id=session_id, request_id=request_id)
        st.session_state.pop("awa_pending_request", None)
        if result.get("error") and not result.get("task_id"):
            st.error(result["response"])
        else:
            st.rerun()
