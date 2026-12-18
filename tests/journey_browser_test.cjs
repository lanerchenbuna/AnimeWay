/* Browser API harness: exercises the shipped script, without dependencies. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const crypto = require("node:crypto");
const code = fs.readFileSync("assets/journey/journey.js", "utf8");
const storage = new Map();
const scope = "a".repeat(64);
const base = {scope,trip_id:"trip",date:"2026-10-14",revision:2,location_id:"b",next_name:"B",
  start_min:540,latest_min:540,default_time:"10:00",blocked:false,checklist:["B (pending)","C (pending)"]};

function browser(online = true, blockedStorage = false) {
  const events = {}, posted = [], elements = {}, actions = [];
  const create = (id) => elements[id] = {value:"",checked:false,disabled:false,textContent:"",events:{},
    addEventListener(name,fn){this.events[name]=fn;},click(){if(!this.disabled)this.events.click?.();}};
  for(const name of ["state","list","time","confirmed","retry","discard","gps","gps-state"])create(name);
  for(const kind of ["visit","skip","closed","delay"]){const button=create(kind);button.dataset={kind};actions.push(button);}
  const parent = {postMessage:(value,origin)=>posted.push({value,origin})};
  const navigator = {onLine:online,geolocation:{getCurrentPosition(fn){navigator.reply=fn;}}};
  const window = {parent,location:{origin:"https://animeway.example"},crypto,
    localStorage:{getItem(k){if(blockedStorage)throw Error("denied");return storage.get(k)||null;},
      setItem(k,v){if(blockedStorage)throw Error("denied");storage.set(k,v);},removeItem(k){storage.delete(k);}},
    addEventListener:(name,fn)=>events[name]=fn};
  vm.runInNewContext(code,{window,navigator,document:{getElementById:(id)=>elements[id],querySelectorAll:()=>actions,body:{scrollHeight:460}}});
  const render = (args,source=parent,origin="https://animeway.example")=>events.message({source,origin,data:{type:"streamlit:render",args}});
  const values=()=>posted.filter(p=>p.value.type==="streamlit:setComponentValue").map(p=>p.value.value);
  return {events,posted,elements,navigator,parent,render,values};
}

const offline = browser(false);
offline.render(base);
offline.elements.confirmed.checked=true;
offline.elements.confirmed.events.change();
offline.elements.visit.click();
assert.equal(offline.values().length,0,"offline click does not claim a server write");
assert.match(offline.elements.state.textContent,/待同步/);
assert.equal(storage.size,1);
const command = JSON.parse([...storage.values()][0]);
assert.equal(command.location_id,"b");assert.equal(command.revision,2);assert.equal(command.at_min,600);
offline.navigator.onLine=true;offline.events.online();
assert.equal(offline.values()[0].command.request_id,command.request_id);
offline.elements.retry.click();
assert.equal(offline.values()[1].command.request_id,command.request_id,"retry retains idempotency ID");
assert.notEqual(offline.values()[0].delivery_id,offline.values()[1].delivery_id);
assert.equal(offline.elements.visit.disabled,true,"pending command prevents a speculative second visit");

const restarted=browser();restarted.render({...base,revision:3,location_id:"c",next_name:"C"});
assert.equal(restarted.values()[0].command.location_id,"b","fresh connection never retargets pending visit");
assert.equal(restarted.values()[0].command.revision,2);
restarted.render({...base,revision:3,ack:{request_id:command.request_id,ok:false,retryable:false,message:"版本变化"}});
assert.equal(restarted.elements.retry.disabled,true);
assert.equal(storage.size,1,"conflicting command remains reviewable until explicitly discarded");
restarted.elements.discard.click();assert.equal(storage.size,0);
assert.equal(restarted.values().at(-1).kind,"cancelled","discard clears a retained old component command");

const second=browser(false);second.render(base);second.elements.confirmed.checked=true;second.elements.confirmed.events.change();second.elements.skip.click();
const skip=JSON.parse([...storage.values()][0]);
second.render({...base,ack:{request_id:"unrelated",ok:true}});assert.equal(storage.size,1);
second.render({...base,revision:3,ack:{request_id:skip.request_id,ok:true}});assert.equal(storage.size,0);
assert.equal(second.values().at(-1).kind,"idle","receipt clears retained old command before future reconnects");
assert.match(second.elements.state.textContent,/已保存/);

const separate=browser(false);separate.render(base);separate.elements.confirmed.checked=true;separate.elements.confirmed.events.change();separate.elements.visit.click();
const other=browser();other.render({...base,scope:"b".repeat(64)});
assert.equal(other.values().length,0,"another browser profile cannot replay this profile's command");
assert.equal(other.elements.discard.disabled,true);
const hostile=browser();hostile.render(base,{},"https://evil.example");assert.equal(hostile.elements.list.textContent,"");

storage.clear();
const gps=browser();gps.render(base);gps.elements.gps.click();gps.render({...base,scope:"b".repeat(64)});
gps.navigator.reply({coords:{latitude:35.68,longitude:139.76,accuracy:15},timestamp:Date.now()});
assert.equal(gps.values().length,0,"delayed GPS response cannot enter a different profile");
gps.elements.gps.click();gps.navigator.reply({coords:{latitude:35.68,longitude:139.76,accuracy:15},timestamp:Date.now()});
assert.equal(gps.values()[0].kind,"position");assert.equal(gps.values()[0].scope,"b".repeat(64));

const unavailable=browser(false,true);unavailable.render(base);unavailable.elements.confirmed.checked=true;unavailable.elements.confirmed.events.change();unavailable.elements.visit.click();
assert.match(unavailable.elements.state.textContent,/无法持久保存/);
console.log("Mobile browser harness: 8 scenarios passed (offline, retry, reconnect, conflict, receipt, profile, GPS, storage denial).");
