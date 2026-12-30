// V1c: lokalt familjebord. Utkastet är medvetet inte ett hushållsdokument:
// serverns dokument-API ersätter hela dokumentet utan ett revisionsvillkor.
// Så länge den delningen inte är verifierad ska två enheter inte kunna
// skriva över varandras önskemål. Ingen nättrafik i den här modulen.
import { meetingAction } from "./matmotet-actions.js";
import { meetingViewModel } from "./matmotet.js";
import { matmotetMarkup } from "../views/matmotet.js";
import { escapeHtml } from "../utils/html.js";

export function calendarWeekKey(now = new Date()) {
  const monday = new Date(now.getTime());
  monday.setDate(monday.getDate() - ((monday.getDay() + 6) % 7));
  const pad = n => String(n).padStart(2, "0");
  return `${monday.getFullYear()}-${pad(monday.getMonth() + 1)}-${pad(monday.getDate())}`;
}

export function planForLocalApply(plan) {
  if (!Array.isArray(plan) || plan.length > 7 || plan.some(id => id !== null && !(typeof id === "string" && id.trim()))) return null;
  const ids = plan.filter(Boolean);
  if (!ids.length || new Set(ids).size !== ids.length) return null;
  const result = [...plan];
  while (result.at(-1) === null) result.pop();
  return result;
}

export function createLocalMatmotet({onApprove = () => {}} = {}) {
  let scope = null;
  let meeting = null;
  let message = "";
  function reconcile(context) {
    const next = context?.canManage && context.scope ? context.scope : null;
    if (scope !== next) {
      meeting = null;
      message = "";
      scope = next;
    }
    return Boolean(next);
  }
  function sameBase(context) {
    const members = new Set((context.members || []).map(member => String(member.userId ?? member.id)));
    return meeting.weekKey === context.weekKey
      && meeting.basePlan.every((id,index) => id === (context.currentPlan?.[index] ?? null))
      && meeting.days.every(day => !day.assignedMemberId || members.has(day.assignedMemberId));
  }
  function markup(context) {
    if (!reconcile(context)) return "";
    const localContext = {...context, localFamilyTable: true};
    const stale = meeting && !sameBase(context);
    const model = meetingViewModel(meeting, localContext);
    const status = stale
      ? "Veckan eller familjen har ändrats. Avsluta utkastet för att starta om med den aktuella veckan."
      : message;
    return '<p class="muted"><strong>Samma skärm:</strong> Låt familjen turas om att välja här. '
      + 'Utkastet sparas inte vid omladdning och skickas inte till andra telefoner.</p>'
      + (status ? `<p role="status">${escapeHtml(status)}</p>` : "")
      + matmotetMarkup(stale
        ? {...model, canApproveWeek: false,
          days: model.days.map(day => ({...day, canChoose:false, canReview:false, canAssign:false}))}
        : model)
      + (meeting ? '<button type="button" class="btn btn-sekundar" data-matmote-action="discard">Avsluta matmötet utan ändring</button>' : "");
  }
  function act(context, dataset) {
    if (!reconcile(context)) return;
    if (dataset?.matmoteAction === "discard") {
      meeting = null;
      message = "";
      return;
    }
    if (meeting && !sameBase(context)) return;
    const result = meetingAction(meeting, dataset, {...context, localFamilyTable: true});
    meeting = result.meeting;
    message = result.message;
    if (!result.proposedPlan) return;
    const plan = planForLocalApply(result.proposedPlan);
    if (!plan) {
      message = "Välj en annan rätt på en dag där receptet redan finns i veckan.";
      return;
    }
    // Anroparen använder samma ordinarie planlagring och prisomräkning som
    // veckovyn. Inget av detta är ett kvitto på synk till andra enheter.
    onApprove(plan);
    meeting = null;
    message = "Veckan uppdaterades här. Menyn delas ännu inte mellan telefoner.";
  }
  return { markup, act };
}
