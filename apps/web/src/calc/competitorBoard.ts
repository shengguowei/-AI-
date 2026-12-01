/**
 * 竞品看板的横轴口径：**补的是日期刻度，不是价格**。
 *
 * `comp_daily` 里没有观测的那天根本不写行（CA-13 §6.1）。看板仍要连续刻度，
 * 否则 11-03 与 11-08 两个点会被直接连成一条线，读成"这五天价格没动"。
 * 这里生成的 `null` 交给 ECharts 的 `connectNulls: false` 断线——刻度连续，
 * 但没有凭空造出价格。曲线上的数值只用于绘图，不参与任何金额计算。
 */

export type BoardPoint = {
  day: string;
  price_p50: string;
  price_min: string;
  price_max: string;
  review_count_eod: number | null;
  review_delta: number | null;
  rating_eod: number | null;
  currency: string;
  evidence_id: string;
};

export type BoardSeries = {
  target_id: string;
  target_code: string;
  marketplace: string;
  currency: string;
  points: BoardPoint[];
};

/** 生成 [start, end] 的逐日刻度（含两端）。用 UTC 推进，避开本地时区夏令时跳日。 */
export function fillAxis(start: string | null, end: string | null): string[] {
  if (!start || !end) return [];
  const cursor = new Date(`${start}T00:00:00Z`);
  const last = new Date(`${end}T00:00:00Z`);
  if (Number.isNaN(cursor.getTime()) || Number.isNaN(last.getTime()) || cursor > last) return [];
  const days: string[] = [];
  while (cursor <= last) {
    days.push(cursor.toISOString().slice(0, 10));
    cursor.setUTCDate(cursor.getUTCDate() + 1);
  }
  // 兜底：窗口给错时不要一次渲染几万根柱子把浏览器拖死
  return days.slice(0, 366);
}

/** 把稀疏的点对齐到完整刻度。缺的一天是 `null`，绝不拿相邻值插值。 */
export function alignPoints<T>(
  axis: string[],
  points: T[],
  dayOf: (point: T) => string,
  valueOf: (point: T) => number | null,
): (number | null)[] {
  const byDay = new Map<string, number | null>();
  for (const point of points) byDay.set(dayOf(point), valueOf(point));
  return axis.map((day) => (byDay.has(day) ? (byDay.get(day) ?? null) : null));
}

/** USD 与 EUR 画在同一张图上等于把两个量纲相加，按币种分组各画一张。 */
export function groupByCurrency(series: BoardSeries[]): Record<string, BoardSeries[]> {
  const groups: Record<string, BoardSeries[]> = {};
  for (const item of series) {
    const key = item.currency || "UNKNOWN";
    (groups[key] ||= []).push(item);
  }
  return groups;
}

export const numberOrNull = (value: string | number | null | undefined): number | null => {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
};
