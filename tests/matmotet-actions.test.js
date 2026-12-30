import test from "node:test";
import assert from "node:assert/strict";
import { meetingAction } from "../frontend/app/src/services/matmotet-actions.js";

const context = {
  weekKey: "v",
  currentPlan: ["pannkaka"],
  eligibleRecipeIds: ["pannkaka", "soppa", "tacos", "fisk"],
  maxDinners: 4,
  members: [{ userId: 1, displayName: "Vuxen" }, { userId: 2, displayName: "Barn" }],
  candidates: [{ id: "soppa", namn: "Soppa" }, { id: "tacos", namn: "Tacos" }, { id: "fisk", namn: "Fiskpinnar" }],
};
const adult = { ...context, currentMemberId: 1, canManage: true };
const child = { ...context, currentMemberId: 2, canManage: false };
const command = (meeting, action, actor, day, extra = {}) => meetingAction(meeting, {
  matmoteAction: action, matmoteDay: day == null ? undefined : String(day), ...extra,
}, actor);

test("hela handlingskedjan returnerar först ett färdigt veckoförslag vid slutligt godkännande", () => {
  let m = command(null, "start", adult).meeting;
  m = command(m, "assign", adult, 1, { matmoteMember: "2" }).meeting;
  m = command(m, "choose", child, 1, { matmoteRecipe: "tacos" }).meeting;
  assert.equal(command(m, "approve-week", adult).proposedPlan, null);
  m = command(m, "reject", adult, 1).meeting;
  m = command(m, "choose", child, 1, { matmoteRecipe: "fisk" }).meeting;
  m = command(m, "review", adult, 1).meeting;
  const result = command(m, "approve-week", adult);
  assert.deepEqual(result.proposedPlan, ["pannkaka", "fisk", null, null, null, null, null]);
  assert.deepEqual(context.currentPlan, ["pannkaka"]);
  assert.equal(result.meeting, m);
});

test("avslutat medlemsval kan tilldelas om eller tas bort med uttrycklig handling", () => {
  let m = command(null, "start", adult).meeting;
  m = command(m, "assign", adult, 1, { matmoteMember: "2" }).meeting;
  m = command(m, "choose", child, 1, { matmoteRecipe: "tacos" }).meeting;
  m = command(m, "review", adult, 1).meeting;
  m = command(m, "unassign", adult, 1).meeting;
  assert.equal(m.days[1].assignedMemberId, null);
  assert.equal(m.days[1].selectedRecipeId, null);
});

test("klientens handlingslager gör inget på inaktivt möte eller okänd knapp", () => {
  assert.equal(command(null, "choose", child, 0).meeting, null);
  const m = command(null, "start", adult).meeting;
  assert.equal(command(m, "unknown", child, 0).meeting, m);
  assert.equal(command(m, "choose", child, "").meeting, m);
});

test("ändrad förhandsvecka lämnar utkastet oförändrat och säger att det behöver granskas", () => {
  let m = command(null, "start", adult).meeting;
  m = command(m, "assign", adult, 1, { matmoteMember: "2" }).meeting;
  m = command(m, "choose", child, 1, { matmoteRecipe: "tacos" }).meeting;
  m = command(m, "review", adult, 1).meeting;
  const r = command(m, "approve-week", { ...adult, currentPlan: ["soppa"] });
  assert.equal(r.proposedPlan, null);
  assert.match(r.message, /ändrats/);
  assert.equal(r.meeting, m);
});
