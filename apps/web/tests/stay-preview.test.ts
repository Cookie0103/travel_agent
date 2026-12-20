import test from "node:test";
import assert from "node:assert/strict";
import type { RequestState, Run } from "../src/lib/api";
import { stayChange } from "../src/lib/stay-preview.ts";

const request = {
  revision: 4,
  city: "福冈",
  start_date: "2027-03-26",
  end_date: "2027-04-05",
  segments: [
    {
      city: "福冈",
      arrive: "2027-03-26",
      depart: "2027-04-01",
      hotel_search_location: "博多",
    },
    { city: "长崎", arrive: "2027-04-01", depart: "2027-04-05" },
  ],
} as unknown as RequestState;
const context = { session_id: "session", run_id: "run" };
const data = {
  component: "stay_preview",
  status: "needs_confirmation",
  request_revision: 4,
  total_nights: 10,
  segments: [
    {
      city: "福冈",
      arrive: "2027-03-26",
      depart: "2027-03-31",
      nights: 5,
      hotel_search_location: "忽略",
    },
    { city: "长崎", arrive: "2027-03-31", depart: "2027-04-05", nights: 5 },
  ],
};
const card = {
  kind: "presentation",
  context,
  tool_name: "resolve_stay_dates",
  tool_call_id: "call",
  presentation: { status: "ok", data },
};
const run = {
  ...context,
  status: "completed",
  presentations: [card],
} as unknown as Run;

test("one click applies only the shown boundary and retains private search location", () => {
  const value = stayChange(run, request, "session");
  assert.ok(value);
  assert.equal(value.total, 10);
  assert.deepEqual(value.patch, {
    set: {
      segments: [
        { ...request.segments![0], depart: "2027-03-31" },
        { ...request.segments![1], arrive: "2027-03-31" },
      ],
    },
    clear: [],
  });
});

test("never present a stale, duplicate, foreign, unfinished or untrusted preview", () => {
  assert.equal(stayChange(run, request, "other"), null);
  assert.equal(
    stayChange({ ...run, status: "running" }, request, "session"),
    null,
  );
  assert.equal(stayChange(run, { ...request, revision: 5 }, "session"), null);
  for (const events of [
    [card, card],
    [{ ...card, context: { ...context, run_id: "prior" } }],
    [{ ...card, tool_call_id: null }],
    [{ ...card, tool_name: "text" }],
    [{ ...card, presentation: { status: "error", data } }],
  ]) {
    assert.equal(
      stayChange({ ...run, presentations: events }, request, "session"),
      null,
    );
  }
});

test("reject mismatched cities, night counts, date gaps, no-ops and multi-boundary changes", () => {
  for (const first of [
    { city: "熊本" },
    { nights: 7 },
    { depart: "2027-03-30" },
    { arrive: "2027-03-25", nights: 6 },
    { arrive: "2027-03-32" },
  ]) {
    const changed = {
      ...data,
      segments: [{ ...data.segments[0], ...first }, data.segments[1]],
    };
    assert.equal(
      stayChange(
        {
          ...run,
          presentations: [
            { ...card, presentation: { status: "ok", data: changed } },
          ],
        },
        request,
        "session",
      ),
      null,
    );
  }
  for (const altered of [
    { ...data, total_nights: 9 },
    { ...data, status: "quoted" },
    {
      ...data,
      segments: request.segments?.map((s, i) => ({ ...s, nights: i ? 4 : 6 })),
    },
  ]) {
    assert.equal(
      stayChange(
        {
          ...run,
          presentations: [
            { ...card, presentation: { status: "ok", data: altered } },
          ],
        },
        request,
        "session",
      ),
      null,
    );
  }
});
