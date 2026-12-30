import test from "node:test";
import assert from "node:assert/strict";
import {
  createMeeting, assignDay, submitChoice, clearChoice, reviewDay,
  approvedPlan, meetingViewModel,
} from "../frontend/app/src/services/matmotet.js";

const members = [
  { userId: 1, displayName: "Adam" },
  { userId: 2, displayName: "Barnet" },
  { userId: 3, displayName: "Sara" },
];
const candidates = [
  { id: "soppa", namn: "Tomatsoppa" },
  { id: "pasta", namn: "Makaroner och köttbullar" },
  { id: "fisk", namn: "Fiskpinnar med mos" },
  { id: "tacos", namn: "Tacos" },
];
const base = ["korv", null, "pannkaka"];
const start = () => createMeeting({ weekKey: "2026-W53", weekPlan: base, members, candidates, maxDinners: 4 });
const finalContext = { weekKey: "2026-W53", currentPlan: base, eligibleRecipeIds: ["korv", "pannkaka", ...candidates.map(r => r.id)], maxDinners: 4 };
const pick = (meeting, day) => meeting.days[day].options[0].id;

test("matmötet är ett utkast med sju dagar utan att ändra veckan", () => {
  const m = start();
  assert.equal(m.days.length, 7);
  assert.deepEqual(m.basePlan, ["korv", null, "pannkaka", null, null, null, null]);
  assert.deepEqual(base, ["korv", null, "pannkaka"]);
  assert.equal(approvedPlan(m, finalContext), null);
  assert.ok(m.days.every(d => d.status === "open" && d.assignedMemberId === null));
});

test("familjemedlem väljer sin middag, vuxen granskar, övriga dagar bevaras", () => {
  let m = assignDay(start(), 1, 2);
  const choice = pick(m, 1);
  m = submitChoice(m, 1, choice);
  assert.equal(m.days[1].status, "submitted");
  assert.equal(approvedPlan(m, finalContext), null);
  m = reviewDay(m, 1, true);
  assert.deepEqual(approvedPlan(m, finalContext), ["korv", choice, "pannkaka", null, null, null, null]);
});

test("varken indata eller tidigare utkast muteras", () => {
  const m = start();
  const next = assignDay(m, 0, "2");
  assert.notEqual(next, m);
  assert.equal(m.days[0].assignedMemberId, null);
  assert.equal(next.days[0].assignedMemberId, "2");
  assert.equal(m.days[2], next.days[2], "orörda dagar återanvänds");
});

test("flera val på olika dagar kan leva sida vid sida", () => {
  let m = assignDay(start(), 0, 2);
  m = assignDay(m, 2, 3);
  m = submitChoice(m, 0, pick(m, 0));
  const first = m.days[0].selectedRecipeId;
  m = submitChoice(m, 2, pick(m, 2));
  assert.equal(m.days[0].selectedRecipeId, first);
  assert.equal(m.days[2].status, "submitted");
  m = reviewDay(m, 0, true);
  assert.equal(approvedPlan(m, finalContext), null, "den andra dagen återstår");
});

test("en ändrad rätt upphäver tidigare godkännande", () => {
  let m = assignDay(start(), 0, 2);
  m = reviewDay(submitChoice(m, 0, pick(m, 0)), 0, true);
  m = submitChoice(m, 0, m.days[0].options[1].id);
  assert.equal(m.days[0].status, "submitted");
  assert.equal(approvedPlan(m, finalContext), null);
});

test("om tilldelningen ändras behöver den nya medlemmen välja", () => {
  let m = assignDay(start(), 0, 2);
  m = submitChoice(m, 0, pick(m, 0));
  assert.equal(assignDay(m, 0, 2), m, "samma medlem ändrar inget");
  m = assignDay(m, 0, 3);
  assert.equal(m.days[0].selectedRecipeId, null);
  assert.equal(m.days[0].status, "open");
  assert.equal(m.days[0].assignedMemberId, "3");
});

test("avvisat förslag och ångrat val lämnar dagen öppen", () => {
  let m = assignDay(start(), 0, 2);
  m = reviewDay(submitChoice(m, 0, pick(m, 0)), 0, false);
  assert.equal(m.days[0].status, "open");
  assert.equal(m.days[0].selectedRecipeId, null);
  m = clearChoice(submitChoice(m, 0, pick(m, 0)), 0);
  assert.equal(m.days[0].selectedRecipeId, null);
  assert.equal(m.days[0].assignedMemberId, "2");
});

