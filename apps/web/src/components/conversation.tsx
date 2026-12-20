/** Persisted conversation turns plus the latest run's streamed reply and current cards. */
"use client";
import { useEffect, useRef } from "react";
import type { Workspace } from "./workbench";
import type { MessageSelection } from "@/lib/api";
import {
  hotelSelectionLive,
  lastHotelRunId,
  skipHotelsMessage,
} from "@/lib/hotel-flow";
import { HotelResults, planDays } from "./results";
import type { Run } from "@/lib/api";
import {
  belongsToRun,
  matchesRun,
  runCards,
  hotelsForRun,
} from "@/lib/early-cards";
import type { Mode } from "./composer";
import { RunSteps } from "./activity-drawer";
import { Markdown } from "./markdown";
import { Loading, Skeleton } from "./ui/loading";
import { Button } from "./ui/button";
import { ChoiceCard } from "./choice-card";
import { MemoryChoices } from "./memory-choices";
import { stayChange } from "@/lib/stay-preview";
import { isNearBottom } from "@/lib/scroll";
import { inactiveHotelReason } from "@/lib/availability";
import {
  runLabel,
  stageGuidance,
  runErrorMessage,
} from "@/lib/business-status";

const presets = ["比较酒店", "生成行程", "修改第二天下午"];
const examples = [
  "京都三天两夜，2 个大人，预算 5 万日元，想看寺庙，少走路",
  "下雨天京都有哪些室内景点？",
  "帮我比较这几天京都的酒店",
];

/** Keep the nearest scroll parent pinned to the end while the reader is already there; a new turn always jumps down (instantly). */
function useStickyBottom(turnKey: string | undefined) {
  const content = useRef<HTMLDivElement>(null);
  const sticky = useRef(true);
  useEffect(() => {
    const node = content.current;
    const scroller = node?.closest<HTMLElement>(".chat-scroll");
    if (!node || !scroller) return;
    const onScroll = () => {
      sticky.current = isNearBottom(scroller);
    };
    const toEnd = () =>
      scroller.scrollTo({ top: scroller.scrollHeight, behavior: "auto" });
    const observer = new ResizeObserver(() => {
      if (sticky.current) toEnd();
    });
    scroller.addEventListener("scroll", onScroll, { passive: true });
    observer.observe(node);
    return () => {
      scroller.removeEventListener("scroll", onScroll);
      observer.disconnect();
    };
  }, []);
  useEffect(() => {
    if (!turnKey) return;
    sticky.current = true;
    const scroller = content.current?.closest<HTMLElement>(".chat-scroll");
    // Instant, not smooth: a smooth animation toward the old height fires scroll events
    // that look like "reader scrolled up" while the new turn's content is still growing.
    scroller?.scrollTo({ top: scroller.scrollHeight, behavior: "auto" });
  }, [turnKey]);
  return content;
}

export function Welcome({ workspace }: { workspace: Workspace }) {
  return (
    <section className="welcome">
      <h1>想去哪里玩？</h1>
      <p>
        用一句话说出目的地、天数、人数、预算和偏好，我会比较酒店、检查行程，并在你确认后才保存。
      </p>
      <Button
        disabled={workspace.busy || workspace.restoring}
        onClick={() => void workspace.login()}
      >
        {workspace.restoring ? "正在恢复上次会话…" : "开始"}
      </Button>
      <p className="muted small">
        实时规划支持日本国内；离线演示使用京都样本。
      </p>
    </section>
  );
}

