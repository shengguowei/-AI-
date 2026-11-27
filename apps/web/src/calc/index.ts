/**
 * 前端计算口径的唯一入口。
 *
 * 页面不要再自己 `Number(x)` 之后相加，也不要直接 `.toFixed(2)`：
 * 前者在汇总时丢精度，后者在 .005 这类值上和后端 ROUND_HALF_UP 不一致。
 * 两个都是"平时看不出、对账时才发现"的类型。
 */

export {
  SCALE,
  parseMinor,
  minorToString,
  groupThousands,
  sumAmounts,
  sumAmountsAsNumber,
  sumByCurrency,
  share,
} from "./decimal";
export type { AmountInput, MoneyLike } from "./decimal";

export {
  formatDecimal,
  fmtAmount,
  fmtAmountExact,
  fmtInt,
  fmtPct,
  pctParts,
  totalOf,
  toMinor,
} from "./format";
