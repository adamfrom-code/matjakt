// V1a: översätter Matmötets UI-handlingar till domänmodellens övergångar.
// Ingen persistens eller transport här. Värden för verklig delning måste
// komma från appens ordinarie hushållsflöde, inte från knappens dataset.
import {
  createMeeting, assignDay, submitChoice, reviewDay, approvedPlan, meetingViewModel,
} from "./matmotet.js";

const response = (meeting, proposedPlan = null, message = "") => ({ meeting, proposedPlan, message });

export function meetingAction(meeting, dataset, context = {}) {
  const view = meetingViewModel(meeting, context);
  const action = dataset?.matmoteAction;
  if (action === "start") {
    if (!view.canStart) return response(meeting);
    const draft = createMeeting({
      weekKey: context.weekKey, weekPlan: context.currentPlan,
      maxDinners: context.maxDinners, members: context.members, candidates: context.candidates,
    });
    if (!draft.memberOptions.length || !draft.days.some(day => day.options.length)) {
      return response(meeting, null, "Det behövs familjemedlemmar och receptförslag för att starta matmötet.");
    }
    return response(draft);
  }
  if (!view.active) return response(meeting);
  if (action === "approve-week") {
    if (!view.canApproveWeek) return response(meeting);
    const plan = approvedPlan(meeting, context);
    return plan ? response(meeting, plan) : response(meeting, null, "Veckan eller receptvalen har ändrats. Granska matmötet igen.");
  }
  const rawIndex = dataset?.matmoteDay;
  if (typeof rawIndex !== "string" || !/^[0-6]$/.test(rawIndex)) return response(meeting);
  const index = Number(rawIndex);
  const day = view.days[index];
  if (!day) return response(meeting);
  switch (action) {
    case "assign":
      return response(day.canAssign && dataset.matmoteMember ? assignDay(meeting, index, dataset.matmoteMember) : meeting);
    case "unassign":
      return response(day.canAssign ? assignDay(meeting, index, null) : meeting);
    case "choose":
      return response(day.canChoose ? submitChoice(meeting, index, dataset.matmoteRecipe) : meeting);
    case "review":
      return response(day.canReview ? reviewDay(meeting, index, true) : meeting);
    case "reject":
      return response(day.canReview ? reviewDay(meeting, index, false) : meeting);
    default:
      return response(meeting);
  }
}
