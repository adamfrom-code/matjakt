// V1e: Avsiktlig användning av hushållets versionsvillkorade veckodokument.
// Inget tillämpas på den egna veckan vid en hämtning eller vid ett misslyckat
// anrop. Klienten väntar på kvitto, och en konflikt måste läsas om.
import { meetingAction } from "./matmotet-actions.js";
import { meetingViewModel } from "./matmotet.js";
import { planForLocalApply } from "./matmotet-panel.js";
import { matmotetMarkup } from "../views/matmotet.js";
import { escapeHtml } from "../utils/html.js";

export const SHARED_MEETING_FORMAT = "matjakt-matmotet-v1";
const weekPlan = plan => Array.from({length: 7}, (_, i) => plan?.[i] ?? null);
export const sameWeekPlan = (a,b) => weekPlan(a).every((id,i) => id === weekPlan(b)[i]);
const validId = x => typeof x === "string" && x.trim() !== "";
const validPlan = x => Array.isArray(x) && x.length <= 7 && x.every(id => id === null || validId(id));
const validOption = x => x && validId(x.id) && validId(x.name);
const validMeeting = m => m && validId(m.weekKey) && validPlan(m.basePlan)
  && Array.isArray(m.memberOptions) && m.memberOptions.every(validOption)
  && Number.isInteger(m.maxDinners) && m.maxDinners >= 1 && m.maxDinners <= 7
  && Array.isArray(m.days) && m.days.length === 7 && m.days.every((d,i) =>
    d?.dayIndex === i && ["open","submitted","approved"].includes(d.status)
    && (d.assignedMemberId === null || m.memberOptions.some(o => o.id === d.assignedMemberId))
    && Array.isArray(d.options) && d.options.every(validOption)
    && (d.selectedRecipeId === null || d.options.some(o => o.id === d.selectedRecipeId))
    && (d.status === "open" || (d.assignedMemberId && d.selectedRecipeId)));
