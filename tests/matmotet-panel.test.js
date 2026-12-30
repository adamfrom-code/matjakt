import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { calendarWeekKey, createLocalMatmotet, planForLocalApply } from "../frontend/app/src/services/matmotet-panel.js";
import { FLAGGOR } from "../frontend/app/src/services/flaggor.js";

const ctx = {
  scope: "household:1:adult:2",
  canManage: true,
  currentMemberId: "2",
  weekKey: "2026-12-28",
  currentPlan: ["pannkaka"],
  eligibleRecipeIds: ["pannkaka", "soppa", "taco", "fisk"],
  maxDinners: 4,
  members: [{userId: 2, displayName: "Vuxen"}, {userId: 3, displayName: "Barn"}],
  candidates: [{id:"pannkaka", namn:"Pannkaka"}, {id:"soppa", namn:"Soppa"}, {id:"taco", namn:"Taco"}, {id:"fisk", namn:"Fisk"}],
};

const command = (panel, context, action, day = 0, extra = {}) => panel.act(context, {
  matmoteAction: action, matmoteDay: String(day), ...extra,
});
function choose(panel, context, day = 0, recipe = "soppa") {
  command(panel, context, "start");
  command(panel, context, "assign", day, {matmoteMember:"3"});
  command(panel, context, "choose", day, {matmoteRecipe:recipe});
  command(panel, context, "review", day);
}

test("V1c: samma vecka måndag–söndag även över årsskiftet", () => {
  assert.equal(calendarWeekKey(new Date(2026, 11, 28, 12)), "2026-12-28");
  assert.equal(calendarWeekKey(new Date(2027, 0, 3, 12)), "2026-12-28");
  assert.equal(calendarWeekKey(new Date(2027, 0, 4, 12)), "2027-01-04");
});
test("V1c: hela familjen kan välja vid samma skärm, planen ändras först vid slutlig bekräftelse", () => {
  const calls = [];
  const panel = createLocalMatmotet({onApprove: plan => calls.push(plan)});
  choose(panel, ctx);
  assert.deepEqual(calls, []);
  assert.match(panel.markup(ctx), /Godkänn veckan/);
  assert.match(panel.markup(ctx), /Samma skärm/);
  command(panel, ctx, "approve-week");
  assert.deepEqual(calls, [["soppa"]]);
  assert.match(panel.markup(ctx), /Starta matmötet/);
  assert.match(panel.markup(ctx), /Veckan uppdaterades/);
});
test("V1c: ny plan under utkastet kan inte skrivas över; utkast kan avslutas", () => {
  const calls = [];
  const panel = createLocalMatmotet({onApprove: plan => calls.push(plan)});
  choose(panel, ctx);
  const stale = {...ctx, currentPlan:["fisk"]};
  command(panel, stale, "approve-week");
  assert.deepEqual(calls, []);
  assert.match(panel.markup(stale), /ändrats/);
  command(panel, stale, "discard");
  assert.match(panel.markup(stale), /Starta matmötet/);
});
test("V1c: byte av hushåll eller frånvaro av pilot lämnar ingen föregående familjs val i vyn", () => {
  const panel = createLocalMatmotet();
  choose(panel, ctx);
  const other = {...ctx, scope:"household:2:adult:9"};
  assert.doesNotMatch(panel.markup(other), /Godkänn veckan/);
  assert.equal(panel.markup({...other, canManage:false}), "");
  assert.equal(panel.markup(null), "");
});
test("V1c: när en tilldelad person inte längre finns i familjen blir mötet inaktuellt", () => {
  const panel = createLocalMatmotet({onApprove: () => assert.fail("inaktuell familj")});
  choose(panel, ctx);
  const updated = {...ctx, members:[ctx.members[0]]};
  command(panel, updated, "approve-week");
  assert.match(panel.markup(updated), /familjen har ändrats/);
});
test("V1c: välj inte samma recept två gånger när listans vardagsflöde förutsätter unikt recept-id", () => {
  const panel = createLocalMatmotet({onApprove: () => assert.fail("dubblerad vecka")});
  const dup = {...ctx, currentPlan:["soppa"]};
  choose(panel, dup, 1, "soppa");
  command(panel, dup, "approve-week");
  assert.match(panel.markup(dup), /redan finns/);
});
test("V1c: hål i veckan bevaras, tomma dagar sist trimmas undan", () => {
  assert.deepEqual(planForLocalApply(["a", null, "b", null, null, null, null]), ["a", null, "b"]);
  assert.equal(planForLocalApply(["a", "a"]), null);
  assert.equal(planForLocalApply([""]), null);
});
test("V1c: piloten är av som standard och Vecka-vyn använder panelens faktiska klientadapter", () => {
  assert.equal(FLAGGOR["hushall.matmotet"], false);
  const app = readFileSync(new URL("../frontend/app/app.js", import.meta.url), "utf8");
  assert.match(app, /createLocalMatmotet\(/);
  assert.match(app, /renderMatmotetPanel\(\);/);
  assert.match(app, /flagga\("hushall.matmotet"\)/);
  assert.match(app, /activeMatmotetPanel\(\)\.act\(matmotetContext\(\), button\.dataset\)/);
  assert.match(app, /setWeekPlan\(plan\)/);
});
