/**
 * 口径回归测试。
 *
 * 每条用例对应一个**真实会发生**的错误，不是凑覆盖率：
 * 这些数字全部来自后端 `core/money.py` 的口径（Decimal + 4 位小数 + ROUND_HALF_UP），
 * 前端一旦退回 `Number` 或 `toFixed`，这里必须红。
 *
 * 跑法：`cd apps/web && npm run test`
 */

import { describe, expect, it } from "vitest";
import {
  fmtAmount,
  fmtAmountExact,
  fmtInt,
  fmtPct,
  formatDecimal,
  groupThousands,
  minorToString,
  parseMinor,
  share,
  sumAmounts,
  sumAmountsAsNumber,
  sumByCurrency,
  totalOf,
} from "./index";

describe("精确求和：浮点累加的反例", () => {
  it("1000 条 0.01 加起来必须是 10.00，不是 9.999999999999831", () => {
    const values = Array.from({ length: 1000 }, () => "0.01");
    // 先证明这个坑是真的：直接 Number 累加确实会错
    const naive = values.reduce((sum, v) => sum + Number(v), 0);
    expect(naive).not.toBe(10);

    expect(sumAmounts(values)).toBe("10.00");
  });

  it("0.1 + 0.2 是 0.30", () => {
    expect(sumAmounts(["0.1", "0.2"])).toBe("0.30");
  });

  it("后端 4 位小数的字符串能直接累加，不受末尾 0 影响", () => {
    expect(sumAmounts(["123.4500", "0.0001"])).toBe("123.45");
    expect(sumAmounts(["123.4500", "0.0050"])).toBe("123.46");
  });

  it("零散分位累加不丢分（20 笔 0.1 元 + 1 笔 0.07）", () => {
    const values = [...Array.from({ length: 20 }, () => "0.1000"), "0.0700"];
    expect(sumAmounts(values)).toBe("2.07");
  });

  it("超过 2^53 的金额仍然精确（number 到这里已经丢位）", () => {
    // 90071992547409.91 × 10000 已超出 Number.MAX_SAFE_INTEGER
    expect(sumAmounts(["90071992547409.91", "0.09"])).toBe("90071992547410.00");
    expect(Number.isSafeInteger(9007199254740991)).toBe(true);
  });

  it("负数求和：借贷相抵为零时不留 -0.00", () => {
    expect(sumAmounts(["100.50", "-100.50"])).toBe("0.00");
  });
});

describe("四舍五入：与后端 ROUND_HALF_UP 对齐", () => {
  it("1.005 保留 2 位是 1.01（toFixed 会给出 1.00）", () => {
    expect((1.005).toFixed(2)).toBe("1.00"); // 记录这个坑
    expect(formatDecimal("1.005", 2)).toBe("1.01");
    expect(fmtAmount(1.005)).toBe("1.01");
  });

  it("0.615 保留 2 位是 0.62（toFixed 会给出 0.61）", () => {
    expect((0.615).toFixed(2)).toBe("0.61");
    expect(fmtAmount(0.615)).toBe("0.62");
  });

  it("负数远离零：-1.005 保留 2 位是 -1.01", () => {
    expect(fmtAmount("-1.005")).toBe("-1.01");
  });

  it("刚好进位到整数位：9.999 保留 2 位是 10.00", () => {
    expect(formatDecimal("9.999", 2)).toBe("10.00");
  });

  it("连续进位：99.995 保留 2 位是 100.00", () => {
    expect(formatDecimal("99.995", 2)).toBe("100.00");
  });
});

describe("展示格式", () => {
  it("千分位作用于整数部分，不影响小数", () => {
    expect(groupThousands("1234567.89")).toBe("1,234,567.89");
    expect(groupThousands("-1234.50")).toBe("-1,234.50");
    expect(groupThousands("999.00")).toBe("999.00");
  });

  it("空值显示 —，不显示 0（「没有数据」和「金额为零」是两件事）", () => {
    expect(fmtAmount(null)).toBe("—");
    expect(fmtAmount(undefined)).toBe("—");
    expect(fmtAmount("")).toBe("—");
    expect(fmtAmount(0)).toBe("0.00");
  });

  it("非法输入不抛异常、不显示 NaN", () => {
    expect(fmtAmount("abc")).toBe("—");
    expect(fmtAmount("1e-7")).toBe("—");
    expect(fmtInt(Number.NaN)).toBe("—");
  });

  it("整数格式化：四舍五入到个位并加千分位", () => {
    expect(fmtInt(1234.5)).toBe("1,235");
    expect(fmtInt("1234.4")).toBe("1,234");
  });

  it("核对用 4 位小数，与后端 money() 一致", () => {
    expect(fmtAmountExact("123.4567")).toBe("123.4567");
    expect(fmtAmountExact("123.45")).toBe("123.4500");
  });
});

describe("百分比", () => {
  it("比率换算成百分比，默认 1 位", () => {
    expect(fmtPct(0.0456)).toBe("4.6%");
    expect(fmtPct(0.0456, 2)).toBe("4.56%");
    expect(fmtPct(1)).toBe("100.0%");
  });

  it("分母为 0 显示 —，不显示 0%", () => {
    expect(fmtPct(null)).toBe("—");
    expect(fmtPct(Number.NaN)).toBe("—");
  });

  it("非常小的比率不会被抹成 0.0%", () => {
    expect(fmtPct(0.0005, 2)).toBe("0.05%");
  });
});

describe("多币种：绝不混币相加", () => {
  it("按币种分组累加，各币种互不影响", () => {
    const rows = [
      { amount: "100.10", currency: "USD" },
      { amount: "50.20", currency: "USD" },
      { amount: "700.00", currency: "CNY" },
      { amount: "0.07", currency: "USD" },
    ];
    expect(sumByCurrency(rows)).toEqual({ USD: "150.37", CNY: "700.00" });
  });

  it("缺币种时归到 UNKNOWN，而不是并进某个真实币种", () => {
    const rows = [{ amount: "1.00", currency: "" }];
    expect(sumByCurrency(rows)).toEqual({ UNKNOWN: "1.00" });
  });
});

describe("占比与边界", () => {
  it("占比按精确值算，分母为 0 返回 null", () => {
    expect(share("25", "100")).toBe(0.25);
    expect(share("1", "0")).toBeNull();
  });

  it("最小单位取舍：4 位之后按半入处理，与后端 q4 一致", () => {
    expect(parseMinor("0.00005")).toBe(1n); // 第五位 5 进位
    expect(parseMinor("0.00004")).toBe(0n);
    expect(parseMinor(null)).toBe(0n);
    expect(parseMinor("1e-7")).toBe(0n); // 科学计数法不猜
  });

  it("minorToString 不会输出 -0.00", () => {
    expect(minorToString(-0n, 2)).toBe("0.00");
    expect(minorToString(0n, 2)).toBe("0.00");
  });

  it("totalOf 与 sumAmounts 同义，供表格合计行使用", () => {
    expect(totalOf(["1.10", "2.20"])).toBe("3.30");
  });

  it("图表出口退回 number，但整数域已算完", () => {
    expect(sumAmountsAsNumber(["0.1", "0.2"])).toBeCloseTo(0.3, 10);
  });
});
