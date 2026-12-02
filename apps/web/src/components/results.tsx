/** Render canonical business cards; money, provenance and conflicts come from the server. */
"use client";
import { Button } from "./ui/button";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import {
  planUnavailable,
  planRefreshNotice,
  hotelQuoteNeedsRefresh,
  expiredHotels,
  partyLabel,
  moneyLabel,
  hotelHoldBlockReason,
  budgetExcessLabel,
} from "@/lib/availability";
import { sourceHref, type Hotels, type Plan } from "@/lib/api";
import { canHoldHotel, sourceLabel } from "@/lib/data-mode";
import type { components } from "@/lib/api-types";
import {
  hotelGroups,
  selectedHotelOffer,
  segmentHotelRows,
  type HotelSelection,
} from "@/lib/hotel-groups";
import {
  effectiveChoices,
  selectionProgress,
  hotelPlanSelection,
  planBlockedReason,
  emptyHotelNotice,
  type HotelSelectionView,
} from "@/lib/hotel-flow";
import { hotelLinks } from "@/lib/hotel-links";
import { moreTile, scrollButtons } from "@/lib/hotel-more";
import { validationGroups, checkTargets } from "@/lib/validation-groups";
import { CalendarButton } from "./calendar-button";
const rakutenCredit = `<!-- Rakuten Web Services Attribution Snippet FROM HERE -->
<a href="https://developers.rakuten.com/" target="_blank">Supported by Rakuten Developers</a>
<!-- Rakuten Web Services Attribution Snippet TO HERE -->`;
export { planDays } from "@/lib/itinerary";
import {
  planDays,
  daySections,
  cleanNote,
  itineraryTime as date,
  inboundRouteText,
} from "@/lib/itinerary";

