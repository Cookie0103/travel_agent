/** Application state and recovery; only explicit user actions can submit or confirm. */
"use client";
import type { Choice, MessageSelection } from "./api";
import {
  choiceMessage,
  selectionText,
  type FormAnswers,
  type Pick,
} from "./choices";
import { useCallback, useEffect, useRef, useState } from "react";
import { useHotelSelection } from "./use-hotel-selection";
import {
  api,
  ApiError,
  messageInput,
  readDraft,
  readConfirmedPlan,
  readRunHistory,
  readTripHistory,
  createTrip,
  confirmPlan,
  type TripSummary,
  readEvents,
  readWhile,
  type Identity,
  type RequestState,
  type Run,
  type HistoricalRun,
  type Plan,
  type Hotels,
  type AppEvent,
  type Booking,
} from "./api";
import type { components } from "./api-types";
import { runFailureMessage } from "./business-status";
import { updateTripSummary } from "./trip-summary";
import {
  isCardEvent,
  belongsToRun,
  matchesRun,
  historicalChoiceEvents,
  type RunBinding,
} from "./early-cards";
import {
  persistIdentity,
  restoreIdentity,
  forgetIdentity,
  pendingFor,
} from "./identity-storage";
import { mergeHistory, mergeRun } from "./history";
import { followMemory, followRun, isRunActive } from "./run-stream";
import { errorKindFor, type ErrorKind } from "./error-actions";
import type { Mode } from "./models";
import type { ConditionPatch } from "./condition-patch";

const message = (error: unknown) =>
  error instanceof Error ? error.message : "操作失败，请重试。";

