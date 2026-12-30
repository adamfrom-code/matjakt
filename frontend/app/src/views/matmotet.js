// V1b, Matmötet. Ren vy av en förberedd modell; ändrar aldrig veckoplan,
// gör nätanrop eller gissar vem som får bestämma. Anroparen kopplar knappar
// via data-matmote-action till Matmötets tjänst och ritar om efter resultat.
// Priser, allergier och vilka recept som erbjuds ägs av befintlig planering.
import { escapeHtml } from "../utils/html.js";

const DAY_NAMES = ["Måndag", "Tisdag", "Onsdag", "Torsdag", "Fredag", "Lördag", "Söndag"];
const STATUS = {
  open: "Väntar på val",
  submitted: "Väntar på godkännande",
  approved: "Godkänd",
};

function idFor(value) {
  return typeof value === "string" || Number.isFinite(value) ? String(value) : "";
}

function dayList(value) {
  const days = new Map();
  for (const day of Array.isArray(value) ? value : []) {
    if (!Number.isInteger(day?.dayIndex) || day.dayIndex < 0 || day.dayIndex >= DAY_NAMES.length) continue;
    if (!days.has(day.dayIndex)) days.set(day.dayIndex, day);
  }
  return [...days.values()].sort((a, b) => a.dayIndex - b.dayIndex);
}

function choices(value) {
  const unique = new Map();
  for (const option of Array.isArray(value) ? value : []) {
    const id = idFor(option?.id);
    const name = typeof option?.name === "string" ? option.name.trim() : "";
    if (id && name && !unique.has(id)) unique.set(id, { id, name });
  }
  return [...unique.values()];
}

function actionMarkup(action, label, { dayIndex, memberId, recipeId, pressed, primary = false } = {}) {
  const day = Number.isInteger(dayIndex) ? ` data-matmote-day="${dayIndex}"` : "";
  const member = memberId ? ` data-matmote-member="${escapeHtml(memberId)}"` : "";
  const recipe = recipeId ? ` data-matmote-recipe="${escapeHtml(recipeId)}"` : "";
  const selection = typeof pressed === "boolean" ? ` aria-pressed="${pressed}"` : "";
  return `<button type="button" class="btn ${primary ? "btn-primary" : "btn-sekundar"} week-overview-open"`
    + ` data-matmote-action="${action}"${day}${member}${recipe}${selection}><span>${escapeHtml(label)}</span></button>`;
}

function assignedNameFor(day) {
  return typeof day.assignedName === "string" ? day.assignedName.trim() : "";
}

function dayMarkup(day, memberOptions) {
  const label = DAY_NAMES[day.dayIndex];
  const options = choices(day.options);
  const selected = options.find(option => option.id === idFor(day.selectedRecipeId));
  const status = Object.hasOwn(STATUS, day.status) ? STATUS[day.status] : "Status saknas";
  const member = assignedNameFor(day);
  const assigned = Boolean(idFor(day.assignedMemberId) || member);
  const owner = member ? `${member} väljer` : (assigned ? "Tilldelad" : "Ingen tilldelad");
  const knownStatus = Object.hasOwn(STATUS, day.status);

  let markup = `<article class="plan-card matmotet-dag"><div class="plan-card-head">`
    + `<h3>${label}</h3><span>${escapeHtml(owner)} · ${status}</span></div>`;

  // Ett inskickat val är fortfarande bara ett val, inte hela veckans meny.
  if (selected) markup += `<p>Valt: ${escapeHtml(selected.name)}</p>`;
  else if (day.selectedRecipeId != null || day.status === "submitted" || day.status === "approved") {
    markup += "<p>Det valda receptet finns inte bland förslagen.</p>";
  }

  if (knownStatus && day.canAssign === true && memberOptions.length) {
    markup += '<details class="household-profile-panel"><summary>Välj vem som bestämmer</summary>'
      + memberOptions.map(option => actionMarkup("assign", option.name, {
        dayIndex: day.dayIndex,
        memberId: option.id,
        pressed: option.id === idFor(day.assignedMemberId),
      })).join("")
      + (assigned ? actionMarkup("unassign", "Ta bort tilldelningen", { dayIndex: day.dayIndex }) : "")
      + "</details>";
  }

  if (knownStatus && day.canChoose === true) {
    if (!options.length) markup += "<p>Inga receptförslag finns för den här dagen ännu.</p>";
    else markup += `<div role="group" aria-label="Välj rätt till ${label.toLowerCase()}">`
      + options.map(option => actionMarkup("choose", option.name, {
        dayIndex: day.dayIndex,
        recipeId: option.id,
        pressed: option.id === selected?.id,
      })).join("") + "</div>";
  }

  if (day.status === "submitted" && day.canReview === true && selected) {
    markup += actionMarkup("review", "Godkänn middagen", { dayIndex: day.dayIndex, primary: true });
    markup += actionMarkup("reject", "Be om en annan rätt", { dayIndex: day.dayIndex });
  }
  return markup + "</article>";
}

/**
 * Projektionen kommer från planeringslogiken, aldrig direkt från en
 * medlemstyp. Fält: active, days, memberOptions, canApproveWeek samt
 * valfritt canStart. En dag har dayIndex (0–6), assignedMemberId,
 * assignedName, status, options [{id,name}], selectedRecipeId och
 * uttryckliga flaggor canChoose, canAssign, canReview.
 *
 * Händelser:
 * - start: inget extra fält
 * - assign: day + member
 * - unassign: day
 * - choose: day + recipe
 * - review: day
 * - reject: day
 * - approve-week: inget extra fält
 * Knappar är av typen button: vyn sparar och skickar ingenting på egen hand.
 */
export function matmotetMarkup(model = {}) {
  if (model?.active !== true) {
    return '<section class="week-overview-section matmotet" aria-label="Matmötet">'
      + '<div class="section-heading"><h2>Matmötet</h2></div><p>Planera tillsammans och låt alla välja en middag.</p>'
      + (model?.canStart === true ? actionMarkup("start", "Starta matmötet", { primary: true }) : "")
      + "</section>";
  }
  const days = dayList(model.days);
  const members = choices(model.memberOptions);
  const assigned = days.filter(day => Boolean(idFor(day.assignedMemberId) || assignedNameFor(day)));
  const chosen = assigned.filter(day => (day.status === "submitted" || day.status === "approved")
    && choices(day.options).some(option => option.id === idFor(day.selectedRecipeId)));
  const approvedCount = chosen.filter(day => day.status === "approved").length;

  return '<section class="week-overview-section matmotet" aria-label="Matmötet">'
    + '<div class="section-heading"><h2>Matmötet</h2></div>'
    + (assigned.length ? `<p role="status">${chosen.length} av ${assigned.length} tilldelade dagar har fått ett val. ${approvedCount} av ${assigned.length} är godkända.</p>` : "")
    + (days.length ? `<div class="week-plan-list">${days.map(day => dayMarkup(day, members)).join("")}</div>`
      : "<p>Inga dagar är valda för matmötet.</p>")
    + (days.length && model.canApproveWeek === true
      ? actionMarkup("approve-week", "Godkänn veckan", { primary: true }) : "")
    + "</section>";
}