export function useClock() {
  const [now, setNow] = useState(0);
  useEffect(() => {
    const update = () => setNow(Date.now());
    update();
    const timer = setInterval(update, 10_000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

/** Guide/source references link out only when they are valid HTTPS URLs. */
export function SourceRef({ value }: { value: string | null }) {
  const href = value ? sourceHref(value) : undefined;
  return href ? (
    <a href={href} target="_blank" rel="noopener noreferrer">
      {value}
    </a>
  ) : (
    <>{value ?? "未知"}</>
  );
}

function Hotel({
  card,
  picker,
  badge,
  children,
}: {
  card: components["schemas"]["UiHotelCard"];
  picker?: ReactNode;
  /** Short positive highlight shown next to the price (e.g. lowest price). */
  badge?: ReactNode;
  children?: ReactNode;
}) {
  const links = hotelLinks(card);
  const review =
    card.review_average != null || card.review_count != null
      ? [
          card.review_average != null ? `★ ${card.review_average}` : null,
          card.review_count != null ? `${card.review_count}条评价` : null,
        ]
          .filter(Boolean)
          .join(" · ")
      : null;
  const excess = budgetExcessLabel(card.budget_excess, card.currency);
  const overLodging = card.lodging_exceeds_lodging_budget === true;
  const overNotes = [
    overLodging ? "报价超过住宿预算上限" : null,
    excess
      ? `超出原每间每晚预算 ${excess}（+${card.budget_excess_percent}%）`
      : null,
  ].filter(Boolean) as string[];
  return (
    <article className="hotel-card">
      <div className="hotel-media">
        {/* 楽天图片按供应商原URL展示；避免图片代理和公共缓存。 */}
        {card.image_url ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            className="hotel-image"
            src={card.image_url}
            alt=""
            loading="lazy"
            referrerPolicy="no-referrer"
          />
        ) : (
          <div className="hotel-image hotel-image-empty" aria-hidden="true">
            <svg viewBox="0 0 24 24" width="32" height="32" fill="none">
              <path
                d="M4 20V6l8-3 8 3v14M9 20v-4h6v4M8 9h.01M12 9h.01M16 9h.01M8 13h.01M12 13h.01M16 13h.01"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </div>
        )}
        <span className="hotel-source">{sourceLabel(card.data_mode)}</span>
      </div>
      <div className="hotel-top">
        <h3 title={card.hotel_name}>{card.hotel_name}</h3>
        {review && <p className="hotel-review">{review}</p>}
        {card.address && (
          <p className="hotel-address" title={card.address}>
            {card.address}
          </p>
        )}
        {picker && <div className="hotel-picker">{picker}</div>}
        <p className="hotel-room">{card.room_type}</p>
        {!!card.room_tags?.length && (
          <p className="hotel-fine">{card.room_tags.join(" · ")}</p>
        )}
        <ul className="hotel-facts">
          <li title="按酒店与所在城市主要车站的直线距离、每分钟 80 米估算">
            {card.station_walk_minutes == null
              ? "距离未知"
              : `到车站步行约 ${Math.round(card.station_walk_minutes)} 分钟`}
          </li>
          {card.partner_label && <li>{card.partner_label}</li>}
          <li className={card.breakfast ? "is-yes" : undefined}>
            {card.breakfast === null
              ? "早餐未知"
              : card.breakfast
                ? "含早餐"
                : "不含早餐"}
          </li>
          <li className={card.refundable ? "is-yes" : undefined}>
            {card.refundable === null
              ? "退款规则请以乐天为准"
              : card.refundable
                ? "可退"
                : "不可退"}
          </li>
        </ul>
        {card.qualification_unknown && (
          <p className="hotel-alert">
            房型资格未知，请先核实限制；不能据此判断适合。
          </p>
        )}
        {card.room_preference_mismatch && (
          <p className="hotel-alert">
            此房型为宿舍或舱房，不符合独立房间偏好。
          </p>
        )}
      </div>
      <div className="hotel-bottom">
        <div className="hotel-price-row">
          <strong className="hotel-price">
            {card.total === null
              ? "总价未知"
              : moneyLabel(card.total, card.currency)}
          </strong>
          {badge}
        </div>
        {card.price_basis && <p className="hotel-fine">{card.price_basis}</p>}
        <p className="hotel-fine">
          {card.data_mode === "live" ? (
            "含税和服务费，明细未知"
          ) : (
            <>
              基础 {moneyLabel(card.base_amount, card.currency)} · 税{" "}
              {moneyLabel(card.tax_amount, card.currency)} · 费{" "}
              {moneyLabel(card.fee_amount, card.currency)}
            </>
          )}
        </p>
        {card.nightly_room_prices?.length ? (
          <p className="hotel-fine">
            每房逐晚（按入住顺序） ·{" "}
            {card.nightly_room_prices
              .map((price) =>
                price == null ? "待核实" : moneyLabel(price, card.currency),
              )
              .join(" / ")}
          </p>
        ) : null}
        {card.upgrade_note && <p className="hotel-fine">{card.upgrade_note}</p>}
        {card.total_reason && (
          <p className="hotel-alert">{card.total_reason}</p>
        )}
        {overNotes.length > 0 && (
          <p className="hotel-budget" title={overNotes.join("；")}>
            <span className="hotel-chip is-warn" aria-hidden="true">
              {excess && card.budget_excess_percent
                ? `超预算 +${card.budget_excess_percent}%`
                : overLodging
                  ? "超出住宿预算上限"
                  : "超出原每间每晚预算"}
            </span>
            {excess && <span aria-hidden="true">每间每晚 {excess}</span>}
            <span className="sr-only">{overNotes.join("；")}</span>
          </p>
        )}
        {card.lodging_budget_unlimited && (
          <p className="hotel-fine">本段住宿预算不限</p>
        )}
        {card.lodging_exceeds_lodging_budget === false && (
          <p className="hotel-fine">报价在住宿预算上限内</p>
        )}
        {card.lodging_exceeds_lodging_budget === null &&
          !card.lodging_budget_unlimited && (
            <p className="hotel-fine">本报价与住宿上限的关系待核实。</p>
          )}
        {card.lodging_exceeds_trip_budget && (
          <p className="hotel-budget">
            <span className="hotel-chip is-error">住宿已超过全程预算</span>
          </p>
        )}
        <p className="hotel-fine">
          {String(card.stay.start_date)} — {String(card.stay.end_date)} ·{" "}
          {partyLabel(card.stay)}
        </p>
      </div>
      <div className="hotel-actions">
        {card.data_mode === "live" && (
          <div className="hotel-links">
            {links.info ? (
              <a
                className="hotel-link"
                href={links.info}
                target="_blank"
                rel="noopener noreferrer"
              >
                查看酒店 ↗
              </a>
            ) : (
              <p className="hotel-fine">酒店介绍链接未知</p>
            )}
            {links.plans && (
              <a
                className="hotel-link"
                href={links.plans}
                target="_blank"
                rel="noopener noreferrer"
              >
                套餐列表 ↗
              </a>
            )}
            {links.reservation && (
              <a
                className="hotel-link"
                href={links.reservation}
                target="_blank"
                rel="noopener noreferrer"
              >
                预订页面 ↗
              </a>
            )}
            {links.legacy && (
              <a
                className="hotel-link"
                href={links.legacy}
                target="_blank"
                rel="noopener noreferrer"
              >
                旧报价链接 ↗
              </a>
            )}
          </div>
        )}
        {children}
        <details className="hotel-provenance">
          <summary>来源与版本</summary>
          <p>
            有效至 {date(card.expires_at)}
            <br />
            来源：
            <SourceRef value={card.source_ref} />
            <br />
            适用条件版本 {card.request_revision}
            <br />
            来源版本 {card.content_version?.slice(0, 12) || "未知"}
          </p>
        </details>
      </div>
    </article>
  );
}

/** Horizontal strip of equal-height cards; native scrolling plus prev/next buttons. */
function HotelStrip({
  label,
  watch,
  children,
}: {
  label: string;
  watch: string;
  children: ReactNode;
}) {
  const regionId = useId();
  const ref = useRef<HTMLDivElement>(null);
  const [state, setState] = useState({
    overflow: false,
    canPrev: false,
    canNext: false,
  });
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const update = () =>
      setState((prev) => {
        const next = scrollButtons(
          el.scrollLeft,
          el.clientWidth,
          el.scrollWidth,
        );
        return next.overflow === prev.overflow &&
          next.canPrev === prev.canPrev &&
          next.canNext === prev.canNext
          ? prev
          : next;
      });
    update();
    el.addEventListener("scroll", update, { passive: true });
    const observer =
      typeof ResizeObserver === "undefined"
        ? undefined
        : new ResizeObserver(update);
    observer?.observe(el);
    for (const child of Array.from(el.children)) observer?.observe(child);
    return () => {
      el.removeEventListener("scroll", update);
      observer?.disconnect();
    };
  }, [watch]);
  const page = (direction: -1 | 1) =>
    ref.current?.scrollBy({
      left: direction * Math.max(ref.current.clientWidth * 0.8, 200),
      behavior: "auto",
    });
  return (
    <div className="hotel-strip-wrap">
      {state.overflow && (
        <div className="hotel-strip-nav">
          <Button
            variant="outline"
            type="button"
            aria-label="上一批酒店"
            aria-controls={regionId}
            disabled={!state.canPrev}
            onClick={() => page(-1)}
          >
            ←
          </Button>
          <Button
            variant="outline"
            type="button"
            aria-label="下一批酒店"
            aria-controls={regionId}
            disabled={!state.canNext}
            onClick={() => page(1)}
          >
            →
          </Button>
        </div>
      )}
      <div
        id={regionId}
        ref={ref}
        className="hotel-strip"
        tabIndex={0}
        role="region"
        aria-label={label}
      >
        {children}
      </div>
    </div>
  );
}

type HotelResultsProps = {
  compact?: boolean;
  choose?: (card: components["schemas"]["UiHotelCard"]) => void;
  chooseSegments?: (selection: HotelSelection & { text: string }) => void;
  hotels: Hotels;
  disabled: boolean;
  /** Why actions are disabled by the card's place in the conversation (history / busy). */
  inactiveReason?: string | null;
  revision?: number;
  hold: (offerId: string, revision: number) => Promise<void>;
  selectingSegment?: boolean;
  selectedEvidenceId?: string;
  /** Server-recorded picks per segment (button, chat or assignment card). */
  selectionView?: HotelSelectionView;
  /** Present only while the server says the user may plan without a hotel. */
  skip?: () => void;
};
function SkipHotels({
  skip,
  disabled,
}: {
  skip?: () => void;
  disabled: boolean;
}) {
  if (!skip) return null;
  return (
    <Button variant="outline" disabled={disabled} onClick={skip}>
      先不选酒店，先排行程
    </Button>
  );
}
export function HotelResults({
  hotels,
  disabled,
  inactiveReason,
  revision,
  hold,
  choose,
  chooseSegments,
  compact = false,
  selectingSegment = false,
  selectedEvidenceId,
  selectionView,
  skip,
}: HotelResultsProps) {
  const now = useClock();
  if (hotels.segments?.length && hotels.cards.length)
    return (
      <SegmentHotelResults
        hotels={hotels}
        disabled={disabled}
        inactiveReason={inactiveReason}
        revision={revision}
        hold={hold}
        chooseSegments={chooseSegments}
        compact={compact}
        now={now}
        selectionView={selectionView}
        skip={skip}
      />
    );
  const expired = expiredHotels(hotels, now);
  const groups = hotelGroups(hotels.cards);
  const more = moreTile(hotels);
  const notice = emptyHotelNotice(hotels);
  return (
    <section className={`results-section${compact ? " is-compact" : ""}`}>
      <div className="section-heading">
        <h2>酒店比较 · {groups.length}家</h2>
      </div>
      <p className="muted">{hotels.comparison.scope}</p>
      {hotels.comparison.room_preferences_question && (
        <p className="warning">{hotels.comparison.room_preferences_question}</p>
      )}
      {notice && (
        <div role="status" className="space-y-1">
          <p>{notice.message}</p>
          {notice.href && (
            <p>
              <a href={notice.href} target="_blank" rel="noopener noreferrer">
                打开乐天旅游自己找 ↗
              </a>
            </p>
          )}
          <p className="muted small">{notice.hint}</p>
        </div>
      )}
      {groups.length === 0 && !notice && <p>当前没有可展示的酒店报价。</p>}
      {hotels.comparison.budget_relation && (
        <p className="warning">{hotels.comparison.budget_relation.message}</p>
      )}
      {expired && (
        <p className="warning">
          报价已过期，当前最低价结论不可用；请重新比较酒店。
        </p>
      )}
      {!hotels.comparison.comparable && (
        <p className="warning">
          {groups.length === 0 ? "查询说明：" : "无法判定最低总价："}
          {hotels.comparison.reasons.join("；")}
        </p>
      )}
      <HotelStrip
        label={`酒店列表，共${groups.length}家，可左右滚动`}
        watch={`${hotels.cards.length}:${groups.length}:${more ? 1 : 0}`}
      >
        {groups.map((group) => (
          <HotelPackage
            key={group.hotel_id}
            offers={group.offers}
            disabled={disabled}
            inactiveReason={inactiveReason}
            revision={revision}
            hold={hold}
            choose={choose}
            selectingSegment={selectingSegment}
            selectedEvidenceId={selectedEvidenceId}
            expiredComparison={expired}
            lowest={hotels.comparison.lowest_offer_ids}
          />
        ))}
        {more && (
          <a
            className="hotel-card hotel-more"
            href={more.href}
            target="_blank"
            rel="noopener noreferrer"
          >
            <strong>{more.title} ↗</strong>
            <span className="muted small">{more.note}</span>
          </a>
        )}
      </HotelStrip>
      {hotels.cards.some((card) => card.data_mode === "live") && (
        <div
          className="small muted"
          dangerouslySetInnerHTML={{ __html: rakutenCredit }}
        />
      )}
      <SkipHotels skip={skip} disabled={disabled} />
    </section>
  );
}
function SegmentHotelResults({
  hotels,
  disabled,
  inactiveReason,
  revision,
  hold,
  chooseSegments,
  compact,
  now,
  selectionView,
  skip,
}: HotelResultsProps & { now: number }) {
  const [local, setLocal] = useState<Record<string, string>>({});
  const rows = segmentHotelRows(hotels);
  const choices = effectiveChoices(rows, local, selectionView);
  const { selection: selected, reason } = hotelPlanSelection(
    rows,
    local,
    selectionView,
    revision,
    now,
  );
  const blocked = planBlockedReason({
    selection: selected,
    reason,
    disabled,
    inactiveReason,
    canSubmit: !!chooseSegments,
  });
  const progress = selectionProgress(rows, local, selectionView);
  const count = progress.count;
  return (
    <section className={`results-section${compact ? " is-compact" : ""}`}>
      <h2>按住宿段选择酒店</h2>
      <p className="muted">
        每段选一家，选齐后统一规划。仅选择行程住宿，不会订房。
      </p>
      {rows.map((row) => {
        const pickedName = progress.names[row.check_in];
        return (
          <div key={row.check_in} className="segment-hotel-row">
            <h3>
              {row.city} · {row.check_in} → {row.check_out}
            </h3>
            {row.lodging_budget_unlimited && (
              <p className="small">本段住宿预算不限</p>
            )}
            {row.lodging_budget?.amount.upper && (
              <p className="small">
                {row.lodging_budget.basis === "per_room_night"
                  ? "每房每晚"
                  : "住宿总额"}
                上限{" "}
                {moneyLabel(
                  row.lodging_budget.amount.upper,
                  row.lodging_budget.currency,
                )}
              </p>
            )}
            {row.lodging_preference && (
              <p className="small">住宿偏好 · {row.lodging_preference}</p>
            )}
            <p className="small">
              {pickedName ? `已选择：${pickedName}` : "请选择本段入住酒店"}
            </p>
            <HotelResults
              hotels={{
                ...hotels,
                segments: undefined,
                cards: row.cards,
                comparison: {
                  ...row.comparison,
                  search_url:
                    row.comparison.search_url ?? hotels.comparison.search_url,
                },
                total_found: row.total_found,
                more_url: row.more_url,
                more_url_scope: row.more_url_scope,
              }}
              disabled={disabled}
              inactiveReason={inactiveReason}
              revision={revision}
              hold={hold}
              compact
              selectingSegment
              selectedEvidenceId={choices[row.check_in]}
              choose={(card) =>
                setLocal((previous) => ({
                  ...previous,
                  [row.check_in]: card.evidence_id,
                }))
              }
            />
          </div>
        );
      })}
      <p className="muted small">
        已选 {count}/{rows.length} 段
      </p>
      <div className="flex flex-wrap gap-2">
        <Button
          disabled={disabled || !selected || !chooseSegments}
          onClick={() => {
            if (selected && chooseSegments) chooseSegments(selected);
          }}
        >
          按已选酒店统一规划
        </Button>
        <SkipHotels skip={skip} disabled={disabled} />
      </div>
      {blocked ? (
        <p className="muted small" role="status">
          {blocked}
        </p>
      ) : null}
    </section>
  );
}
function HotelPackage({
  offers,
  disabled,
  inactiveReason,
  revision,
  hold,
  choose,
  lowest,
  expiredComparison,
  selectingSegment,
  selectedEvidenceId,
}: {
  offers: Hotels["cards"];
  disabled: boolean;
  inactiveReason?: string | null;
  revision?: number;
  hold: (offerId: string, revision: number) => Promise<void>;
  choose?: (card: Hotels["cards"][number]) => void;
  lowest: string[];
  expiredComparison: boolean;
  selectingSegment?: boolean;
  selectedEvidenceId?: string;
}) {
  const [selected, setSelected] = useState<string>();
  const card = selectedHotelOffer(offers, selected);
  const now = useClock();
  if (!card) return null;
  const expired = now > 0 && Date.parse(card.expires_at) <= now;
  const blockId = `block-${card.offer_id}`;
  const holdable = canHoldHotel(card.data_mode, selectingSegment);
  const blockReason =
    inactiveReason ??
    hotelHoldBlockReason({
      expired,
      totalKnown: card.total !== null || !holdable,
      revisionMatches:
        revision === undefined ? null : revision === card.request_revision,
    });
  return (
    <Hotel
      card={card}
      badge={
        !expiredComparison && lowest.includes(card.offer_id) ? (
          <span className="hotel-chip is-good">所列同口径报价中的最低价</span>
        ) : undefined
      }
      picker={
        offers.length > 1 ? (
          <label>
            房型/套餐
            <select
              aria-label={`${card.hotel_name}的房型/套餐`}
              value={card.offer_id}
              onChange={(event) => setSelected(event.target.value)}
            >
              {offers.map((offer, index) => (
                <option key={offer.offer_id} value={offer.offer_id}>
                  {index + 1}. {offer.room_type} ·{" "}
                  {offer.total === null
                    ? "总价未知"
                    : moneyLabel(offer.total, offer.currency)}
                </option>
              ))}
            </select>
          </label>
        ) : undefined
      }
    >
      {!holdable ? (
        <>
          {choose && (
            <Button
              className="hotel-cta"
              disabled={
                disabled || expired || revision !== card.request_revision
              }
              aria-describedby={blockReason ? blockId : undefined}
              onClick={() => choose(card)}
            >
              {selectedEvidenceId === card.evidence_id
                ? "已选用此酒店"
                : "选用此酒店"}
            </Button>
          )}
        </>
      ) : (
        <Button
          className="hotel-cta"
          disabled={
            disabled ||
            expired ||
            card.total === null ||
            revision !== card.request_revision
          }
          aria-describedby={blockReason ? blockId : undefined}
          onClick={() => void hold(card.offer_id, card.request_revision)}
        >
          暂留模拟房间
        </Button>
      )}
      {blockReason && (
        <p className="hotel-fine hotel-block" id={blockId}>
          {blockReason}
        </p>
      )}
    </Hotel>
  );
}

export function PlanResults({
  plan,
  disabled,
  confirm,
  lock,
  openCurrentDraft,
  token,
}: {
  plan: Plan;
  disabled: boolean;
  confirm?: () => Promise<void>;
  lock?: (id: string) => Promise<void>;
  openCurrentDraft?: () => Promise<void>;
  token?: string;
}) {
  const now = useClock();
  const stale = planUnavailable(plan, now);
  const refreshNotice = planRefreshNotice(plan, now);
  const blocked = stale || plan.validation.status === "conflict";
  const checkPrefix = useId();
  const groups = validationGroups(plan.validation.checks);
  const conflictCount = plan.validation.check_counts.conflict ?? 0;
  const unknownCount = plan.validation.check_counts.unknown ?? 0;
  const conflictGroups = groups.filter((group) => group.status === "conflict");
  const unknownGroups = groups.filter((group) => group.status === "unknown");
  const noteGroups = groups.filter((group) => group.status === "verified");
  const truncatedNote = (
    <p className="muted small">
      下列分类计数仅含当前明细；其余校验未展开，上方为完整总数。
    </p>
  );
  const renderGroup = (group: (typeof groups)[number], index: number) => (
    <div key={index}>
      <p className="check-group small">
        {group.status === "conflict"
          ? "冲突"
          : group.status === "unknown"
            ? "未知"
            : "备注"}{" "}
        · {group.label} · {group.checks.length}条
      </p>
      <ul className="small">
        {group.checks.map((check, position) => (
          <li key={position}>
            {check.message}{" "}
            {checkTargets(check.subject, plan.cards).map((target) => (
              <a key={target} href={`#${checkPrefix}-item-${target}`}>
                第{target + 1}项：{plan.cards[target].name}{" "}
              </a>
            ))}
          </li>
        ))}
      </ul>
    </div>
  );
  const days = planDays(plan);
  return (
    <section className="results-section">
      <div className="section-heading">
        <h2>{plan.draft_id ? "待确认行程" : `正式行程 · V${plan.version}`}</h2>
        <span className="tag">条件版本 {plan.request_revision}</span>
      </div>
      <div className="plan-head">
        <div className="plan-head-main">
          <p className={`status-bar status-bar-${plan.validation.status}`}>
            {plan.validation.status === "conflict"
              ? "有硬冲突，不能确认"
              : plan.validation.status === "partial"
                ? "部分可校验；仍有未知项"
                : "已通过当前范围校验"}
          </p>
          <p className="plan-stats">
            <span>
              已知费用{" "}
              <strong>{moneyLabel(plan.validation.known_cost, "JPY")}</strong>
            </span>
            <span className="muted small">
              估算 {moneyLabel(plan.validation.estimated_cost, "JPY")}
            </span>
            {unknownCount > 0 && (
              <span className="muted small">{unknownCount} 项待确认</span>
            )}
          </p>
        </div>
        {!plan.draft_id && token && (
          <CalendarButton
            planId={plan.plan_id}
            token={token}
            disabled={disabled}
          />
        )}
      </div>
      {!!plan.validation.hotel_transfers?.length && (
        <section aria-label="住宿接驳">
          <h3>住宿接驳</h3>
          <ul>
            {plan.validation.hotel_transfers.map((leg) => (
              <li key={leg}>{leg}</li>
            ))}
          </ul>
        </section>
      )}
      <p className="muted small">行程简介由 AI 整理，游玩时间为建议安排。</p>
      {refreshNotice && (
        <p role="alert" className={plan.draft_id ? "error" : "warning"}>
          {refreshNotice}
          {plan.current_draft_id && openCurrentDraft && (
            <button disabled={disabled} onClick={() => void openCurrentDraft()}>
              打开最新草稿
            </button>
          )}
        </p>
      )}
      {(conflictCount > 0 || !!conflictGroups.length) && (
        <div className="checks-conflict" role="alert">
          <p className="check-group">
            校验提醒 · 冲突 {conflictCount} · 未知 {unknownCount}
          </p>
          {conflictGroups.map(renderGroup)}
          {plan.validation.truncated && !unknownGroups.length && truncatedNote}
        </div>
      )}
      {!!unknownGroups.length && (
        <details className="checks-fold">
          <summary>
            {unknownCount} 项信息待确认（冲突 {conflictCount}）
          </summary>
          {plan.validation.truncated && truncatedNote}
          {unknownGroups.map(renderGroup)}
        </details>
      )}
      {!!noteGroups.length && (
        <div className="checks-fold">{noteGroups.map(renderGroup)}</div>
      )}
      {!!plan.changes?.length && (
        <details>
          <summary>查看本次差异</summary>
          {plan.changes.map((change) => (
            <p key={change.item_id} className="small">
              {change.op === "update"
                ? "修改"
                : change.op === "add"
                  ? "新增"
                  : "移除"}
              ：
              {plan.cards.find((card) => card.item_id === change.item_id)
                ?.name ?? "已移除项目"}{" "}
              <span className="tabular">
                {change.before
                  ? date(
                      change.before.start,
                      plan.cards.find((c) => c.item_id === change.item_id)
                        ?.city,
                    )
                  : "无"}{" "}
                →{" "}
                {change.after
                  ? date(
                      change.after.start,
                      plan.cards.find((c) => c.item_id === change.item_id)
                        ?.city,
                    )
                  : "无"}
              </span>
            </p>
          ))}
        </details>
      )}
      <div className="mt-6 space-y-6">
        {days.map(({ day, items, cities, stays, transfer }, dayIndex) => (
          <section
            key={`${day}-${dayIndex}`}
            aria-label={`第${dayIndex + 1}天`}
          >
            <h3 className="mb-4 text-xl font-semibold">
              第 {dayIndex + 1} 天{" "}
              <span className="ml-2 text-sm text-text-muted">
                {day === "时间待定" ? day : day.slice(5)}
              </span>
            </h3>
            {!!cities.length && (
              <p className="mb-2 font-semibold">{cities.join(" → ")}</p>
            )}
            {transfer && (
              <p className="mb-3 text-sm text-text-muted">
                转场建议（未查询车次与票价）：当天预留转场时间，具体路线与耗时需另行确认。
              </p>
            )}
            <div className="ml-2 border-l border-border pl-5">
              {daySections(items).map((section, sectionIndex) => (
                <section key={sectionIndex} className="relative mb-4">
                  <span
                    className="absolute -left-[26px] top-2 size-3 rounded-full bg-primary"
                    aria-hidden="true"
                  />
                  <h4 className="mb-2 text-base font-semibold">
                    {section.label}
                  </h4>
                  <div className="rounded-xl border border-border bg-bg">
                    {section.items.map(({ item, index }) => (
                      <article
                        key={item.item_id}
                        className="flex scroll-mt-4 items-start gap-3 border-b border-border p-4 last:border-0"
                        id={`${checkPrefix}-item-${index}`}
                        tabIndex={-1}
                      >
                        <span className="flex size-6 shrink-0 items-center justify-center rounded-full bg-bg-subtle text-sm text-text-muted">
                          {index + 1}
                        </span>
                        <div className="min-w-0 flex-1">
                          <h3 className="text-base font-semibold">
                            {sourceHref(item.source_ref ?? "") ? (
                              <a
                                href={sourceHref(item.source_ref ?? "")}
                                target="_blank"
                                rel="noopener noreferrer"
                              >
                                {item.name}
                              </a>
                            ) : (
                              item.name
                            )}
                          </h3>
                          <p className="tabular">
                            {date(item.start, item.city)} —{" "}
                            {date(item.end, item.city)}
                          </p>
                          {item.inbound_route && (
                            <p className="small">
                              {inboundRouteText(item.inbound_route)}
                              {item.inbound_route.data_mode === "synthetic" &&
                                " 模拟路线。"}
                              {item.inbound_route.data_mode === "fixture" &&
                                " 本地路段表估算。"}
                              {item.inbound_route.source_ref?.startsWith(
                                "https://",
                              ) && (
                                <a
                                  href={sourceHref(
                                    item.inbound_route.source_ref,
                                  )}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                >
                                  路线来源
                                </a>
                              )}
                            </p>
                          )}
                          {item.data_mode === "synthetic" && (
                            <p className="warning small">
                              {sourceLabel(item.data_mode)}
                            </p>
                          )}
                          {plan.needs_refresh.includes(
                            item.place_evidence_id,
                          ) && (
                            <p className="warning small">
                              此景点参考信息需更新，使用前请重新查询。
                            </p>
                          )}
                          {item.route_evidence_id &&
                            plan.needs_refresh.includes(
                              item.route_evidence_id,
                            ) && (
                              <p className="warning small">
                                到此景点的路线信息需更新，使用前请重新查询。
                              </p>
                            )}
                          {item.note && cleanNote(item.note) && (
                            <p className="muted small">
                              {cleanNote(item.note)}
                            </p>
                          )}
                        </div>
                        {lock && (
                          <Button
                            variant="outline"
                            disabled={
                              disabled || (Boolean(plan.draft_id) && stale)
                            }
                            onClick={() => void lock(item.item_id)}
                            aria-label={`${item.locked ? "解锁" : "锁定"}第${index + 1}项`}
                          >
                            {item.locked ? "已锁定" : "锁定"}
                          </Button>
                        )}
                      </article>
                    ))}
                  </div>
                </section>
              ))}
              {stays.map((stay) => (
                <section className="relative" key={stay.hotel_evidence_id}>
                  <span
                    className="absolute -left-[26px] top-2 size-3 rounded-full bg-primary"
                    aria-hidden="true"
                  />
                  <h4 className="mb-2 text-base font-semibold">住宿</h4>
                  <p className="rounded-xl border border-border bg-bg p-4 text-sm">
                    {stay.hotel?.hotel_name ?? "住宿报价资料待更新"}
                  </p>
                </section>
              ))}
            </div>
          </section>
        ))}
      </div>
      {plan.hotel && (
        <details>
          <summary>
            住宿报价{hotelQuoteNeedsRefresh(plan, now) ? " · 需更新" : ""}
          </summary>
          {hotelQuoteNeedsRefresh(plan, now) && (
            <p className="warning small">
              此住宿报价需更新，价格与可订状态请重新查询。
            </p>
          )}
          <Hotel card={plan.hotel} />
        </details>
      )}
      {plan.hotel_stays?.map((stay) => (
        <details key={stay.hotel_evidence_id}>
          <summary>
            住宿报价 · {stay.check_in}—{stay.check_out}
          </summary>
          {!stay.hotel ||
          plan.needs_refresh.includes(stay.hotel_evidence_id) ||
          now >= Date.parse(stay.hotel.expires_at) ? (
            <p className="warning small">
              此住宿报价需更新，价格与可订状态请重新查询。
            </p>
          ) : null}
          {stay.hotel && <Hotel card={stay.hotel} />}
        </details>
      ))}
      {plan.draft_id && confirm && (
        <div className="confirm-bar">
          <Button
            className="primary"
            disabled={disabled || blocked || plan.status === "confirmed"}
            onClick={() => void confirm()}
          >
            确认保存此版本
          </Button>
        </div>
      )}
    </section>
  );
}
