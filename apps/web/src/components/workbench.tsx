/** Chat workspace composed from persisted business state and the selected model. */
"use client";
import { useId, useRef, useState } from "react";
import { useWorkspace } from "@/lib/use-workspace";
import { articleMessage } from "@/lib/articles";
import { ArticleReference } from "./articles";
import { useModels } from "@/lib/models";
import { Banner } from "./banner";
import { errorActions } from "@/lib/error-actions";
import { Composer, type Mode } from "./composer";
import { Conversation, Welcome } from "./conversation";
import { workspaceTab, type WorkspaceTab } from "@/lib/workspace-tabs";
import type { MessageSelection } from "@/lib/api";
import { TripPanel } from "./trip-panel";

export type Workspace = ReturnType<typeof useWorkspace>;

export function Workbench({
  articleId,
  referenceKey = articleId,
  embedded = false,
}: {
  articleId?: string;
  referenceKey?: string | number;
  embedded?: boolean;
}) {
  const workspace = useWorkspace();
  const [text, setText] = useState("");
  const [consumedArticle, setConsumedArticle] = useState<string | number>();
  const attachment = referenceKey !== consumedArticle ? articleId : undefined;
  const removeArticle = () => setConsumedArticle(referenceKey);
  const { mode, setMode, options, error: modelsError } = useModels();
  const [collapsed, setCollapsed] = useState(false);
  const [mobileTab, setMobileTab] = useState<WorkspaceTab>("chat");
  const viewId = useId();
  const chatTab = useRef<HTMLButtonElement>(null);
  const tripTab = useRef<HTMLButtonElement>(null);
  const expandPanel = useRef<HTMLButtonElement>(null);
  const active = !!(
    workspace.run && ["running", "cancelling"].includes(workspace.run.status)
  );
  const { identity } = workspace;
  const actions = errorActions(workspace.errorKind, workspace.runActive);
  const newTrip = () =>
    void workspace.newTrip().then((changed) => {
      if (changed) setText("");
    });
  const submit = (
    message: string,
    via: Mode,
    selection?: MessageSelection,
    reference?: string,
  ) => {
    if (!message.trim() || workspace.busy || workspace.restoring) return;
    const outgoing = reference ? articleMessage(reference, message) : message;
    void workspace.send(outgoing, via, selection).then((accepted) => {
      if (accepted) {
        setText((current) => (current === message ? "" : current));
        if (reference) setConsumedArticle(referenceKey);
      }
    });
  };
  const attention =
    !!workspace.plan?.draft_id ||
    workspace.bookings.some((booking) => booking.status === "held");
  const panelClass = `trip-panel${collapsed ? " is-collapsed" : ""}`;
  const Container = embedded ? "section" : "main";
  return (
    <Container
      className="chat-main"
      id={embedded ? undefined : "main-content"}
      tabIndex={-1}
    >
      {!identity ? (
        <>
          {workspace.error && <Banner kind="error">{workspace.error}</Banner>}
          {attachment && (
            <ArticleReference articleId={attachment} remove={removeArticle} />
          )}
          <Welcome workspace={workspace} />
        </>
      ) : (
        <div className="chat-layout" data-mobile-tab={mobileTab}>
          <div className="mobile-tabs" role="tablist" aria-label="工作区视图">
            {(["chat", "trip"] as const).map((tab) => (
              <button
                key={tab}
                ref={tab === "chat" ? chatTab : tripTab}
                id={`${viewId}-${tab}-tab`}
                role="tab"
                aria-selected={mobileTab === tab}
                aria-controls={`${viewId}-${tab}`}
                tabIndex={mobileTab === tab ? 0 : -1}
                onClick={() => setMobileTab(tab)}
                onKeyDown={(event) => {
                  const next = workspaceTab(event.key, tab);
                  if (!next) return;
                  event.preventDefault();
                  setMobileTab(next);
                  event.currentTarget.parentElement
                    ?.querySelector<HTMLButtonElement>(
                      `[id="${viewId}-${next}-tab"]`,
                    )
                    ?.focus();
                }}
              >
                {tab === "chat" ? "对话" : "本次行程"}
                {tab === "trip" && attention && (
                  <span className="dot" aria-label="有待处理" />
                )}
              </button>
            ))}
          </div>
          <section
            className="chat-pane"
            id={`${viewId}-chat`}
            role="tabpanel"
            aria-labelledby={`${viewId}-chat-tab`}
          >
            <div className="chat-toolbar">
              <label className="trip-picker">
                旅行
                <select
                  aria-label="切换旅行"
                  value={identity.session_id}
                  disabled={workspace.busy || workspace.restoring}
                  onChange={(event) =>
                    void workspace
                      .switchTrip(event.target.value)
                      .then((changed) => {
                        if (changed) setText("");
                      })
                  }
                >
                  {!workspace.trips.some(
                    (trip) => trip.session_id === identity.session_id,
                  ) && <option value={identity.session_id}>当前旅行</option>}
                  {workspace.trips.map((trip) => (
                    <option key={trip.session_id} value={trip.session_id}>
                      {trip.city || "未设置目的地"}
                      {trip.start_date ? ` · ${trip.start_date}` : ""}
                    </option>
                  ))}
                </select>
              </label>
              <button
                disabled={workspace.busy || workspace.restoring}
                onClick={newTrip}
              >
                新建旅行
              </button>
              {workspace.tripCursor && (
                <button
                  disabled={workspace.busy || workspace.restoring}
                  onClick={() => void workspace.loadMoreTrips()}
                >
                  更多旅行
                </button>
              )}

              <button
                ref={expandPanel}
                className="only-wide"
                aria-expanded={!collapsed}
                onClick={() => setCollapsed((value) => !value)}
              >
                本次行程
                {attention && <span className="dot" aria-label="有待处理" />}
              </button>
            </div>
            <div className="chat-scroll">
              {workspace.error && (
                <Banner kind="error">
                  {workspace.error}
                  {actions.refresh && (
                    <button
                      disabled={workspace.busy}
                      onClick={() => void workspace.refresh()}
                    >
                      读取最新条件与行程
                    </button>
                  )}
                  {actions.reconnect && (
                    <button
                      disabled={workspace.busy}
                      onClick={() => void workspace.reconnect()}
                    >
                      重新连接进度
                    </button>
                  )}
                </Banner>
              )}
              {identity.pending_message && (
                <Banner kind="warning">
                  上一条消息的响应未知；刷新也保留去重ID。
                  <button
                    disabled={workspace.busy}
                    onClick={() => {
                      const pending = identity.pending_message;
                      if (pending)
                        void workspace.send(pending.text, pending.mode);
                    }}
                  >
                    重试未获响应的消息
                  </button>
                </Banner>
              )}
              <Conversation
                workspace={workspace}
                mode={mode}
                send={submit}
                fill={setText}
                newTrip={newTrip}
                openPanel={() => {
                  setCollapsed(false);
                  setMobileTab("trip");
                  if (tripTab.current?.getClientRects().length)
                    tripTab.current.focus();
                }}
              />
            </div>
            <Composer
              mode={mode}
              setMode={setMode}
              options={options}
              text={text}
              setText={setText}
              busy={workspace.busy || workspace.restoring}
              active={active}
              stopping={workspace.run?.status === "cancelling"}
              modelsError={modelsError}
              send={(message, via) =>
                submit(message, via, undefined, attachment)
              }
              cancel={() => void workspace.cancel()}
              articleId={attachment}
              removeArticle={removeArticle}
            />
          </section>
          <TripPanel
            id={`${viewId}-trip`}
            labelledBy={`${viewId}-trip-tab`}
            workspace={workspace}
            className={panelClass}
            close={() => {
              setCollapsed(true);
              setMobileTab("chat");
              if (chatTab.current?.getClientRects().length)
                chatTab.current.focus();
              else expandPanel.current?.focus();
            }}
          />
        </div>
      )}
    </Container>
  );
}
