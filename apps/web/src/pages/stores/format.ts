/**
 * 店铺域共用的显示规则。
 *
 * 抽出来是因为列表与详情要显示**同一件事的同一个说法**：列表写「还有 1 小时」、
 * 详情写「至 2026-11-28 06:43」，运营会以为这是两个不同的时间。
 */

export const TOKEN_TEXT: Record<string, string> = {
  none: "未绑定",
  valid: "有效",
  expiring: "即将到期",
  expired: "已过期",
  no_expiry: "无期限",
};

export const TOKEN_TONE: Record<string, string> = {
  valid: "green",
  expiring: "gold",
  expired: "red",
};

export const SOURCE_TEXT: Record<string, string> = {
  none: "无同步",
  sandbox: "仿真同步",
  live: "平台同步",
};

export const AUTH_STATUS_COLOR: Record<string, string> = {
  authorized: "green",
  pending: "gold",
  expired: "red",
  revoked: "red",
  error: "volcano",
  manual: "default",
};

export function shortTime(value: string | null): string {
  if (!value) return "—";
  return value.replace("T", " ").slice(0, 16);
}

/**
 * 令牌还有多久。**显示相对时间，不显示绝对日期。**
 *
 * 令牌有效期由平台按真实时间签发，而这个系统的其它时间都是业务时钟（可以时间旅行
 * 到上个月演示）。把绝对日期放在页面上，会出现"同步时间是 10-04、令牌到期是 11-28"
 * 这种看起来自相矛盾的组合。相对时间用浏览器墙钟算，两边口径一致，
 * 而且"还有 59 分钟"本来也比"至 2026-11-28 06:43"更容易看懂。
 */
export function tokenLeft(value: string | null): string {
  if (!value) return "平台未给期限";
  const diff = new Date(value).getTime() - Date.now();
  if (Number.isNaN(diff)) return "—";
  if (diff <= 0) return "已过期";
  const minutes = Math.max(1, Math.round(diff / 60000));
  if (minutes < 60) return `还有 ${minutes} 分钟`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `还有 ${hours} 小时`;
  return `还有 ${Math.round(hours / 24)} 天`;
}

/** 同步节奏的文案。间隔是分钟数，页面不要自己算"6 小时"——算错一次就变成"360 小时"。 */
export function intervalText(minutes: number): string {
  if (!minutes || minutes <= 0) return "未设置";
  if (minutes < 60) return `每 ${minutes} 分钟`;
  const hours = minutes / 60;
  if (Number.isInteger(hours)) {
    if (hours < 24) return `每 ${hours} 小时`;
    const days = hours / 24;
    return Number.isInteger(days) ? `每 ${days} 天` : `每 ${hours} 小时`;
  }
  return `每 ${minutes} 分钟`;
}

/** 同步的触发方式。`schedule` 是二期加的：定时巡检与人点的同步必须能分开看。 */
export const TRIGGER_TEXT: Record<string, string> = {
  manual: "手动",
  after_auth: "授权后",
  // 后端写的是 `scheduled`（`core/stores/schedule.py` 的 TRIGGER 常量），
  // 不是 `schedule`：写成 `schedule` 时查不到，表格里会直接显示英文原文。
  scheduled: "定时巡检",
};

/** 来源等级（与后端 `normalize.SOURCE_RANK` 同一套词）。页面只用于贴标签。 */
export const DATA_SOURCE_TEXT: Record<string, string> = {
  seed: "种子基线",
  sandbox: "仿真写入",
  api: "平台接口",
  manual: "人工录入",
  import: "导入",
};
