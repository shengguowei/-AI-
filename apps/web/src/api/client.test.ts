/**
 * 顶栏店铺切换器的注入白名单。
 *
 * 这组用例守的是一条很容易悄悄坏掉的承诺：**列在 `STORE_AWARE_PATHS` 里的路径
 * 一定生效，没列的一定不生效**。坏掉的症状不是报错，而是"切了店但那一页没变化"，
 * 用户没法分辨是没数据还是没接；而后端会静默忽略多余的 `store` 参数，
 * 所以只有请求层这一侧能守住。
 */

import { afterEach, describe, expect, it } from "vitest";
import { setActiveStoreCode, withStoreScope } from "./client";

describe("withStoreScope", () => {
  afterEach(() => setActiveStoreCode(null));

  it("在列出的 GET 路径上注入选中的店铺", () => {
    setActiveStoreCode("ST-0001");
    expect(withStoreScope("GET", "/catalog-ops/listings")).toBe(
      "/catalog-ops/listings?store=ST-0001",
    );
    expect(withStoreScope("GET", "/orders/channel?days=180")).toBe(
      "/orders/channel?days=180&store=ST-0001",
    );
  });

  it("精确匹配路径，前缀相似的子端点不注入", () => {
    setActiveStoreCode("ST-0001");
    const untouched = [
      "/catalog-ops/listings/L-1/status",
      "/catalog-ops/price-tasks/T-1/decide",
      "/orders/channel/ORD-1",
      "/fba/shipments/S-1/lines",
      "/finance/settlements/SET-1/confirm",
      "/finance/overview",
      "/stores",
    ];
    for (const path of untouched) {
      expect(withStoreScope("GET", path)).toBe(path);
    }
  });

  it("页面自己已经传了 store 时不覆盖", () => {
    setActiveStoreCode("ST-0001");
    expect(withStoreScope("GET", "/catalog-ops/listings?store=ST-0002")).toBe(
      "/catalog-ops/listings?store=ST-0002",
    );
    expect(withStoreScope("GET", "/catalog-ops/listings?status=live&store=ST-0002")).toBe(
      "/catalog-ops/listings?status=live&store=ST-0002",
    );
  });

  it("写请求一律不注入", () => {
    setActiveStoreCode("ST-0001");
    for (const method of ["POST", "PUT", "PATCH", "DELETE"]) {
      expect(withStoreScope(method, "/catalog-ops/listings")).toBe("/catalog-ops/listings");
    }
  });

  it("没选店铺时不注入", () => {
    expect(withStoreScope("GET", "/catalog-ops/listings")).toBe("/catalog-ops/listings");
  });

  it("店铺编号按 URL 规则转义", () => {
    setActiveStoreCode("ST 0001/&A");
    expect(withStoreScope("GET", "/catalog-ops/listings")).toBe(
      "/catalog-ops/listings?store=ST%200001%2F%26A",
    );
  });
});
