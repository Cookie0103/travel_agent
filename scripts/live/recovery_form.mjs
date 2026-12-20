// Node 24. Only the original request and a simulated user's explicit choice enter the form.
import { readFileSync } from "node:fs";
import {
  conditionsForm,
  conditionPatch,
  segmentPreview,
} from "../../apps/web/src/lib/condition-patch.ts";

const changes = JSON.parse(readFileSync(0, "utf8"));
console.log(JSON.stringify(changes.map(({request, index, day}) => {
  const start = performance.now();
  const form = conditionsForm(request);
  form.segmentDates[index] = day;
  const { nights, total } = segmentPreview(request, form.segmentDates);
  const patch = {expected_revision: request.revision, ...conditionPatch(request, form)};
  return { patch, nights, total, preview_ms: +(performance.now() - start).toFixed(4) };
})));