test("kan inte tilldela fler middagar än den valda veckans omfattning", () => {
  let m = assignDay(start(), 1, 2);
  m = assignDay(m, 3, 3);
  assert.equal(assignDay(m, 4, 1), m);
  assert.notEqual(assignDay(m, 0, 1), m, "en befintlig middag får ersättas");
});

test("underkända kandidater eller okänd dag ändrar inget", () => {
  let m = assignDay(start(), 1, 2);
  assert.equal(submitChoice(m, 1, "inte-med-i-forslagen"), m);
  assert.equal(submitChoice(m, 6, "fisk"), m);
  assert.equal(reviewDay(m, 1, true), m);
  assert.equal(assignDay(m, 8, 2), m);
  assert.equal(assignDay(m, 1, "okand"), m);
});

test("ny vecka eller en ändrad befintlig plan gör att ett gammalt utkast inte kan tillämpas", () => {
  const m = reviewDay(submitChoice(assignDay(start(), 0, 2), 0, "soppa"), 0, true);
  assert.equal(approvedPlan(m, { ...finalContext, weekKey: "2027-W01" }), null);
  assert.equal(approvedPlan(m, { ...finalContext, currentPlan: ["ny-ratt", null, "pannkaka"] }), null);
});

test("ett val som inte längre passar planerarens aktuella villkor blir aldrig slutligt", () => {
  const m = reviewDay(submitChoice(assignDay(start(), 0, 2), 0, "soppa"), 0, true);
  assert.equal(approvedPlan(m, { ...finalContext, eligibleRecipeIds: ["korv", "pannkaka"] }), null);
  assert.equal(approvedPlan(m, { ...finalContext, eligibleRecipeIds: undefined }), null);
});

test("vyn visar rätt person, valstatus och möjlighet att granska", () => {
  let m = assignDay(start(), 1, 2);
  const child = meetingViewModel(m, { currentMemberId: 2 });
  assert.equal(child.days[1].assignedName, "Barnet");
  assert.equal(child.days[1].canChoose, true);
  assert.equal(child.days[1].canAssign, false);
  assert.equal(child.days[1].canReview, false);
  assert.equal(child.days[0].canChoose, false);
  m = submitChoice(m, 1, pick(m, 1));
  const adult = meetingViewModel(m, { currentMemberId: 1, canManage: true });
  assert.equal(adult.days[1].canReview, true);
  assert.equal(adult.completedCount, 0);
  assert.equal(adult.assignedCount, 1);
  assert.equal(adult.canApproveWeek, false);
  m = reviewDay(m, 1, true);
  assert.equal(meetingViewModel(m, { canManage: true }).canApproveWeek, true);
});

test("dubbletter, saknade receptnamn och okänt innehåll ingår inte i förslag", () => {
  const m = createMeeting({ weekKey: "v", members, candidates: [
    { id: "a", namn: "A" }, { id: "a", namn: "A" }, null, { id: "b" }, { id: "c", namn: "C" },
  ] });
  assert.deepEqual(m.days[0].options.map(x => x.id), ["a", "c"]);
});

test("inget matmöte kan tillämpas utan minst ett godkänt val", () => {
  assert.equal(approvedPlan(start(), finalContext), null);
  assert.equal(meetingViewModel(null, { canManage: true }).active, false);
  assert.equal(meetingViewModel(null, { canManage: true }).canStart, true);
});

test("ett sparat och återläst utkast bevarar valen över omladdning", () => {
  const m = submitChoice(assignDay(start(), 0, 2), 0, "soppa");
  const restored = JSON.parse(JSON.stringify(m));
  assert.deepEqual(restored, m);
  assert.deepEqual(approvedPlan(reviewDay(restored, 0, true), finalContext),
    ["soppa", null, "pannkaka", null, null, null, null]);
});

test("längre äldre veckoplan klipps aldrig tyst", () => {
  assert.throws(() => createMeeting({ weekKey: "v", weekPlan: [...Array(7).fill(null), "soppa"] }), RangeError);
});

test("en ändrad middagsgräns kan kräva att mötet granskas igen", () => {
  let m = assignDay(start(), 1, 2);
  m = reviewDay(submitChoice(m, 1, pick(m, 1)), 1, true);
  assert.equal(approvedPlan(m, { ...finalContext, maxDinners: 2 }), null);
});
