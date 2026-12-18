/* Dependency-free warm-page outbox. A receipt acknowledges a specific command. */
(() => {
  "use strict";
  let args = null;
  let pending = null;
  let storageOK = true;
  let message = "";
  const origin = window.location.origin;
  const el = (id) => document.getElementById(id);
  const send = (type, extra = {}) => window.parent.postMessage({isStreamlitMessage:true,type,...extra}, origin);
  const validArgs = (a) => /^[a-f0-9]{64}$/.test(a.scope || "") && /^[\w.:-]{1,200}$/.test(a.trip_id || "") && /^\d{4}-\d{2}-\d{2}$/.test(a.date || "");
  const key = () => `animeway.journey.v1.${args.scope}.${args.trip_id}.${args.date}`;
  const uid = () => window.crypto.randomUUID().replaceAll("-", "");
  const clearValue = (kind) => {
    if (args) send("streamlit:setComponentValue", {value:{kind,scope:args.scope,trip_id:args.trip_id,delivery_id:uid()},dataType:"json"});
  };
  function save() {
    try {
      if (pending) window.localStorage.setItem(key(), JSON.stringify(pending));
      else window.localStorage.removeItem(key());
    } catch (_) { storageOK = false; }
  }
  function sync() {
    if (!args || !pending || !navigator.onLine || message.startsWith("需核对")) return;
    send("streamlit:setComponentValue", {value:{kind:"event",scope:args.scope,trip_id:args.trip_id,command:pending,delivery_id:uid()},dataType:"json"});
  }
  function render() {
    const state = pending ? `待同步：${pending.date} ${pending.location_id || "现场时间"} / ${pending.kind}。` : "没有待同步记录。";
    el("state").textContent = `${navigator.onLine ? "浏览器在线" : "浏览器离线"} · ${state}\n${message}${storageOK ? "" : " 浏览器无法持久保存，请勿关闭页面。"}`;
    el("list").textContent = args ? `${args.date} · 下一站：${args.next_name || "当天站点已处理"}\n${(args.checklist || []).join(" → ")}` : "正在连接当天行程";
    for (const button of document.querySelectorAll("[data-kind]")) {
      button.disabled = !args || !!pending || !el("confirmed").checked || !el("time").value || (button.dataset.kind !== "delay" && (!args.location_id || (button.dataset.kind === "visit" && args.blocked)));
    }
    el("retry").disabled = !pending || !navigator.onLine || message.startsWith("需核对");
    el("discard").disabled = !pending;
    el("gps").disabled = !args;
    send("streamlit:setFrameHeight", {height:document.body.scrollHeight + 16});
  }
  for (const button of document.querySelectorAll("[data-kind]")) button.addEventListener("click", () => {
    if (!args || pending || !el("confirmed").checked) return;
    const time = el("time").value;
    if (!/^\d{2}:\d{2}$/.test(time)) return;
    const [hour, minute] = time.split(":").map(Number);
    if (hour > 23 || minute > 59) return;
    const at = hour * 60 + minute;
    if (at < args.latest_min || at < args.start_min) { message = "时间早于开始或已有记录，请核对。"; render(); return; }
    pending = {request_id:uid(),revision:args.revision,date:args.date,kind:button.dataset.kind,at_min:at,location_id:button.dataset.kind === "delay" ? "" : args.location_id};
    message = "";
    save(); render(); sync();
  });
  el("confirmed").addEventListener("change", render);
  el("time").addEventListener("change", render);
  el("retry").addEventListener("click", sync);
  el("discard").addEventListener("click", () => { pending = null; message = "已取消本地待同步记录；已经发送的操作可能已在服务器提交，请核对行程，取消不撤销已提交事件。"; save(); clearValue("cancelled"); render(); });
  el("gps").addEventListener("click", () => {
    if (!args) return;
    const scope = args.scope, trip = args.trip_id;
    if (!navigator.geolocation) { el("gps-state").textContent = "设备不支持定位，请手动输入。"; return; }
    navigator.geolocation.getCurrentPosition((position) => {
      if (!args || args.scope !== scope || args.trip_id !== trip) return;
      const c = position.coords;
      el("gps-state").textContent = `定位精度约 ${Math.ceil(c.accuracy)} 米；请在上方核对并确认实际起点。`;
      send("streamlit:setComponentValue", {value:{kind:"position",scope:args.scope,trip_id:args.trip_id,lat:c.latitude,lon:c.longitude,accuracy_m:c.accuracy,observed_at:new Date(position.timestamp).toISOString(),delivery_id:uid()},dataType:"json"});
    }, () => { el("gps-state").textContent = "定位未获授权、不可用或超时，请手动输入实际起点。"; }, {enableHighAccuracy:true,maximumAge:0,timeout:10000});
  });
  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || event.origin !== origin || event.data?.type !== "streamlit:render") return;
    const next = event.data.args || {};
    if (!validArgs(next)) return;
    document.documentElement?.setAttribute("data-theme", next.theme === "dark" ? "dark" : "light");
    const changed = !args || ["scope","trip_id","date"].some((k) => next[k] !== args[k]);
    args = next;
    if (changed) {
      pending = null; message = ""; storageOK = true; el("confirmed").checked = false;
      el("time").value = args.default_time || "";
      try {
        const raw = window.localStorage.getItem(key());
        if (raw && raw.length < 2000) {
          const saved = JSON.parse(raw);
          if (saved.date === args.date && typeof saved.request_id === "string") pending = saved;
        }
      } catch (_) { storageOK = false; }
    }
    if (pending && args.ack?.request_id === pending.request_id) {
      if (args.ack.ok) { pending = null; message = "已收到服务端回执，现场记录已保存。"; save(); clearValue("idle"); }
      else { message = `${args.ack.retryable ? "同步暂未成功" : "需核对后取消旧记录再重新记录"}：${args.ack.message}`; }
    }
    render();
    if (pending && changed) sync();
  });
  window.addEventListener("online", () => {render();sync();});
  window.addEventListener("offline", render);
  send("streamlit:componentReady", {apiVersion:1});
})();
