import { redirect } from "next/navigation";

// "Ask the records" and Chat were two doors to the same workflow (the
// Ask page only created a conversation and forwarded to /chat/<id>).
// One Ask destination now; saved links keep working.
//
// A `?q=` on an old link is dropped on purpose, never read or forwarded:
// questions go to POST /api/conversations in a request body
// (AskQuestionButton), not in URLs, history or logs (ownchart#126).
export default function AskPage() {
  redirect("/chat");
}