export function Conversation({
  workspace,
  mode,
  send,
  fill,
  newTrip,
  openPanel,
}: {
  workspace: Workspace;
  mode: Mode;
  send: (text: string, mode: Mode, selection?: MessageSelection) => void;
  fill: (text: string) => void;
  newTrip: () => void;
  openPanel: () => void;
}) {
  const { run } = workspace;
  const running = ["running", "cancelling"].includes(run?.status ?? "");
  const currentPrompt = workspace.history.find(
    (row) => row.run_id === run?.run_id,
  )?.prompt;
  const turns = [
    ...workspace.history.filter((row) => row.run_id !== run?.run_id),
    ...(run ? [run] : []),
  ];
  const hotelRunId = lastHotelRunId(turns, (turn) => {
    const found = hotelsForRun(turn, workspace.hotels, workspace.hotelOrigin);
    return !!found && (found.cards.length > 0 || !!found.segments?.length);
  });
  const stream = useStickyBottom(
    workspace.identity?.pending_message?.client_message_id ?? run?.run_id,
  );
  return (
    <div className="conversation-stream" aria-live="polite" ref={stream}>
      {workspace.restoring && <Loading>正在恢复对话历史…</Loading>}
      {workspace.historyError && <p role="alert">{workspace.historyError}</p>}
      {workspace.historyBefore && (
        <button
          disabled={workspace.busy}
          onClick={() => void workspace.loadEarlier()}
        >
          加载更早对话
        </button>
      )}
      {!workspace.restoring &&
        !workspace.historyError &&
        !workspace.error &&
        !workspace.history.length &&
        !run &&
        !workspace.identity?.pending_message && (
          <div className="empty-chat">
            <h1>想去哪里玩？</h1>
            <p className="muted">
              直接告诉我旅行计划，也可以先试试下面的示例。
            </p>
            <div className="chips">
              {mode === "offline"
                ? presets.map((label) => (
                    <button
                      key={label}
                      className="chip"
                      disabled={workspace.busy}
                      onClick={() => send(`演示：${label}`, "offline")}
                    >
                      {label}
                    </button>
                  ))
                : examples.map((example) => (
                    <button
                      key={example}
                      className="chip"
                      onClick={() => fill(example)}
                    >
                      {example}
                    </button>
                  ))}
            </div>
            <p className="small muted">
              实时规划支持日本国内；离线演示使用京都样本。
            </p>
          </div>
        )}
      {workspace.history
        .filter((row) => row.run_id !== run?.run_id)
        .map((row) => (
          <section className="conversation-turn" key={row.run_id}>
            <div className="ml-auto w-fit max-w-[85%] rounded-2xl rounded-br-md bg-primary-soft px-4 py-3 text-base whitespace-pre-wrap text-text wrap-anywhere">
              {row.prompt}
            </div>
            <div className="bg-bg text-text">
              <div className="min-w-0 space-y-3">
                <p className="run-status">{runLabel(row)}</p>
                {row.answer && !stageGuidance(row) && (
                  <div className="answer">
                    <Markdown text={row.answer} />
                  </div>
                )}
                <AnswerNotices run={row} />
                {runErrorMessage(row) && (
                  <p className="error">{runErrorMessage(row)}</p>
                )}
                <StageFailure
                  workspace={workspace}
                  run={row}
                  latest={false}
                  mode={mode}
                  fill={fill}
                  newTrip={newTrip}
                  openPanel={openPanel}
                />
                <TurnCards
                  workspace={workspace}
                  run={row}
                  latest={false}
                  hotelRunId={hotelRunId}
                  mode={mode}
                  send={send}
                  openPanel={openPanel}
                />
              </div>
            </div>
          </section>
        ))}
      {currentPrompt && (
        <div className="ml-auto w-fit max-w-[85%] rounded-2xl rounded-br-md bg-primary-soft px-4 py-3 text-base whitespace-pre-wrap text-text wrap-anywhere">
          {currentPrompt}
        </div>
      )}
      {run && (
        <div className="bg-bg text-text">
          <div className="min-w-0 space-y-3">
            <p className="run-status">{running ? "处理中…" : runLabel(run)}</p>
            <RunSteps
              status={run.status}
              events={workspace.events.filter((event) =>
                belongsToRun(event, run),
              )}
            />
            {running && !run.answer && <Skeleton />}
            {run.answer && !stageGuidance(run) && (
              <div className="answer">
                <Markdown text={run.answer} />
              </div>
            )}
            <AnswerNotices run={run} />
            {runErrorMessage(run) && (
              <p className="error">{runErrorMessage(run)}</p>
            )}
            <StageFailure
              workspace={workspace}
              run={run}
              latest
              mode={mode}
              fill={fill}
              newTrip={newTrip}
              openPanel={openPanel}
            />
            {!workspace.events.some((event) => belongsToRun(event, run)) &&
              run.last_sequence > 0 && (
                <button
                  disabled={workspace.busy || workspace.restoring}
                  onClick={() => void workspace.reconnect()}
                >
                  查看执行步骤
                </button>
              )}
            <TurnCards
              workspace={workspace}
              run={run}
              latest
              hotelRunId={hotelRunId}
              mode={mode}
              send={send}
              openPanel={openPanel}
            />
          </div>
        </div>
      )}
      {workspace.identity?.pending_message && (
        <div className="ml-auto w-fit max-w-[85%] rounded-2xl rounded-br-md bg-primary-soft px-4 py-3 text-base whitespace-pre-wrap text-text wrap-anywhere">
          {workspace.identity.pending_message.text}
        </div>
      )}
      {workspace.sendError && (
        <div className="bg-bg text-text">
          <p className="error" role="alert">
            {workspace.sendError}
          </p>
        </div>
      )}
    </div>
  );
}

