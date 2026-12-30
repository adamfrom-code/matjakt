import test from "node:test";
import assert from "node:assert/strict";
import { matmotetMarkup } from "../frontend/app/src/views/matmotet.js";

const options = [
  { id: "pannkakor", name: "Pannkakor" },
  { id: "fiskpinnar", name: "Fiskpinnar med mos" },
];
const day = (extra = {}) => ({
  dayIndex: 0,
  assignedMemberId: "sally",
  assignedName: "Sally",
  status: "open",
  options,
  selectedRecipeId: null,
  canChoose: true,
  canAssign: false,
  canReview: false,
  ...extra,
});
const model = (extra = {}) => ({
  active: true,
  days: [day()],
  memberOptions: [{ id: "sally", name: "Sally" }, { id: "adam", name: "Adam" }],
  canApproveWeek: false,
  ...extra,
});
const action = (name) => new RegExp(`data-matmote-action="${name}"`);

test("en tilldelad dag visar dagens namn, deltagare och riktiga val utan påhittad prisuppgift", () => {
  const html = matmotetMarkup(model());
  assert.match(html, /Måndag/);
  assert.match(html, /Sally väljer/);
  assert.match(html, /Pannkakor/);
  assert.match(html, /Fiskpinnar med mos/);
  assert.equal((html.match(/data-matmote-action="choose"/g) || []).length, 2);
  assert.match(html, /data-matmote-day="0" data-matmote-recipe="pannkakor"/);
  assert.doesNotMatch(html, action("review"));
  assert.doesNotMatch(html, action("approve-week"));
  assert.doesNotMatch(html, / kr/);
});

test("inlämnat val visas med titel och status, bara vuxengodkännande om modellen tillåter det", () => {
  const submitted = day({ status: "submitted", selectedRecipeId: "pannkakor", canChoose: false, canReview: false });
  const html = matmotetMarkup(model({ days: [submitted] }));
  assert.match(html, /Valt: Pannkakor/);
  assert.match(html, /Väntar på godkännande/);
  assert.doesNotMatch(html, action("review"));
  assert.doesNotMatch(html, action("choose"));
  const adult = matmotetMarkup(model({ days: [{ ...submitted, canReview: true }] }));
  assert.match(adult, /data-matmote-action="review" data-matmote-day="0"/);
  assert.match(adult, /data-matmote-action="reject" data-matmote-day="0"/);
  assert.doesNotMatch(html, action("reject"));
});

test("godkänd dag kan väljas om när modellen tillåter det, men granskas inte innan ett nytt val skickats", () => {
  const html = matmotetMarkup(model({ days: [day({ status: "approved", selectedRecipeId: "fiskpinnar", canReview: true, canChoose: true })] }));
  assert.match(html, /Godkänd/);
  assert.match(html, /Valt: Fiskpinnar med mos/);
  assert.match(html, action("choose"));
  assert.doesNotMatch(html, action("review"));
  assert.doesNotMatch(html, action("reject"));
});

test("tilldelning visar riktiga medlemsval och stabila identifierare endast när flaggan är på", () => {
  const html = matmotetMarkup(model({ days: [day({ canAssign: true })] }));
  assert.match(html, /data-matmote-action="assign" data-matmote-day="0" data-matmote-member="adam"/);
  assert.match(html, /data-matmote-member="sally" aria-pressed="true"/);
  assert.match(html, /data-matmote-action="unassign" data-matmote-day="0"/);
  assert.doesNotMatch(matmotetMarkup(model()), action("assign"));
});

test("slutligt godkännande visas bara om modellen tillåter det och minst en dag finns", () => {
  assert.doesNotMatch(matmotetMarkup(model()), action("approve-week"));
  assert.match(matmotetMarkup(model({ canApproveWeek: true })), action("approve-week"));
  assert.doesNotMatch(matmotetMarkup(model({ canApproveWeek: true, days: [] })), action("approve-week"));
});

test("tomt möte, saknade receptalternativ och ett borttaget valt recept ger ärliga texter", () => {
  assert.match(matmotetMarkup(model({ days: [] })), /Inga dagar/);
  assert.match(matmotetMarkup(model({ days: [day({ options: [] })] })), /Inga receptförslag/);
  const html = matmotetMarkup(model({ days: [day({ status: "submitted", selectedRecipeId: "borttaget", canReview: true })] }));
  assert.match(html, /Det valda receptet finns inte bland förslagen/);
  assert.doesNotMatch(html, action("review"));
});

test("dagordningen bevaras även om modellen är osorterad, inga dubbletter eller okända dagar", () => {
  const html = matmotetMarkup(model({ days: [day({ dayIndex: 4 }), day({ dayIndex: 1 }), day({ dayIndex: 1 }), day({ dayIndex: 10 })] }));
  assert.ok(html.indexOf("Tisdag") < html.indexOf("Fredag"));
  assert.equal((html.match(/>Tisdag</g) || []).length, 1);
  assert.doesNotMatch(html, /data-matmote-day="10"/);
});

test("inaktivt möte ritar inte gamla val eller handlingar, start endast om modellen tillåter det", () => {
  const inactive = matmotetMarkup(model({ active: false, canApproveWeek: true }));
  assert.doesNotMatch(inactive, /Pannkakor|data-matmote-action=/);
  assert.match(matmotetMarkup(model({ active: false, canStart: true })), action("start"));
  assert.match(matmotetMarkup(null), /Planera tillsammans/);
});

test("visar bara faktiskt inlämnade eller godkända val i framstegen", () => {
  const html = matmotetMarkup(model({ days: [
    day({ status: "open" }),
    day({ dayIndex: 1, status: "submitted", selectedRecipeId: "pannkakor" }),
    day({ dayIndex: 2, status: "approved", selectedRecipeId: "fiskpinnar" }),
  ] }));
  assert.match(html, /2 av 3 tilldelade dagar har fått ett val/);
  assert.match(html, /1 av 3 är godkända/);
});

test("okänd status är inte en klar dag och visar inga handlingar för den dagen", () => {
  const html = matmotetMarkup(model({ days: [day({ status: "toString", assignedName: 123, canAssign: true, canChoose: true, canReview: true })] }));
  assert.match(html, /Status saknas/);
  assert.doesNotMatch(html, /data-matmote-action="(?:assign|choose|review)"/);
});

test("val utan namn eller med upprepad identifierare visas inte som extra alternativ", () => {
  const html = matmotetMarkup(model({ days: [day({ options: [
    { id: "pannkakor", name: "Pannkakor" }, { id: "pannkakor", name: "En dubblett" }, { id: "tomt", name: " " },
  ] })] }));
  assert.equal((html.match(/data-matmote-action="choose"/g) || []).length, 1);
  assert.doesNotMatch(html, /En dubblett/);
});
