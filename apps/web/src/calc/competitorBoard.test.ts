/**
 * 看板横轴回归：每条用例对应一种「画错了也不会报错」的情形。
 *
 * 最关键的是缺口——库里没写行，前端却要连续刻度。补刻度可以，补价格不行：
 * 插值出来的曲线看起来更完整，但它描述的是不存在的观测。
 */

import { describe, expect, it } from "vitest";
import { alignPoints, fillAxis, groupByCurrency, numberOrNull } from "./competitorBoard";
import type { BoardSeries } from "./competitorBoard";

const point = (day: string, price: string) => ({ day, price });

describe("fillAxis：补的是刻度不是价格", () => {
  it("30 天窗口给 30 个刻度，含两端", () => {
    const axis = fillAxis("2026-11-01", "2026-11-30");
    expect(axis).toHaveLength(30);
    expect(axis[0]).toBe("2026-11-01");
    expect(axis[29]).toBe("2026-11-30");
  });

  it("跨月不跳日、不重复", () => {
    const axis = fillAxis("2026-11-29", "2026-12-02");
    expect(axis).toEqual(["2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"]);
  });

  it("窗口为空或倒置时返回空数组，不渲染出一张歪图", () => {
    expect(fillAxis(null, null)).toEqual([]);
    expect(fillAxis("2026-12-02", "2026-11-29")).toEqual([]);
    expect(fillAxis("bad", "2026-11-29")).toEqual([]);
  });
});

describe("alignPoints：缺口保持 null", () => {
  it("前后都有值时，中间缺失的日子仍然是 null（不许插值）", () => {
    const axis = fillAxis("2026-11-01", "2026-11-05");
    const values = alignPoints(
      axis,
      [point("2026-11-01", "29.99"), point("2026-11-05", "27.99")],
      (p) => p.day,
      (p) => numberOrNull(p.price),
    );
    expect(values).toEqual([29.99, null, null, null, 27.99]);
  });

  it("负的评论增量原样保留，不被夹成 0", () => {
    const axis = fillAxis("2026-11-01", "2026-11-03");
    const values = alignPoints(
      axis,
      [
        { day: "2026-11-01", review_delta: null },
        { day: "2026-11-02", review_delta: -100 },
      ],
      (p) => p.day,
      (p) => p.review_delta,
    );
    expect(values).toEqual([null, -100, null]);
  });

  it("一条点都没有时整条线都是 null", () => {
    expect(alignPoints(["2026-11-01"], [], (p: { day: string }) => p.day, () => null)).toEqual([null]);
  });
});

describe("groupByCurrency：不同量纲不画在一起", () => {
  it("USD / EUR 分成两组", () => {
    const series = [
      { currency: "USD", target_code: "A" },
      { currency: "EUR", target_code: "B" },
      { currency: "USD", target_code: "C" },
    ] as BoardSeries[];
    const groups = groupByCurrency(series);
    expect(Object.keys(groups).sort()).toEqual(["EUR", "USD"]);
    expect(groups.USD).toHaveLength(2);
  });

  it("空数组给空对象", () => {
    expect(groupByCurrency([])).toEqual({});
  });
});

describe("numberOrNull：价格字符串只用于绘图", () => {
  it("坏值转成 null 而不是 NaN（NaN 会让整条线消失）", () => {
    expect(numberOrNull("29.99")).toBe(29.99);
    expect(numberOrNull("")).toBeNull();
    expect(numberOrNull(null)).toBeNull();
    expect(numberOrNull("not-a-number")).toBeNull();
  });
});
