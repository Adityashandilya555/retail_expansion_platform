// The client admin's pages as one lazy chunk (Shell.tsx): split page by page, the shared pieces
// they use would move into chunks of their own and the first load would grow.
export { Archive } from "./Archive"; // also for anyone else a flow lets archive (issue 555)
export { Assistants } from "./Assistants";
export { Attention } from "./Attention";
export { Bulk } from "./Bulk";
export { ChangeRequests } from "./ChangeRequests";
export { Holidays } from "./Holidays";
export { Import } from "./Import";
export { Limits } from "./Limits";
export { Lists } from "./Lists";
export { MyAttention } from "./MyAttention"; // for everyone (issue 720)
export { People } from "./People";
export { Workflow } from "./Workflow";