export function sharedWeekDocument(entry) {
  if (!entry) return {kind:"empty", revision:0};
  const b = entry.body;
  if (!Number.isInteger(entry.revision) || entry.revision <= 0 ||
      b?.format !== SHARED_MEETING_FORMAT || !validId(b.weekKey)) return {kind:"unsupported"};
  if (b.kind === "draft" && validMeeting(b.meeting) && b.meeting.weekKey === b.weekKey)
    return {kind:"draft", revision:entry.revision, weekKey:b.weekKey, meeting:b.meeting};
  if (b.kind === "approved" && planForLocalApply(b.plan))
    return {kind:"approved", revision:entry.revision, weekKey:b.weekKey, plan:b.plan};
  if (b.kind === "cancelled") return {kind:"cancelled", revision:entry.revision, weekKey:b.weekKey};
  return {kind:"unsupported"};
}
export function canApplySharedPlan(plan, context) {
  const clean = planForLocalApply(plan);
  if (!clean || clean.filter(Boolean).length > context.maxDinners) return false;
  const eligible = new Set(context.eligibleRecipeIds || []);
  return clean.filter(Boolean).every(id => eligible.has(id));
}
// Äldre telefoners lokala menyer får inte driva den delade listan i piloten.
// När en vecka godkänts får endast den planmatchande administratören spegla
// behov. Listans manuella statusar hanteras fortsatt av den ordinarie vägen.
export function mayPushSharedShopping(entry, context) {
  const doc = sharedWeekDocument(entry);
  if (doc.kind === "empty" || doc.kind === "cancelled") return true;
  if (doc.kind === "unsupported") return false;
  if (doc.weekKey !== context.weekKey) return false;
  const plan = doc.kind === "approved" ? doc.plan : doc.meeting.basePlan;
  return context.canManage && sameWeekPlan(plan, context.currentPlan);
}
export function createSharedMatmotet({save, refresh, onSaved, onApply, onChange}) {
  let scope = null, busy = false, blocked = false, message = "";
  let generation = 0;
  function reconcile(ctx) {
    if (scope !== (ctx?.scope || null)) {
      scope = ctx?.scope || null; busy = blocked = false; message = ""; generation++;
    }
    return Boolean(scope);
  }
  function model(ctx, doc) {
    const current = doc.kind === "draft" && doc.weekKey === ctx.weekKey ? doc.meeting : null;
    const view = meetingViewModel(current, ctx);
    if (!current) return view;
    const memberIds = new Set(ctx.members.map(m => String(m.userId ?? m.id)));
    const stale = current.days.some(d => d.assignedMemberId && !memberIds.has(d.assignedMemberId))
      || (ctx.canManage && !sameWeekPlan(current.basePlan, ctx.currentPlan));
    if (stale) return {...view, canApproveWeek:false, days:view.days.map(d => ({...d,canChoose:false,canReview:false,canAssign:false}))};
    return view;
  }
  const action = (name,label) => '<button type="button" class="btn btn-sekundar" data-matmote-action="'+name+'">'+label+'</button>';
  function markup(ctx) {
    if (!reconcile(ctx)) return "";
    const doc = sharedWeekDocument(ctx.entry);
    let html = '<p class="muted">Gemensamt matmöte. Val sparas för hela familjen. Den egna veckan ändras först när du använder den godkända menyn.</p>'
      + (message ? '<p role="status">'+escapeHtml(message)+'</p>' : "");
    if (busy) return html+'<p role="status">Sparar eller hämtar familjens val…</p>';
    if (blocked || !ctx.entryKnown) return html+action("refresh","Hämta aktuellt matmöte");
    if (doc.kind === "unsupported") return html+'<p>Veckans delade data har ett annat format. Vi ändrar ingenting här.</p>'+action("refresh","Hämta aktuellt matmöte");
    if (doc.kind === "approved" && doc.weekKey === ctx.weekKey) {
      html += '<p>Familjens vecka är godkänd.</p>';
      if (sameWeekPlan(doc.plan,ctx.currentPlan)) html += '<p>Den gemensamma menyn finns redan i din vecka.</p>';
      else if (canApplySharedPlan(doc.plan,ctx)) html += action("apply","Använd familjens vecka här");
      else html += '<p>Menyn passar inte de aktuella receptvalen eller middagsgränsen. Din vecka ändras inte.</p>';
      if (ctx.canManage && sameWeekPlan(doc.plan,ctx.currentPlan)) html += action("start","Starta ett nytt matmöte");
      return html+action("refresh","Hämta aktuellt matmöte");
    }
    if (doc.kind === "draft" && doc.weekKey === ctx.weekKey) {
      const current = model(ctx,doc);
      html += matmotetMarkup(current);
      if (ctx.canManage) html += action("discard","Avsluta matmötet utan menyändring");
    } else html += matmotetMarkup(meetingViewModel(null,ctx));
    return html+action("refresh","Hämta aktuellt matmöte");
  }
  async function act(ctx, dataset) {
    if (!reconcile(ctx) || busy) return;
    const intent = dataset?.matmoteAction;
    const currentGeneration = generation;
    const live = () => currentGeneration === generation && scope === ctx.scope;
    if (intent === "refresh") {
      busy = true; onChange();
      try { await refresh(ctx); if (live()) { blocked = false; message = "Senaste familjevalen hämtade."; } }
      catch { if (live()) { blocked = true; message = "Kunde inte hämta familjevalen. Försök igen."; } }
      finally { if (live()) { busy = false; onChange(); } }
      return;
    }
    if (blocked || !ctx.entryKnown) return;
    const doc = sharedWeekDocument(ctx.entry);
    if (doc.kind === "unsupported") return;
    if (intent === "apply") {
      if (doc.kind === "approved" && doc.weekKey === ctx.weekKey && canApplySharedPlan(doc.plan,ctx)) onApply(ctx, planForLocalApply(doc.plan));
      return;
    }
    let body;
    if (intent === "discard") {
      if (!ctx.canManage || doc.kind !== "draft" || doc.weekKey !== ctx.weekKey) return;
      body = {kind:"cancelled", weekKey:ctx.weekKey};
    } else {
      const existing = doc.kind === "draft" && doc.weekKey === ctx.weekKey ? doc.meeting : null;
      if (existing && ctx.canManage && !sameWeekPlan(existing.basePlan,ctx.currentPlan)) return;
      if (existing && existing.days.some(d => d.assignedMemberId && !ctx.members.some(m=>String(m.userId??m.id)===d.assignedMemberId))) return;
      if (doc.kind === "approved" && doc.weekKey === ctx.weekKey && !sameWeekPlan(doc.plan,ctx.currentPlan)) return;
      const result = meetingAction(existing,dataset,ctx);
      if (result.message) {message=result.message; onChange();}
      if (result.proposedPlan) {
        const plan = planForLocalApply(result.proposedPlan);
        if (!canApplySharedPlan(plan,ctx)) {message="Veckan behöver granskas igen."; onChange(); return;}
        body = {kind:"approved",weekKey:ctx.weekKey, plan};
      } else {
        if (result.meeting === existing || !result.meeting) return;
        body = {kind:"draft",weekKey:ctx.weekKey,meeting:result.meeting};
      }
    }
    body.format = SHARED_MEETING_FORMAT;
    busy = true; message = ""; onChange();
    try {
      const result = await save(ctx, body, doc.revision);
      if (!live()) return;
      if (result?.doc !== "week" || !Number.isInteger(result.revision) || result.revision <= doc.revision)
        throw new Error("Osäkert kvitto");
      onSaved(ctx,{body,revision:result.revision});
      message = body.kind === "approved" ? "Veckan är godkänd för familjen. Använd menyn här när du vill uppdatera din vecka." : "Familjens matmöte sparat.";
    } catch (error) {
      if (live()) {
        blocked=true;
        message = error?.status === 409
          ? "En annan familjemedlem hann ändra matmötet. Ditt val har inte skrivits över det nya. Hämta senaste och gör valet igen."
          : "Vi kunde inte bekräfta att valet sparades. Hämta senaste innan du försöker igen.";
      }
    } finally { if (live()) {busy=false;onChange();} }
  }
  return {markup,act};
}
