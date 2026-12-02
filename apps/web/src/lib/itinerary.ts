/** Display-only destination calendar/period grouping; never sorts or changes plan evidence. */
import type { Plan } from "./api";

function formats(timeZone: string) {
  return {
    day: new Intl.DateTimeFormat("en-CA", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }),
    hour: new Intl.DateTimeFormat("en-US", {
      timeZone,
      hour: "2-digit",
      hourCycle: "h23",
    }),
    time: new Intl.DateTimeFormat("zh-CN", {
      timeZone,
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    }),
  };
}
const tokyo = formats("Asia/Tokyo");
const shanghai = formats("Asia/Shanghai");
const localFormats = (city?: string | null) =>
  ["上海", "上海市", "shanghai"].includes(city?.trim().toLowerCase() ?? "")
    ? shanghai
    : tokyo;

const parsed = (value: string) => {
  const match =
    /^(\d{4}-\d{2}-\d{2})T(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/.exec(
      value,
    );
  if (!match) return undefined;
  const calendar = new Date(`${match[1]}T00:00:00Z`);
  if (
    Number.isNaN(calendar.getTime()) ||
    !calendar.toISOString().startsWith(match[1])
  )
    return undefined;
  const time = new Date(value);
  return Number.isNaN(time.getTime()) ? undefined : time;
};
export const itineraryDay = (value: string, city?: string | null) => {
  const time = parsed(value);
  return time ? localFormats(city).day.format(time) : undefined;
};
export const itineraryTime = (value: string, city?: string | null) => {
  const time = parsed(value);
  return time ? localFormats(city).time.format(time) : "时间待定";
};
const cityKey = (city: string) => {
  const key = city.replace(/\s/g, "").toLowerCase().replace(/市$/, "");
  const aliases: Record<string, string> = {
    kyoto: "京都",
    osaka: "大阪",
    kobe: "神戸",
    神户: "神戸",
    tokyo: "東京",
    东京: "東京",
    nara: "奈良",
    sapporo: "札幌",
    hakone: "箱根",
    okinawa: "沖縄",
    冲绳: "沖縄",
    naha: "那覇",
    那霸: "那覇",
  };
  return aliases[key] ?? key;
};

export function cleanNote(note: string): string {
  return note.replace(
    /\s*[（(]模型(?:概述|撰写)[，,、]\s*非来源核实[）)]\s*$/u,
    "",
  );
}

export function planDays<
  T extends { start: string; city?: string | null },
>(plan: {
  cards: T[];
  hotel?: Plan["hotel"];
  hotel_evidence_id?: string | null;
  hotel_stays?: Plan["hotel_stays"];
}) {
  const days: {
    day: string;
    items: { item: T; index: number }[];
    cities: string[];
    stays: Plan["hotel_stays"];
    transfer: boolean;
  }[] = [];
  plan.cards.forEach((item, index) => {
    const day = itineraryDay(item.start, item.city) ?? "时间待定";
    const last = days.at(-1);
    if (last?.day === day) last.items.push({ item, index });
    else
      days.push({
        day,
        items: [{ item, index }],
        cities: [],
        stays: [],
        transfer: false,
      });
  });
  let stays = plan.hotel_stays ?? [];
  if (!stays.length && plan.hotel) {
    const { start_date, end_date } = plan.hotel.stay;
    if (typeof start_date === "string" && typeof end_date === "string")
      stays = [
        {
          check_in: start_date,
          check_out: end_date,
          hotel_evidence_id: plan.hotel_evidence_id ?? plan.hotel.evidence_id,
          hotel: plan.hotel,
        },
      ];
  }
  const firstCheckIn = stays.reduce(
    (first, stay) => (stay.check_in < first ? stay.check_in : first),
    stays[0]?.check_in ?? "",
  );
  days.forEach((day, index) => {
    for (const { item } of day.items) {
      if (
        item.city &&
        !day.cities.some((city) => cityKey(city) === cityKey(item.city!))
      )
        day.cities.push(item.city);
    }
    day.stays = stays.filter(
      (stay) => stay.check_in <= day.day && day.day < stay.check_out,
    );
    const previousCities = days[index - 1]?.cities ?? [];
    day.transfer =
      !!plan.hotel_stays?.length &&
      (day.cities.length > 1 ||
        (previousCities.length > 0 &&
          day.cities.some(
            (city) =>
              !previousCities.some(
                (previous) => cityKey(previous) === cityKey(city),
              ),
          )) ||
        stays.some(
          (stay) => stay.check_in === day.day && stay.check_in > firstCheckIn,
        ));
  });
  return days;
}
export function daySections<T extends { start: string; city?: string | null }>(
  items: { item: T; index: number }[],
) {
  const sections: { label: string; items: typeof items }[] = [];
  for (const entry of items) {
    const time = parsed(entry.item.start);
    const label = !time
      ? "时间待定"
      : Number(localFormats(entry.item.city).hour.format(time)) < 17
        ? "白天"
        : "晚上";
    const last = sections.at(-1);
    if (last?.label === label) last.items.push(entry);
    else sections.push({ label, items: [entry] });
  }
  return sections;
}

export function inboundRouteText(
  leg: NonNullable<Plan["cards"][number]["inbound_route"]>,
): string {
  const origin = `从${leg.from_name}出发`;
  if (leg.minutes == null || leg.margin_minutes == null || !leg.transport)
    return `${origin}，耗时和余量待核实。`;
  const mode = { walk: "步行", transit: "公共交通", taxi: "出租车" }[
    leg.transport
  ];
  const margin =
    leg.margin_minutes < 0
      ? `预计迟到 ${-leg.margin_minutes} 分钟`
      : `到下一项开始前余 ${leg.margin_minutes} 分钟`;
  return `${origin}，${mode}约 ${leg.minutes} 分钟，${margin}。`;
}
