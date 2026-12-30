// V1a · Matmötets utkast. Ren, serialiserbar domänlogik: ingen nättrafik,
// ingen prisberäkning och ingen skrivning till veckans state. En vuxen kan
// granska varje förslag; aktuell vecka ändras först när en riktig integration
// tillämpar approvedPlan() efter att de aktuella planeringsvillkoren lästs.
// View model hints är UI-tillstånd, inte en behörighetsmekanism.
const DAY_COUNT = 7;
const OPTIONS_PER_DAY = 3;

const idOf = value => (typeof value === "number" && Number.isFinite(value)) ||
  (typeof value === "string" && value.trim()) ? String(value).trim() : null;
const textOf = value => typeof value === "string" ? value.trim() : "";
const validDay = index => Number.isInteger(index) && index >= 0 && index < DAY_COUNT;

function normalizedPlan(plan) {
  if (!Array.isArray(plan) || plan.slice(DAY_COUNT).some(Boolean)) return null;
  return Array.from({ length: DAY_COUNT }, (_, index) => idOf(plan[index]));
}

function dinnerLimit(value) {
  return Number.isInteger(value) && value >= 1 && value <= DAY_COUNT ? value : DAY_COUNT;
}

function uniqueById(rows) {
  const seen = new Set();
  return rows.filter(row => {
    if (!row.id || !row.name || seen.has(row.id)) return false;
    seen.add(row.id);
    return true;
  });
}

/** Kandidaterna ska vara planerarens faktiska godkända recept, i önskad
 * ordning. Här görs inga egna kost-, allergi- eller prisantaganden. */
export function createMeeting({ weekKey, weekPlan = [], members = [], candidates = [], maxDinners = 7 } = {}) {
  const basePlan = normalizedPlan(weekPlan);
  if (!textOf(weekKey) || !basePlan) throw new RangeError("En giltig vecka behövs för matmötet.");
  const memberOptions = uniqueById((Array.isArray(members) ? members : []).map(member => ({
    id: idOf(member?.userId ?? member?.id),
    name: textOf(member?.displayName ?? member?.name) || "Familjemedlem",
  })));
  const recipes = uniqueById((Array.isArray(candidates) ? candidates : []).map(recipe => ({
    id: idOf(recipe?.id), name: textOf(recipe?.namn ?? recipe?.name),
  })));
  const days = Array.from({ length: DAY_COUNT }, (_, dayIndex) => ({
    dayIndex,
    assignedMemberId: null,
    status: "open",
    selectedRecipeId: null,
    // Rotation ger flera dagar en varierad uppsättning utan slump eller
    // dubbletter inom samma dag. Tom kandidatmängd förblir tom.
    options: Array.from({ length: Math.min(OPTIONS_PER_DAY, recipes.length) },
      (_, offset) => recipes[(dayIndex + offset) % recipes.length]),
  }));
  return { weekKey: textOf(weekKey), basePlan, maxDinners: dinnerLimit(maxDinners), memberOptions, days };
}

function changeDay(meeting, index, change) {
  if (!meeting || !validDay(index) || !meeting.days?.[index]) return meeting;
  const before = meeting.days[index];
  const after = change(before);
  if (after === before) return meeting;
  return { ...meeting, days: meeting.days.map((row, i) => i === index ? after : row) };
}

function usedSlots(meeting) {
  return meeting.days.filter((day, index) => meeting.basePlan[index] || day.assignedMemberId !== null).length;
}

export function assignDay(meeting, index, memberId) {
  const id = idOf(memberId);
  if (!meeting || !validDay(index)) return meeting;
  if (id !== null && !meeting.memberOptions.some(member => member.id === id)) return meeting;
  const day = meeting.days[index];
  if (day.assignedMemberId === id) return meeting;
  if (id !== null && (!day.options.length ||
      (day.assignedMemberId === null && !meeting.basePlan[index] && usedSlots(meeting) >= meeting.maxDinners))) return meeting;
  return changeDay(meeting, index, row => ({
    ...row, assignedMemberId: id, selectedRecipeId: null, status: "open",
  }));
}

