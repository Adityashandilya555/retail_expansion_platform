// What a case page loads only when it is first used, as one chunk: apart, each of these small parts
// costs its own imports and compresses alone, and CI holds all of the JS to a budget (issue 499).
export { StartMenu } from "../blocks/case_header/StartMenu";
export { EscalateForm, EscalationNote } from "../blocks/case_tasks/Escalate";
export { ReassignForm } from "../blocks/case_tasks/Reassign";