function AnswerNotices({ run }: { run: Run }) {
  return (
    <>
      {(run.stale_refs ?? 0) > 0 && (
        <p className="small muted">
          此回答中的 {run.stale_refs} 个报价已过期，可让我刷新。
        </p>
      )}
      {run.answer_truncated && (
        <p className="small muted">回答过长，已截断保存。</p>
      )}
    </>
  );
}

function StageFailure({
  workspace,
  run,
  latest,
  mode,
  fill,
  newTrip,
  openPanel,
}: {
  workspace: Workspace;
  run: Run;
  latest: boolean;
  mode: Mode;
  fill: (text: string) => void;
  newTrip: () => void;
  openPanel: () => void;
}) {
  const guidance = stageGuidance(run);
  if (!guidance) return null;
  const disabled = workspace.busy || workspace.restoring;
  return (
    <div className="error">
      <p>{guidance.message}</p>
      {latest && guidance.existingPlan && (
        <div className="chips">
          <button
            disabled={disabled}
            onClick={() =>
              void workspace.switchTrip(run.session_id).then((changed) => {
                if (!changed) return;
                openPanel();
                fill(
                  mode === "offline"
                    ? "演示：修改第二天下午"
                    : "请修改现有行程：",
                );
              })
            }
          >
            修改现有行程
          </button>
          <button disabled={disabled} onClick={newTrip}>
            新建另一趟旅行
          </button>
        </div>
      )}
    </div>
  );
}

