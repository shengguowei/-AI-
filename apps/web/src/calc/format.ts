/**
 * 金额与百分比的**展示**格式化。
 *
 * 只有一个原则：不要在展示层用 `toFixed`。
 *
 *   (1.005).toFixed(2)  // "1.00"，不是 "1.01"——1.005 在二进制里是 1.00499999...
 *   (0.615).toFixed(2)  // "0.61"，同理
 *
 * 后端 `q2()` 用 Decimal 的 ROUND_HALF_UP，同一份数据到前端变成另一个数，
 * 就成了"系统显示 1.00、导出报表 1.01"。财务域最忌讳这个。
 *
 * 这里改成字符串移位 + 整数进位，输入取 `String(number)`（JS 的最短往返表示，
 * 是精确的十进制近似），全程不碰二进制浮点。
 */

import { groupThousands, parseMinor, SCALE, sumAmounts as sumExact } from "./decimal";

const DECIMAL_RE = /^([+-]?)(\d*)(?:\.(\d*))?$/;

/**
 * 十进制字符串 → 指定位数、ROUND_HALF_UP、带千分位。
 *
 * 返回 `null` 表示输入不是合法数字，由调用方决定显示「—」还是别的。
 */
export function formatDecimal(text: string, digits = 2): string | null {
  const matched = DECIMAL_RE.exec(text.trim());
  if (!matched) return null;
  const [, sign, rawInt, rawFrac = ""] = matched;
  if (rawInt === "" && rawFrac === "") return null;

  const intPart = rawInt === "" ? "0" : rawInt;
  const padded = rawFrac.padEnd(digits, "0");
  const kept = padded.slice(0, digits);
  const nextDigit = rawFrac.length > digits ? rawFrac.charCodeAt(digits) - 48 : 0;

  // 整数域进位：把 "整数位 + 保留的小数位" 当成一个整数加 1，天然处理连续进位
  const divisor = 10n ** BigInt(digits);
  let combined = BigInt(intPart + kept);
  if (nextDigit >= 5) combined += 1n;

  const outInt = (combined / divisor).toString();
  const outFrac = digits > 0 ? (combined % divisor).toString().padStart(digits, "0") : "";
  const body = digits > 0 ? `${outInt}.${outFrac}` : outInt;
  const negative = sign === "-" && combined !== 0n;
  return negative ? `-${body}` : body;
}

/** 金额展示：默认 2 位，与后端 `q2` 对齐；空值显示 `—`。 */
export function fmtAmount(value: string | number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || value === "") return "—";
  const text = typeof value === "number" ? String(value) : value;
  const formatted = formatDecimal(text, digits);
  return formatted === null ? "—" : groupThousands(formatted);
}

/** 金额展示，保留后端给的 4 位（核对时用，页面上一般用 2 位）。 */
export function fmtAmountExact(value: string | number | null | undefined): string {
  return fmtAmount(value, SCALE);
}

/** 整数展示：四舍五入到个位，不显示小数。 */
export function fmtInt(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const text = typeof value === "number" ? String(value) : value;
  const formatted = formatDecimal(text, 0);
  return formatted === null ? "—" : groupThousands(formatted);
}

/**
 * 百分比展示。
 *
 * 入参是**比率**（0.0456 表示 4.56%），与后端一致——后端算的是比率，
 * 只在序列化时乘 100，所以前端也乘 100 而不是要求后端改口径。
 * 分母为 0 时调用方传 null，这里显示「—」，不显示 0%（0% 是"确实没有"，
 * 「—」是"算不出来"，两者在复盘时含义完全不同）。
 */
export function fmtPct(ratio: number | null | undefined, digits = 1): string {
  if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) return "—";
  const formatted = formatDecimal(String(ratio * 100), digits);
  return formatted === null ? "—" : `${formatted}%`;
}

/** 同一个比率，拆成数值与单位，给需要分别上色的地方（如环比涨跌）。 */
export function pctParts(ratio: number | null | undefined, digits = 1): { text: string; sign: number } {
  if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) return { text: "—", sign: 0 };
  return { text: fmtPct(ratio, digits), sign: Math.sign(ratio) };
}

/** 汇总：等价于后端 `sum(d(x) for x in rows)` 后 `q2`。 */
export function totalOf(values: readonly (string | number | null | undefined)[], digits = 2): string {
  return groupThousands(sumExact(values, digits));
}

/** 单值精确解析，供需要参与二次运算的地方使用（避免中途退回 float）。 */
export function toMinor(value: string | number | null | undefined): bigint {
  return parseMinor(value);
}