export function submitChoice(meeting, index, recipeId) {
  const id = idOf(recipeId);
  return changeDay(meeting, index, row => {
    if (!row.assignedMemberId || !id || !row.options.some(option => option.id === id)) return row;
    if (row.selectedRecipeId === id) return row;
    return { ...row, selectedRecipeId: id, status: "submitted" };
  });
}

export function clearChoice(meeting, index) {
  return changeDay(meeting, index, row => row.selectedRecipeId === null && row.status === "open" ? row :
    { ...row, selectedRecipeId: null, status: "open" });
}

export function reviewDay(meeting, index, approve) {
  return changeDay(meeting, index, row => {
    if (row.status !== "submitted" || !row.selectedRecipeId) return row;
    if (approve === true) return { ...row, status: "approved" };
    if (approve === false) return { ...row, status: "open", selectedRecipeId: null };
    return row;
  });
}

function allAssignedApproved(meeting) {
  const assigned = meeting.days.filter(row => row.assignedMemberId !== null);
  return assigned.length > 0 && assigned.every(row => row.status === "approved" && row.selectedRecipeId);
}

/** Returnerar ett NYTT förslag, eller null när något behöver granskas om.
 * Aktuell vecka och samtliga nu tillåtna recept-id kommer från planeraren,
 * så ett gammalt utkast kan inte skriva över en ny plan eller återinföra
 * en rätt som inte längre passar hushållets villkor.
 */
export function approvedPlan(meeting, { weekKey, currentPlan, eligibleRecipeIds, maxDinners } = {}) {
  if (!meeting || weekKey !== meeting.weekKey || !allAssignedApproved(meeting)) return null;
  const current = normalizedPlan(currentPlan);
  if (!current || current.some((id, index) => id !== meeting.basePlan[index])) return null;
  if (!Array.isArray(eligibleRecipeIds) && !(eligibleRecipeIds instanceof Set)) return null;
  const eligible = new Set(Array.from(eligibleRecipeIds, idOf));
  const result = meeting.days.map((row, index) => row.assignedMemberId ? row.selectedRecipeId : current[index]);
  if (result.some(id => id !== null && !eligible.has(id))) return null;
  if (result.filter(Boolean).length > Math.min(meeting.maxDinners, dinnerLimit(maxDinners))) return null;
  return result;
}

/** Presentationsmodell utan e-post, priser eller privata profilfält. */
export function meetingViewModel(meeting, { currentMemberId, canManage = false, localFamilyTable = false } = {}) {
  if (!meeting) return { active: false, canStart: Boolean(canManage), days: [], memberOptions: [], canApproveWeek: false, completedCount: 0, assignedCount: 0 };
  const id = idOf(currentMemberId);
  const assigned = meeting.days.filter(row => row.assignedMemberId !== null);
  return {
    active: true,
    canStart: false,
    memberOptions: meeting.memberOptions.map(row => ({ ...row })),
    completedCount: assigned.filter(row => row.status === "approved").length,
    assignedCount: assigned.length,
    canApproveWeek: Boolean(canManage && allAssignedApproved(meeting)),
    days: meeting.days.map(row => ({
      ...row,
      options: row.options.map(option => ({ ...option })),
      assignedName: meeting.memberOptions.find(member => member.id === row.assignedMemberId)?.name || "",
      // Lokalt familjebord: vuxen håller i en gemensam skärm och
      // samlar alla önskemål. Det här används inte som en kontoroll.
      canChoose: Boolean(row.assignedMemberId && ((id !== null && id === row.assignedMemberId) || (localFamilyTable && canManage))),
      canAssign: Boolean(canManage && row.options.length && (row.assignedMemberId || meeting.basePlan[row.dayIndex] || usedSlots(meeting) < meeting.maxDinners)),
      canReview: Boolean(canManage && row.status === "submitted"),
    })),
  };
}