function TurnCards({
  workspace,
  run,
  latest,
  hotelRunId,
  mode,
  send,
  openPanel,
}: {
  workspace: Workspace;
  run: Run;
  latest: boolean;
  hotelRunId: string | undefined;
  mode: Mode;
  send: (text: string, mode: Mode, selection?: MessageSelection) => void;
  openPanel: () => void;
}) {
  const references = runCards(run);
  const change =
    latest && !workspace.identity?.pending_message
      ? stayChange(run, workspace.request, workspace.identity?.session_id)
      : null;
  const plan = matchesRun(workspace.planOrigin, run)
    ? workspace.plan
    : undefined;
  const hotels = hotelsForRun(run, workspace.hotels, workspace.hotelOrigin);
  const resolvedChoices = (references.choices ?? []).map(
    (original) =>
      workspace.choiceCards.find(
        (card) => card.choice_id === original.choice_id,
      ) ?? original,
  );
  const memoryChoices = resolvedChoices.filter(
    (card) => card.kind === "memory_confirm",
  );
  const hotelLive = hotelSelectionLive({
    runId: run.run_id,
    lastHotelRunId: hotelRunId,
    latestRunId: latest ? run.run_id : undefined,
    revision: workspace.request?.revision,
    cardRevision: hotels?.cards[0]?.request_revision,
    view: workspace.hotelSelection,
  });
  const disabled =
    !hotelLive ||
    workspace.busy ||
    workspace.restoring ||
    ["running", "cancelling"].includes(run.status);
  const view = () => {
    if (plan) openPanel();
    else
      void workspace.viewRunPlan(run.run_id).then((loaded) => {
        if (loaded) openPanel();
      });
  };
  return (
    <>
      {change && (
        <section className="panel-block" aria-label="确认行程改期">
          <h3>
            待确认 · {change.original} 改为 {change.changed}
          </h3>
          {change.segments.map((row, i) => (
            <p key={row.city}>
              {row.city}　{row.arrive} 至 {row.depart}　{change.nights[i]} 晚
            </p>
          ))}
          <p className="small muted">
            合计 {change.total} 晚。确认后原报价和草稿失效，已有订单不变。
          </p>
          <Button
            type="button"
            disabled={workspace.busy || workspace.restoring}
            onClick={() => void workspace.saveConditions(change.patch)}
          >
            确认改期
          </Button>
        </section>
      )}
      {resolvedChoices
        .filter((card) => card.kind !== "memory_confirm")
        .map((card) => (
          <ChoiceCard
            key={card.choice_id}
            card={card}
            busy={workspace.busy || workspace.restoring}
            sessionId={workspace.identity?.session_id}
            revision={workspace.request?.revision}
            select={(optionId, answers) =>
              void workspace.selectChoice(card, optionId, mode, answers)
            }
          />
        ))}
      {memoryChoices.length > 0 && (
        <MemoryChoices
          cards={memoryChoices}
          busy={workspace.busy || workspace.restoring}
          sessionId={workspace.identity?.session_id}
          revision={workspace.request?.revision}
          submit={([first, ...rest]) =>
            void workspace.selectChoice(
              first.card,
              first.optionId,
              mode,
              undefined,
              rest,
            )
          }
        />
      )}
      {hotels && (
        <HotelResults
          key={`${run.run_id}:${workspace.request?.revision}`}
          hotels={hotels}
          displayRunId={run.run_id}
          disabled={disabled}
          inactiveReason={inactiveHotelReason({
            latest: hotelLive,
            busy:
              workspace.busy ||
              workspace.restoring ||
              ["running", "cancelling"].includes(run.status),
          })}
          revision={workspace.request?.revision}
          hold={workspace.holdOffer}
          choose={(card) =>
            send(
              `我选择酒店「${card.hotel_name}」（evidence_id=${card.evidence_id}），请保留已有景点和顺序，只按它调整首尾行程和时间。`,
              mode,
            )
          }
          chooseSegments={(selection) => send(selection.text, mode, selection)}
          selectionView={hotelLive ? workspace.hotelSelection : undefined}
          skip={
            hotelLive &&
            workspace.hotelSelection?.can_skip &&
            workspace.request?.revision !== undefined
              ? () => {
                  const skip = skipHotelsMessage(workspace.request!.revision);
                  send(skip.text, mode, skip);
                }
              : undefined
          }
          compact
        />
      )}
      {(plan || references.draftId || references.planId) && (
        <section className="plan-summary">
          <div>
            {plan?.draft_id ? (
              <>
                <strong>已生成 {planDays(plan).length} 天草稿</strong> ·{" "}
                {plan.validation.status === "conflict"
                  ? "有硬冲突，不能确认"
                  : plan.validation.status === "partial"
                    ? "部分可校验"
                    : "已通过当前范围校验"}
              </>
            ) : (
              <strong>
                {plan?.version
                  ? `已确认行程 · V${plan.version}`
                  : "本轮行程引用"}
              </strong>
            )}
            <br />
            <span className="small muted">
              {latest
                ? "在右侧查看行程"
                : "历史轮次的行程引用，当前状态按需读取"}
            </span>
          </div>
          <button
            disabled={workspace.busy || workspace.restoring}
            onClick={view}
          >
            查看本轮行程
          </button>
        </section>
      )}
    </>
  );
}
