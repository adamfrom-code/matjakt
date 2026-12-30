import test from "node:test";
import assert from "node:assert/strict";
import {createSharedMatmotet, sharedWeekDocument, mayPushSharedShopping, SHARED_MEETING_FORMAT} from "../frontend/app/src/services/matmotet-shared.js";

// Different client objects; the same CAS semantics as PR #280.
// No network or production data. Separate context caches deliberately keep
// old revisions until explicit refresh.
const weekKey = "2026-12-28";
const members = [{userId:1,displayName:"Adam"},{userId:2,displayName:"Isak"}];
const candidates = [{id:"a",namn:"Köttbullar"},{id:"b",namn:"Lax"},{id:"c",namn:"Pannkakor"}];
function world() {
  let stored, writes=0, shopping={manual:"PURCHASED"};
  const client = (userId,canManage,currentPlan=["a"])=>{
    const ctx = {scope:"100:"+userId,currentMemberId:userId,canManage,weekKey,currentPlan,
      maxDinners:4,members,candidates,eligibleRecipeIds:["a","b","c"],entryKnown:true,entry:stored};
    let applies=[];
    const panel=createSharedMatmotet({
      save:async (scope,body,revision)=>{
        if ((stored?.revision??0)!==revision) throw Object.assign(new Error("conflict"),{status:409});
        stored={body,revision:++writes};
        return {doc:"week",revision:writes};
      },
      refresh:async()=>{ctx.entry=stored;ctx.entryKnown=true;},
      onSaved:(scope,entry)=>{ctx.entry=entry;},
      onApply:(scope,plan)=>{applies.push(plan);ctx.currentPlan=plan;},
      onChange:()=>{},
    });
    const act=(matmoteAction,other={})=>panel.act(ctx,{matmoteAction,...other});
    return {ctx,panel,act,applies,refresh:()=>act("refresh")};
  };
  return {client,get stored(){return stored;},get writes(){return writes;},shopping};
}
test("två telefoner delar utkast, barn väljer, förälder godkänner och båda antar uttryckligen", async()=>{
  const w=world(), a=w.client(1,true), b=w.client(2,false,["c"]);
  await a.act("start");
  await a.act("assign",{matmoteDay:"0",matmoteMember:"2"});
  await b.refresh();
  assert.match(b.panel.markup(b.ctx),/Isak väljer/);
  assert.match(b.panel.markup(b.ctx),/Pannkakor/);
  await b.act("choose",{matmoteDay:"0",matmoteRecipe:"b"});
  await a.refresh();
  await a.act("review",{matmoteDay:"0"});
  await a.act("approve-week");
  assert.equal(w.stored.body.kind,"approved");
  assert.equal(a.applies.length,0);
  await b.refresh();
  assert.deepEqual(b.ctx.currentPlan,["c"]);
  assert.match(b.panel.markup(b.ctx),/Använd familjens vecka här/);
  await b.act("apply");
  await a.act("apply");
  assert.deepEqual(a.ctx.currentPlan,["b"]);
  assert.deepEqual(b.ctx.currentPlan,["b"]);
  assert.equal(w.shopping.manual,"PURCHASED");
});
test("föråldrad revision ger synlig konflikt och inget tyst omförsök",async()=>{
  const w=world(), a=w.client(1,true), b=w.client(2,false);
  await a.act("start"); await a.act("assign",{matmoteDay:"0",matmoteMember:"2"});
  await b.refresh();
  await a.act("assign",{matmoteDay:"1",matmoteMember:"1"});
  const revision=w.writes;
  await b.act("choose",{matmoteDay:"0",matmoteRecipe:"b"});
  assert.equal(w.writes,revision);
  assert.match(b.panel.markup(b.ctx),/En annan familjemedlem hann ändra/);
  await b.act("choose",{matmoteDay:"0",matmoteRecipe:"b"});
  assert.equal(w.writes,revision);
  await b.refresh();
  await b.act("choose",{matmoteDay:"0",matmoteRecipe:"b"});
  assert.equal(w.stored.body.meeting.days[1].assignedMemberId,"1");
  assert.equal(w.stored.body.meeting.days[0].selectedRecipeId,"b");
});
test("okänt dokumentformat och okänd initial synk skrivs inte över",async()=>{
  const w=world(), a=w.client(1,true);
  a.ctx.entryKnown=false;await a.act("start");assert.equal(w.writes,0);
  a.ctx.entryKnown=true;a.ctx.entry={revision:12,body:{plan:["a"]}};
  await a.act("start");assert.equal(w.writes,0);
  assert.match(a.panel.markup(a.ctx),/annat format/);
  assert.equal(sharedWeekDocument(a.ctx.entry).kind,"unsupported");
});
test("delad lista får bara speglas av admin med matchande meny",()=>{
  const entry={revision:9,body:{format:SHARED_MEETING_FORMAT,kind:"approved",weekKey,plan:["a",null,"b"]}};
  assert.equal(mayPushSharedShopping(entry,{canManage:true,weekKey,currentPlan:["a",null,"b"]}),true);
  assert.equal(mayPushSharedShopping(entry,{canManage:false,weekKey,currentPlan:["a",null,"b"]}),false);
  assert.equal(mayPushSharedShopping(entry,{canManage:true,weekKey,currentPlan:["b"]}),false);
  assert.equal(mayPushSharedShopping(entry,{canManage:true,weekKey:"2027-01-04",currentPlan:["a",null,"b"]}),false);
});
test("förändrat recepturval hindrar att en godkänd vecka tillämpas",async()=>{
  const w=world(),a=w.client(1,true);
  a.ctx.entry={revision:1,body:{format:SHARED_MEETING_FORMAT,kind:"approved",weekKey,plan:["b"]}};
  a.ctx.eligibleRecipeIds=["a","c"];
  await a.act("apply");assert.equal(a.applies.length,0);
  assert.match(a.panel.markup(a.ctx),/passar inte/);
});
test("nätfel ger inte lokal menyändring och kräver uttrycklig hämtning",async()=>{
  const ctx={scope:"100:1",currentMemberId:1,canManage:true,weekKey,currentPlan:["a"],
    maxDinners:4,members,candidates,eligibleRecipeIds:["a","b","c"],entryKnown:true};
  let calls=0,applied=0;
  const panel=createSharedMatmotet({save:async()=>{calls++;throw Error("offline");},
    refresh:async()=>{},onSaved:()=>assert.fail("inget kvitto"),onApply:()=>applied++,onChange:()=>{}});
  await panel.act(ctx,{matmoteAction:"start"});
  assert.match(panel.markup(ctx),/kunde inte bekräfta/);
  await panel.act(ctx,{matmoteAction:"start"});
  assert.equal(calls,1);assert.equal(applied,0);
  await panel.act(ctx,{matmoteAction:"refresh"});
  await panel.act(ctx,{matmoteAction:"start"});
  assert.equal(calls,2);
});
test("om man byter hushåll under väntande skrivning presenteras inte det gamla kvittot",async()=>{
  const ctx={scope:"100:1",currentMemberId:1,canManage:true,weekKey,currentPlan:["a"],
    maxDinners:4,members,candidates,eligibleRecipeIds:["a","b","c"],entryKnown:true};
  let resolve,saved=0;
  const panel=createSharedMatmotet({save:()=>new Promise(r=>resolve=r),refresh:async()=>{},
    onSaved:()=>saved++,onApply:()=>{},onChange:()=>{}});
  const pending=panel.act(ctx,{matmoteAction:"start"});
  panel.markup({...ctx,scope:"200:1"});
  resolve({doc:"week",revision:1});await pending;
  assert.equal(saved,0);
  assert.doesNotMatch(panel.markup({...ctx,scope:"200:1"}),/sparat/);
});
test("V1e: ordinarie klient kopplar dokumentets revision och separat avslagen pilot",async()=>{
  const {readFileSync}=await import("node:fs");
  const {FLAGGOR}=await import("../frontend/app/src/services/flaggor.js");
  const app=readFileSync(new URL("../frontend/app/app.js",import.meta.url),"utf8");
  assert.equal(FLAGGOR["hushall.matmotet.synk"],false);
  assert.match(app,/saveHouseholdDoc\(state.authToken, "week", body, \{\s*expectedRevision/);
  assert.match(app,/state\.household = applySync\(state\.household, \{docs:\{week:entry\}\}\)/);
  assert.match(app,/if \(state\.household\.id !== scope \|\| !mayPushMeetingShopping\(\)\) return;/);
});
