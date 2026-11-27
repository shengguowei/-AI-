/**
 * 精确十进制：给金额用的最小单位整数运算。
 *
 * 为什么不用 Number：
 *   后端金额一律 Decimal，序列化成 4 位小数的字符串（`core/money.py` 的 `money()`）。
 *   前端一旦 `Number("123.4500")` 再累加，就变成了二进制浮点：
 *
 *     0.1 + 0.2                     = 0.30000000000000004
 *     1000 条 0.01 累加              = 9.999999999999831（不是 10）
 *
 *   后者在"按店铺汇总营收""账龄合计"这类地方会直接显示成 9.99，
 *   而后端同一份数据算出 10.00。差一分钱在财务域就是"两边对不上"，
 *   复核的人会去查一整天。
 *
 * 做法：把 4 位小数放大成 BigInt（最小单位 1e-4），加减在整数域做，展示时再缩放。
 *   用 BigInt 而不是 number，是因为 number 只精确到 2^53，金额到了万亿级会静默丢精度。
 */

/** 后端的量子：`core/money.py` 的 `Q4`。 */
export const SCALE = 4;

const UNIT = 10n ** BigInt(SCALE);

export type AmountInput = string | number | null | undefined;

const DECIMAL_RE = /^([+-]?)(\d*)(?:\.(\d*))?$/;

/**
 * 解析成最小单位整数（1e-4）。
 *
 * 接受 `"123.45"`、`"123.4500"`、`123.45`、`null`（按 0 处理）。
 * 超出 4 位的小数按四舍五入截断——后端本来就是 4 位，多出来的位只可能来自
 * 前端自己算的中间值，截断比保留更接近后端口径。
 *
 * 科学计数法（`1e-7`）一律按 0 处理：金额里出现它说明上游有 bug，
 * 宁可显示 0 也不要显示一个"看起来对但其实错位"的数。
 */
export function parseMinor(value: AmountInput): bigint {
  if (value === null || value === undefined || value === "") return 0n;
  const text = String(value).trim();
  const matched = DECIMAL_RE.exec(text);
  if (!matched) return 0n;

  const [, sign, intPart, fracPart = ""] = matched;
  const negative = sign === "-";
  const intDigits = intPart === "" ? "0" : intPart;
  // 先补齐到 4 位再截断，`"1.5"` 与 `"1.5000"` 走同一条路
  const offset = fracPart.padEnd(SCALE, "0");
  const kept = offset.slice(0, SCALE);
  const overflow = offset.slice(SCALE);

  let minor = BigInt(intDigits + kept);
  // 第 5 位 >= 5 就进位，与后端 ROUND_HALF_UP 一致（负数也远离零）
  if (overflow !== "" && overflow.charCodeAt(0) >= 53) minor += 1n;
  return negative ? -minor : minor;
}

/** 最小单位整数还原成十进制字符串（不四舍五入，位数对齐到 `digits`）。 */
export function minorToString(minor: bigint, digits = 2): string {
  const safeDigits = Math.max(0, Math.min(digits, SCALE));
  const negative = minor < 0n;
  const abs = negative ? -minor : minor;

  // 先按目标位数做 ROUND_HALF_UP：从 1e-4 缩到 1e-digits
  const step = 10n ** BigInt(SCALE - safeDigits);
  const quotient = abs / step;
  const remainder = abs % step;
  const rounded = remainder * 2n >= step ? quotient + 1n : quotient;

  const divisor = 10n ** BigInt(safeDigits);
  const intPart = (rounded / divisor).toString();
  const fracPart = safeDigits > 0 ? (rounded % divisor).toString().padStart(safeDigits, "0") : "";
  const body = safeDigits > 0 ? `${intPart}.${fracPart}` : intPart;
  return negative && rounded !== 0n ? `-${body}` : body;
}

/** 千分位。`1234.5` → `"1,234.50"`。 */
export function groupThousands(value: string): string {
  const negative = value.startsWith("-");
  const body = negative ? value.slice(1) : value;
  const [intPart, fracPart] = body.split(".");
  const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const text = fracPart === undefined ? grouped : `${grouped}.${fracPart}`;
  return negative ? `-${text}` : text;
}

/**
 * 精确求和，返回定点字符串。
 *
 * 传 `digits` 控制展示位数，求和本身始终按 4 位小数的整数域进行——
 * 也就是说"先精确相加、最后只舍入一次"，与后端的 `sum(...)` 再 `q2` 同序。
 */
export function sumAmounts(values: readonly AmountInput[], digits = 2): string {
  let total = 0n;
  for (const value of values) total += parseMinor(value);
  return minorToString(total, digits);
}

/**
 * 累加成 number，仅用于喂给图表这类必须吃 number 的地方。
 *
 * 注意：这是整条链路里唯一会退回浮点的出口。展示金额请用 `sumAmounts`，
 * 别用它——图表刻度上差 1e-12 没人看得出，账上差 1e-2 会有人来问。
 */
export function sumAmountsAsNumber(values: readonly AmountInput[]): number {
  return Number(sumAmounts(values, SCALE));
}

export type MoneyLike = { amount: string | number; currency: string };

/**
 * 多币种分组求和：各币种分开累加，不擅自折算。
 *
 * 折算要汇率，汇率有日期口径——那是后端 `MoneyBlock` 的职责。
 * 前端在这里只回答"每种币各是多少"，混币相加是账务上最典型的错。
 */
export function sumByCurrency(items: readonly MoneyLike[], digits = 2): Record<string, string> {
  const buckets = new Map<string, bigint>();
  for (const item of items) {
    const code = item.currency || "UNKNOWN";
    buckets.set(code, (buckets.get(code) ?? 0n) + parseMinor(item.amount));
  }
  const out: Record<string, string> = {};
  for (const [code, minor] of buckets) out[code] = minorToString(minor, digits);
  return out;
}

/** 占比：分母为 0 时返回 null，由调用方决定显示「—」还是 0。 */
export function share(part: AmountInput, total: AmountInput): number | null {
  const denominator = parseMinor(total);
  if (denominator === 0n) return null;
  return Number(parseMinor(part)) / Number(denominator);
}