export function useWorkspace({
  savedOnly = false,
}: { savedOnly?: boolean } = {}) {
  const [identity, setIdentity] = useState<Identity>();
  const [request, setRequest] = useState<RequestState>();
  const [run, setRun] = useState<Run>();
  const [history, setHistory] = useState<HistoricalRun[]>([]);
  const [historyBefore, setHistoryBefore] = useState<string | null>(null);
  const [historyError, setHistoryError] = useState("");
  const [trips, setTrips] = useState<TripSummary[]>([]);
  const [tripCursor, setTripCursor] = useState<string | null>(null);
  const [events, setEvents] = useState<AppEvent[]>([]);
  const [hotels, setHotels] = useState<Hotels>();
  const [choiceCards, setChoiceCards] = useState<Choice[]>([]);
  const [plan, setPlan] = useState<Plan>();
  const [confirmation, setConfirmation] = useState<{
    session_id: string;
    draft_id: string;
    plan_id: string;
    version: number;
  }>();
  const confirming = useRef(false);
  const [planOrigin, setPlanOrigin] = useState<RunBinding>();
  const [hotelOrigin, setHotelOrigin] = useState<RunBinding>();
  const [bookings, setBookings] = useState<Booking[]>([]);
  const [errorState, setErrorState] = useState<{
    message: string;
    kind: ErrorKind;
  }>({ message: "", kind: "other" });
  const error = errorState.message;
  const setError = useCallback(
    (message: string, kind: ErrorKind = "other") =>
      setErrorState({ message, kind }),
    [],
  );
  const [sendError, setSendError] = useState("");
  const [busy, setBusy] = useState(false);
  const [restoring, setRestoring] = useState(true);
  const stream = useRef<AbortController | null>(null);
  const following = useRef(false); // 当前是否有连接在跟随运行直到终态
  const loginUser = useRef<components["schemas"]["DemoIdentity"] | undefined>(
    undefined,
  );
  const cursor = useRef(0);
  const generation = useRef(0);
  const historyLoaded = useRef(false);
  const tripsLoaded = useRef(false);
  const owner = useRef<string | undefined>(undefined);

  const hotelSelection = useHotelSelection(
    identity,
    `${run?.run_id}:${run?.status}:${request?.revision}:${hotels?.cards.length}`,
  );

  const fail = useCallback(
    (failure: unknown, streamFailure = false) => {
      if (failure instanceof ApiError && failure.status === 401) {
        generation.current += 1;
        stream.current?.abort();
        cursor.current = 0;
        forgetIdentity(localStorage, sessionStorage, owner.current);
        owner.current = undefined;
        setIdentity(undefined);
        setRequest(undefined);
        setRun(undefined);
        setHistory([]);
        setHistoryBefore(null);
        historyLoaded.current = false;
        tripsLoaded.current = false;
        setTrips([]);
        setTripCursor(null);
        setEvents([]);
        setHotels(undefined);
        setChoiceCards([]);
        setPlan(undefined);
        setConfirmation(undefined);
        setPlanOrigin(undefined);
        setHotelOrigin(undefined);
        setBookings([]);
        setBusy(false);
        setRestoring(false);
        setError("身份已失效，请重新创建演示会话。");
      } else {
        setError(message(failure), errorKindFor(failure, streamFailure));
      }
    },
    [setError],
  );

  const remember = useCallback((value: Identity) => {
    persistIdentity(localStorage, sessionStorage, value);
    owner.current = value.token;
    setIdentity(value);
  }, []);

  const hydrate = useCallback(
    async (
      event: { presentation?: unknown; context?: unknown },
      current: Identity,
      active: () => boolean,
      binding: RunBinding,
    ) => {
      const payload = event.presentation as
        | { data?: Hotels | Plan | (Choice & { component: "choice" }) }
        | undefined;
      const data = payload?.data;
      if (!data || !active() || !belongsToRun(event, binding)) return;
      if ("component" in data && data.component === "choice") {
        const card = await api<Choice>(
          `/sessions/${current.session_id}/choices/${data.choice_id}`,
          current.token,
        );
        if (
          !active() ||
          card.session_id !== binding.session_id ||
          card.source_run_id !== binding.run_id
        )
          return;
        setChoiceCards((old) => [
          ...old.filter((existing) => existing.choice_id !== card.choice_id),
          card,
        ]);
      } else if ("component" in data && data.component === "hotel_comparison") {
        setHotels(data);
        setHotelOrigin(binding);
      } else if ("draft_id" in data && data.draft_id) {
        const displayed = await readDraft(data.draft_id, current.token);
        if (!active()) return;
        setPlan(displayed);
        setPlanOrigin(binding);
      } else if ("plan_id" in data && data.plan_id) {
        const displayed = await readConfirmedPlan({
          plan_id: data.plan_id,
          token: current.token,
        });
        if (!active() || !displayed) return;
        setPlan(displayed);
        setPlanOrigin(binding);
      }
    },
    [],
  );

  const watchMemory = useCallback(
    (current: Identity, final: Run) => {
      // 记忆确认卡在本轮结束后异步生成：后台低频补卡，不阻塞本轮收尾。
      const started = generation.current;
      const inSession = () =>
        generation.current === started && owner.current === current.token;
      void followMemory({
        initial: final,
        status: () => api<Run>(`/runs/${final.run_id}`, current.token),
        wait: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
        active: inSession,
        hydrate: async (_event, updated) => {
          if (!inSession() || !matchesRun(updated, final)) return;
          for (const { event, run } of historicalChoiceEvents([updated])) {
            if (event !== _event) continue;
            await hydrate(event, current, inSession, run);
            if (!inSession()) return;
            setHistory((old) =>
              old.map((row) =>
                row.run_id === updated.run_id
                  ? { ...row, ...mergeRun(row, updated) }
                  : row,
              ),
            );
            setRun((old) =>
              old && matchesRun(old, updated) ? mergeRun(old, updated) : old,
            );
          }
        },
      }).catch(() => undefined);
    },
    [hydrate],
  );

  const connect = useCallback(
    async (current: Identity, runId: string, after: number) => {
      stream.current?.abort();
      const controller = new AbortController();
      stream.current = controller;
      const started = generation.current;
      const active = () =>
        !controller.signal.aborted && generation.current === started;
      cursor.current = after;
      following.current = true;
      // 早期出卡按事件顺序串行；失败静默，运行结束后的 hydrate 为准。
      let early = Promise.resolve();
      let failedReason: string | null = null; // 最近一次失败工具步骤或运行级失败事件的封闭原因码
      let failedTool: string | null = null;
      let failedExternal: AppEvent["external"] = null;
      let latest: Run | undefined;
      const receive = (event: AppEvent) => {
        const binding = { session_id: current.session_id, run_id: runId };
        if (
          !belongsToRun(event, binding) ||
          event.sequence <= cursor.current ||
          !active()
        )
          return;
        cursor.current = event.sequence;
        if (
          event.kind === "tool_finished" &&
          event.code &&
          !event.external?.provisional
        ) {
          failedReason = event.reason ?? null;
          failedTool = event.tool_name;
          failedExternal = event.external;
        } else if (
          event.kind === "tool_finished" &&
          !event.code &&
          event.tool_name === failedTool
        ) {
          failedReason = null;
          failedTool = null;
          failedExternal = null;
        }
        // 运行级失败事件在最后到达；其封闭原因码优先于此前的工具原因。
        if (event.kind === "failed" && event.reason)
          failedReason = event.reason;
        if (event.kind === "failed") failedExternal = event.external;
        setEvents((old) => [...old.slice(-79), event]);
        if (isCardEvent(event))
          early = early
            .then(() => hydrate(event, current, active, binding))
            .catch(() => undefined);
      };
      try {
        // 流 EOF 只说明连接结束：followRun 查 /runs 状态，未终态则带游标退避重连。
        const outcome = await followRun({
          read: (from) =>
            readEvents(runId, current.token, from, controller.signal, receive),
          cursor: () => cursor.current,
          status: async () =>
            (latest = await api<Run>(`/runs/${runId}`, current.token)),
          wait: (ms) =>
            new Promise((resolve) => {
              const timer = setTimeout(resolve, ms);
              controller.signal.addEventListener("abort", () => {
                clearTimeout(timer);
                resolve();
              });
            }),
          active,
        });
        if (outcome === "exhausted" && active()) {
          setError(
            "进度连接多次中断，任务可能仍在后台执行。请点击“重新连接进度”继续查看，期间不要重复发送。",
            "stream",
          );
          return;
        }
        await early;
        const final = latest;
        if (outcome !== "terminal" || !final || !active()) return;
        // 连接已读到终态：此前的进度连接类错误不再适用。
        setErrorState((old) =>
          old.kind === "stream" ? { message: "", kind: "other" } : old,
        );
        if (
          !matchesRun(final, { session_id: current.session_id, run_id: runId })
        )
          throw new Error("执行记录不属于当前旅行或轮次。");
        setRun((old) => mergeRun(old, final));
        setHistory((old) =>
          old.map((row) =>
            row.run_id === final.run_id
              ? { ...row, ...mergeRun(row, final) }
              : row,
          ),
        );
        for (const event of final.presentations ?? [])
          await hydrate(event, current, active, final);
        if (!active()) return;
        watchMemory(current, final);
        const state = await api<RequestState>(
          `/sessions/${current.session_id}/request`,
          current.token,
        );
        if (!active()) return;
        setRequest(state);
        setTrips((old) =>
          active() ? updateTripSummary(old, current.session_id, state) : old,
        );
        const savedBookings = await api<Booking[]>(
          `/sessions/${current.session_id}/bookings`,
          current.token,
        );
        if (!active()) return;
        setBookings(savedBookings);
        if (final.error_code && final.business_result?.kind !== "stage_failed")
          setError(
            runFailureMessage(
              final.error_code,
              failedReason,
              failedExternal,
              final.answer,
            ),
            "run",
          );
      } catch (failure) {
        if (active()) fail(failure, true);
      } finally {
        if (stream.current === controller) following.current = false;
        if (active()) setBusy(false);
      }
    },
    [hydrate, fail, setError, watchMemory],
  );

  const restoreConversation = useCallback(
    async (current: Identity, active: () => boolean) => {
      let latestId = current.run_id;
      try {
        const page = await readRunHistory(current);
        if (!active()) return;
        setHistory((old) =>
          active() ? mergeHistory(old, page.items, current.session_id) : old,
        );
        if (!historyLoaded.current) {
          setHistoryBefore(page.next_before);
          historyLoaded.current = true;
        }
        setHistoryError("");
        for (const { event, run } of historicalChoiceEvents(page.items))
          await hydrate(event, current, active, run);
        latestId = page.items.at(-1)?.run_id;
      } catch (failure) {
        if (!active()) return;
        if (!(failure instanceof ApiError && failure.status === 404))
          throw failure;
        setHistoryError("当前服务版本暂不支持旅行历史。");
      }
      if (!latestId || !active()) return;
      const saved = await api<Run>(`/runs/${latestId}`, current.token);
      if (!active()) return;
      if (
        !matchesRun(saved, { session_id: current.session_id, run_id: latestId })
      )
        throw new Error("执行记录不属于当前旅行或轮次。");
      setRun((old) => (active() ? mergeRun(old, saved) : old));
      setHistory((old) =>
        old.map((row) =>
          row.run_id === saved.run_id
            ? { ...row, ...mergeRun(row, saved) }
            : row,
        ),
      );
      for (const event of saved.presentations ?? [])
        await hydrate(event, current, active, saved);
      if (!active()) return;
      if (isRunActive(saved.status)) {
        setBusy(true);
        void connect(current, saved.run_id, 0);
      } else {
        watchMemory(current, saved);
      }
    },
    [connect, hydrate, watchMemory],
  );

  const readTrips = useCallback(
    async (current: Identity, active: () => boolean) => {
      let page = await readTripHistory(current.token);
      if (!active()) return;
      let selected = page.items.find(
        (item) => item.session_id === current.session_id,
      );
      const loaded = [...page.items];
      while (!selected && page.next_cursor && active()) {
        page = await readTripHistory(current.token, page.next_cursor);
        if (!active()) return;
        loaded.push(...page.items);
        selected = page.items.find(
          (item) => item.session_id === current.session_id,
        );
      }
      if (!active()) return;
      setTrips((old) => {
        if (!active()) return old;
        const rows = new Map(
          [...old, ...loaded].map((item) => [item.session_id, item]),
        );
        return [...rows.values()].sort(
          (a, b) =>
            Date.parse(b.created_at) - Date.parse(a.created_at) ||
            b.session_id.localeCompare(a.session_id),
        );
      });
      if (!tripsLoaded.current) {
        setTripCursor(page.next_cursor);
        tripsLoaded.current = true;
      }
      if (!selected) throw new Error("旅行历史中未找到当前旅行，请重试读取。");
      return selected;
    },
    [],
  );
  const loadTrip = useCallback(
    async (current: Identity, active: () => boolean) => {
      if (!savedOnly) {
        const state = await api<RequestState>(
          `/sessions/${current.session_id}/request`,
          current.token,
        );
        if (!active()) return;
        setRequest(state);
        const savedBookings = await api<Booking[]>(
          `/sessions/${current.session_id}/bookings`,
          current.token,
        );
        if (!active()) return;
        setBookings(savedBookings);
      }
      let planId = current.plan_id;
      try {
        const selected = await readTrips(current, active);
        if (!active()) return;
        planId = selected?.plan_id ?? undefined;
        if (savedOnly) setHistoryError("");
      } catch (failure) {
        if (!active()) return;
        if (!(failure instanceof ApiError && failure.status === 404))
          throw failure;
        setHistoryError("当前服务版本暂不支持旅行历史。");
      }
      const savedPlan = await readConfirmedPlan({
        token: current.token,
        plan_id: planId,
      });
      if (!active()) return;
      setPlan(savedPlan);
      if (savedPlan) setConfirmation(undefined);
      setPlanOrigin(undefined);
      setIdentity((old) =>
        old?.token === current.token && old.session_id === current.session_id
          ? { ...old, plan_id: planId }
          : old,
      );
      if (!savedOnly) await restoreConversation(current, active);
    },
    [readTrips, restoreConversation, savedOnly],
  );

  useEffect(() => {
    let mounted = true;
    const started = generation.current;
    const active = () => mounted && generation.current === started;
    async function restore() {
      try {
        const current = restoreIdentity(localStorage, sessionStorage);
        if (!current || !active()) return;
        // Server authentication decides validity; a network error keeps this identity.
        owner.current = current.token;
        setIdentity(current);
        await loadTrip(current, active);
      } catch (failure) {
        if (active()) fail(failure);
      } finally {
        if (mounted) setRestoring(false);
      }
    }
    void restore();
    return () => {
      mounted = false;
      // 导航后迟到的请求不能覆盖新页面已经保存的身份。
      generation.current += 1;
      stream.current?.abort();
    };
  }, [loadTrip, fail]);

  async function action(
    work: (
      read: ReturnType<typeof readWhile>,
      active: () => boolean,
    ) => Promise<void>,
  ) {
    const started = generation.current;
    setBusy(true);
    setError("");
    try {
      const active = () => generation.current === started;
      await work(readWhile(active), active);
      return active();
    } catch (failure) {
      if (generation.current === started) fail(failure);
      return false;
    } finally {
      if (generation.current === started) setBusy(false);
    }
  }
  async function login() {
    generation.current += 1;
    stream.current?.abort();
    await action(async (read, active) => {
      // 创建会话失败时保留已创建的用户，重试复用它，避免每次点击都留下孤儿用户。
      const user =
        loginUser.current ??
        (loginUser.current = await read(
          api<components["schemas"]["DemoIdentity"]>(
            "/demo/login",
            undefined,
            "POST",
            { display_name: "旅行者" },
          ),
        ));
      if (!active()) return;
      let session;
      try {
        session = await read(createTrip(user.token));
      } catch (failure) {
        if (failure instanceof ApiError && failure.status === 401)
          loginUser.current = undefined;
        throw failure;
      }
      loginUser.current = undefined;
      if (!active()) return;
      const current = { ...user, session_id: session.session_id };
      remember(current);
      setRun(undefined);
      setHistory([]);
      setHistoryBefore(null);
      setHistoryError("");
      historyLoaded.current = true;
      tripsLoaded.current = false;
      setTrips([]);
      setTripCursor(null);
      setHotels(undefined);
      setChoiceCards([]);
      setPlan(undefined);
      setConfirmation(undefined);
      setPlanOrigin(undefined);
      setHotelOrigin(undefined);
      setBookings([]);
      setEvents([]);
      const state = await read(
        api<RequestState>(
          `/sessions/${current.session_id}/request`,
          current.token,
        ),
      );
      if (!active()) return;
      setRequest(state);
      await readTrips(current, active);
    });
  }
  async function changeTrip(sessionId?: string) {
    if (!identity || busy || restoring) return false;
    const started = ++generation.current;
    setRestoring(true);
    stream.current?.abort();
    cursor.current = 0;
    try {
      return await action(async (read, active) => {
        const selected = await read(
          sessionId
            ? api<components["schemas"]["SessionView"]>(
                `/sessions/${sessionId}`,
                identity.token,
              )
            : createTrip(identity.token),
        );
        if (!active()) return;
        const current: Identity = {
          token: identity.token,
          session_id: selected.session_id,
        };
        current.pending_message = pendingFor(sessionStorage, current);
        setRequest(undefined);
        setRun(undefined);
        setHistory([]);
        setHistoryBefore(null);
        historyLoaded.current = false;
        setHistoryError("");
        setSendError("");
        setEvents([]);
        setHotels(undefined);
        setChoiceCards([]);
        setPlan(undefined);
        setConfirmation(undefined);
        setPlanOrigin(undefined);
        setHotelOrigin(undefined);
        setBookings([]);
        remember(current);
        await loadTrip(current, active);
      });
    } finally {
      if (generation.current === started) setRestoring(false);
    }
  }
  async function loadMoreTrips() {
    if (!identity || !tripCursor || busy) return;
    await action(async (read, active) => {
      const page = await read(readTripHistory(identity.token, tripCursor));
      if (!active()) return;
      setTrips((old) =>
        active()
          ? [
              ...new Map(
                [...old, ...page.items].map((item) => [item.session_id, item]),
              ).values(),
            ]
          : old,
      );
      setTripCursor(page.next_cursor);
    });
  }
  /** 条件版本冲突（409）：重读最新条件并提示，用户核对后再重试；其他错误原样抛出。 */
  async function refreshOnConflict(
    failure: unknown,
    current: Identity,
    read: ReturnType<typeof readWhile>,
    active: () => boolean,
  ) {
    if (!(failure instanceof ApiError) || failure.status !== 409)
      return failure;
    try {
      const state = await read(
        api<RequestState>(
          `/sessions/${current.session_id}/request`,
          current.token,
        ),
      );
      if (!active()) return failure;
      setRequest(state);
      setTrips((old) => updateTripSummary(old, current.session_id, state));
      setHotels(undefined);
      setChoiceCards([]);
    } catch {
      return failure;
    }
    return new ApiError(
      `${failure.message}（已刷新为最新条件，请核对后重试）`,
      failure.status,
      failure.code,
    );
  }
  async function saveConditions(patch: ConditionPatch) {
    if (!identity || !request) return;
    if (
      Object.keys(patch.set ?? {}).length === 0 &&
      !(patch.clear ?? []).length
    )
      return true;
    return await action(async (read, active) => {
      const result = await read(
        api<components["schemas"]["RequestUpdateView"]>(
          `/sessions/${identity.session_id}/request`,
          identity.token,
          "PATCH",
          { expected_revision: request.revision, ...patch },
        ),
      ).catch(async (failure: unknown) => {
        throw await refreshOnConflict(failure, identity, read, active);
      });
      if (!active()) return;
      setRequest(result.request);
      setTrips((old) =>
        active()
          ? updateTripSummary(old, identity.session_id, result.request)
          : old,
      );
      setHotels(undefined);
      setChoiceCards([]);
      if (plan) {
        const displayed = await read(
          plan.draft_id
            ? readDraft(plan.draft_id, identity.token)
            : api<Plan>(`/plans/${plan.plan_id}`, identity.token),
        );
        if (active()) setPlan(displayed);
      }
    });
  }
  async function refresh() {
    if (!identity) return;
    await action(async (read, active) => {
      if (savedOnly) {
        await loadTrip(identity, active);
        return;
      }
      const state = await read(
        api<RequestState>(
          `/sessions/${identity.session_id}/request`,
          identity.token,
        ),
      );
      if (!active()) return;
      setRequest(state);
      setTrips((old) =>
        active() ? updateTripSummary(old, identity.session_id, state) : old,
      );
      setHotels(undefined);
      setChoiceCards([]);
      const savedBookings = await read(
        api<Booking[]>(
          `/sessions/${identity.session_id}/bookings`,
          identity.token,
        ),
      );
      if (!active()) return;
      setBookings(savedBookings);
      if (confirmation?.session_id === identity.session_id) {
        const displayed = await read(
          api<Plan>(`/plans/${confirmation.plan_id}`, identity.token),
        );
        if (!active()) return;
        setPlan(displayed);
        setPlanOrigin(undefined);
        setConfirmation(undefined);
      } else if (plan) {
        const displayed = await read(
          api<Plan>(
            plan.draft_id
              ? `/plan-drafts/${plan.draft_id}`
              : `/plans/${plan.plan_id}`,
            identity.token,
          ),
        );
        if (active()) setPlan(displayed);
      }
      if (active()) await restoreConversation(identity, active);
    });
  }
  async function send(text: string, mode: Mode, selection?: MessageSelection) {
    if (!identity || !text.trim() || busy) return false;
    const started = generation.current;
    const read = readWhile(() => generation.current === started);
    setBusy(true);
    setError("");
    try {
      setSendError("");
      const body = messageInput(
        identity.pending_message,
        text,
        mode,
        selection,
      );
      remember({ ...identity, pending_message: body });
      const submitted = await read(
        api<Run>(
          `/sessions/${identity.session_id}/messages`,
          identity.token,
          "POST",
          body,
        ),
      );
      if (generation.current !== started) return false;
      const current = {
        ...identity,
        run_id: submitted.run_id,
        pending_message: undefined,
      };
      remember(current);
      setRun(submitted);
      setHistory((old) =>
        generation.current === started
          ? mergeHistory(
              old,
              [{ ...submitted, prompt: body.text }],
              current.session_id,
            )
          : old,
      );
      setEvents([]);
      cursor.current = 0;
      await connect(current, submitted.run_id, 0);
      return generation.current === started;
    } catch (failure) {
      if (generation.current !== started) return false;
      if (failure instanceof ApiError && failure.status < 500)
        remember({ ...identity, pending_message: undefined });
      // 带条件版本的选择（酒店/选择卡）遇到 409：刷新条件，让用户在最新版本上重选。
      const reported = selection
        ? await refreshOnConflict(
            failure,
            identity,
            read,
            () => generation.current === started,
          )
        : failure;
      fail(reported);
      setSendError(message(reported));
      setBusy(false);
      return false;
    }
  }
  async function selectChoice(
    card: Choice,
    optionId: string,
    mode: Mode,
    answers?: FormAnswers,
    also: Pick[] = [],
  ) {
    if (
      !identity ||
      card.session_id !== identity.session_id ||
      busy ||
      restoring
    )
      return false;
    const option = card.options.find((option) => option.option_id === optionId);
    if (!option) return false;
    const started = generation.current;
    const chosen = [{ card, optionId }, ...also];
    const accepted = await send(
      also.length
        ? `统一确认：${chosen
            .map(
              (p) =>
                `${p.card.question} ${p.card.options.find((o) => o.option_id === p.optionId)?.label}`,
            )
            .join("；")}`
        : selectionText(card, optionId, answers),
      mode,
      choiceMessage(card, optionId, answers, also),
    );
    if (generation.current !== started) return false;
    try {
      const refreshed = await Promise.all(
        chosen.map((p) =>
          api<Choice>(
            `/sessions/${identity.session_id}/choices/${p.card.choice_id}`,
            identity.token,
          ),
        ),
      );
      if (generation.current === started)
        setChoiceCards((old) => [
          ...old.filter(
            (existing) =>
              !refreshed.some((r) => r.choice_id === existing.choice_id),
          ),
          ...refreshed,
        ]);
    } catch (failure) {
      if (generation.current === started) fail(failure);
    }
    return accepted;
  }
  async function confirm() {
    if (
      !identity ||
      !plan?.draft_id ||
      confirming.current ||
      confirmation?.draft_id === plan.draft_id ||
      plan.status === "confirmed"
    )
      return;
    confirming.current = true;
    try {
      await action(async (read, active) => {
        const displayed = await read(
          confirmPlan(plan.draft_id!, identity.token, (saved) => {
            if (!active()) return;
            setConfirmation({
              session_id: identity.session_id,
              draft_id: plan.draft_id!,
              plan_id: saved.plan_id,
              version: saved.version,
            });
            setPlan(undefined);
            if (planOrigin) {
              const business_result: NonNullable<Run["business_result"]> = {
                kind: "confirmed",
                plan_id: saved.plan_id,
                version: saved.version,
              };
              setRun((old) =>
                old && matchesRun(old, planOrigin)
                  ? { ...old, business_result }
                  : old,
              );
              setHistory((old) =>
                old.map((row) =>
                  matchesRun(row, planOrigin)
                    ? { ...row, business_result }
                    : row,
                ),
              );
            }
            remember({
              ...identity,
              plan_id: saved.plan_id,
              run_id: undefined,
            });
          }),
        );
        if (!active()) return;
        setPlan(displayed);
        setConfirmation(undefined);
        if (planOrigin) {
          const source = await read(
            api<Run>(`/runs/${planOrigin.run_id}`, identity.token),
          );
          if (!active()) return;
          if (!matchesRun(source, planOrigin))
            throw new Error("确认结果不属于原旅行或轮次。");
          setRun((old) =>
            old?.run_id === source.run_id ? mergeRun(old, source) : old,
          );
          setHistory((old) =>
            old.map((row) =>
              row.run_id === source.run_id
                ? { ...row, ...mergeRun(row, source) }
                : row,
            ),
          );
        }
      });
    } finally {
      confirming.current = false;
    }
  }
  async function holdOffer(offerId: string, revision: number) {
    if (!identity) return;
    await action(async (read, active) => {
      try {
        await read(
          api(
            `/sessions/${identity.session_id}/hotel-holds`,
            identity.token,
            "POST",
            {
              offer_id: offerId,
              expected_revision: revision,
            },
          ),
        );
      } finally {
        const savedBookings = await read(
          api<Booking[]>(
            `/sessions/${identity.session_id}/bookings`,
            identity.token,
          ),
        );
        if (active()) setBookings(savedBookings);
      }
    });
  }
  async function bookingAction(
    bookingId: string,
    operation: "confirm" | "reconcile",
  ) {
    if (!identity) return;
    await action(async (read, active) => {
      try {
        await read(
          api(`/bookings/${bookingId}/${operation}`, identity.token, "POST"),
        );
      } finally {
        const savedBookings = await read(
          api<Booking[]>(
            `/sessions/${identity.session_id}/bookings`,
            identity.token,
          ),
        );
        if (active()) setBookings(savedBookings);
      }
    });
  }
  async function lock(itemId: string) {
    if (!identity || !plan?.version) return;
    const ids = new Set(
      plan.cards.filter((item) => item.locked).map((item) => item.item_id),
    );
    if (ids.has(itemId)) ids.delete(itemId);
    else ids.add(itemId);
    await action(async (read, active) => {
      await read(
        api(`/plans/${plan.plan_id}/locks`, identity.token, "PATCH", {
          expected_version: plan.version,
          locked_item_ids: [...ids],
        }),
      );
      if (!active()) return;
      const displayed = await read(
        api<Plan>(`/plans/${plan.plan_id}`, identity.token),
      );
      if (active()) setPlan(displayed);
    });
  }
  async function reconnect() {
    if (!identity || !run) return;
    setError("");
    setBusy(true);
    await connect(identity, run.run_id, cursor.current);
  }
  async function viewRunPlan(runId: string) {
    if (!identity || busy || restoring) return false;
    return await action(async (read, active) => {
      const selected = await read(api<Run>(`/runs/${runId}`, identity.token));
      const binding = { session_id: identity.session_id, run_id: runId };
      if (!active()) return;
      if (!matchesRun(selected, binding))
        throw new Error("行程引用不属于当前旅行或轮次。");
      for (const event of selected.presentations ?? [])
        await hydrate(event, identity, active, binding);
    });
  }
  async function loadEarlier() {
    if (!identity || !historyBefore || busy) return;
    await action(async (read, active) => {
      const page = await read(readRunHistory(identity, historyBefore));
      if (!active()) return;
      setHistory((old) =>
        active() ? mergeHistory(old, page.items, identity.session_id) : old,
      );
      for (const { event, run } of historicalChoiceEvents(page.items))
        await hydrate(event, identity, active, run);
      setHistoryBefore(page.next_before);
    });
  }
  async function cancel() {
    if (!identity || !run) return;
    const started = generation.current;
    try {
      const cancelled = await api<Run>(
        `/runs/${run.run_id}/cancel`,
        identity.token,
        "POST",
      );
      if (generation.current !== started) return;
      setRun(cancelled);
      // 取消只是请求：保持 busy 直到跟随连接读到终态，避免此时再发送得到 409。
      // 没有连接在跟随（如已断线）时重新连接，由它读到终态并收尾。
      if (!following.current) {
        setBusy(true);
        void connect(identity, cancelled.run_id, cursor.current);
      }
    } catch (failure) {
      if (generation.current === started) fail(failure);
    }
  }
  return {
    identity,
    request,
    run,
    history,
    historyBefore,
    historyError,
    trips,
    tripCursor,
    events,
    hotels,
    hotelSelection,
    choiceCards,
    plan,
    confirmation,
    planOrigin,
    hotelOrigin,
    bookings,
    error,
    sendError,
    busy,
    restoring,
    fail,
    login,
    newTrip: () => changeTrip(),
    switchTrip: changeTrip,
    loadMoreTrips,
    saveConditions,
    send,
    selectChoice,
    confirm,
    holdOffer,
    bookingAction,
    lock,
    reconnect,
    errorKind: errorState.kind,
    runActive: !!run && isRunActive(run.status),
    loadEarlier,
    viewRunPlan,
    refresh,
    cancel,
  };
}
