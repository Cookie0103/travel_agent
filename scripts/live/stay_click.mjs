// No answers or intent keys enter the web app. Run in Node 24.
import { readFileSync } from "node:fs";
import { stayChange } from "../../apps/web/src/lib/stay-preview.ts";

const inputs = JSON.parse(readFileSync(0, "utf8"));
const clicks = inputs.map(({run,request}) => {
  const card = stayChange(run,request,run.session_id);
  return card ? {expected_revision: request.revision, ...card.patch} : null;
});
console.log(JSON.stringify(clicks));
