/** Build a single explicit confirmation only from the latest server presentation. */
import type { Run, RequestState } from "./api";
import { belongsToRun } from "./early-cards.ts";
import { segmentPreview } from "./condition-patch.ts";

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

export function stayChange(
  run: Run,
  request: RequestState | undefined,
  sessionId: string | undefined,
) {
  if (
    !request ||
    !sessionId ||
    sessionId !== run.session_id ||
    run.status !== "completed" ||
    run.error_code
  )
    return null;
  const existing = request.segments;
  if (
    existing?.length !== 2 ||
    existing[0].depart !== existing[1].arrive ||
    existing[0].city === existing[1].city
  )
    return null;
  const cards = (run.presentations ?? []).filter(
    (event) =>
      event.kind === "presentation" && event.tool_name === "resolve_stay_dates",
  );
  if (cards.length !== 1) return null;
  const [card] = cards;
  if (
    !belongsToRun(card, run) ||
    typeof card.tool_call_id !== "string" ||
    !card.tool_call_id
  )
    return null;
  const payload = card.presentation;
  if (!record(payload) || payload.status !== "ok" || !record(payload.data))
    return null;
  const data = payload.data;
  if (
    data.component !== "stay_preview" ||
    data.status !== "needs_confirmation" ||
    data.request_revision !== request.revision ||
    !Array.isArray(data.segments) ||
    data.segments.length !== 2
  )
    return null;
  const [first, last]: unknown[] = data.segments;
  if (
    !record(first) ||
    !record(last) ||
    first.city !== existing[0].city ||
    last.city !== existing[1].city ||
    first.depart !== last.arrive ||
    typeof first.arrive !== "string" ||
    typeof first.depart !== "string" ||
    typeof last.depart !== "string"
  )
    return null;
  const old = [existing[0].arrive, existing[0].depart, existing[1].depart];
  const next = [first.arrive, first.depart, last.depart];
  if (next.filter((d, i) => d !== old[i]).length !== 1) return null;
  const preview = segmentPreview(request, next);
  if (
    !preview ||
    preview.nights.some((n) => n <= 0) ||
    preview.total !== data.total_nights ||
    preview.nights[0] !== first.nights ||
    preview.nights[1] !== last.nights
  )
    return null;
  const index = next.findIndex((d, i) => d !== old[i]);
  return {
    ...preview,
    original: old[index],
    changed: next[index],
    patch: { set: { segments: preview.segments }, clear: [] },
  };
}
