import { Alert, Card, Col, Row, Space, Tag, Tooltip, Typography } from "antd";
import type { ReactNode } from "react";
import { api } from "../../api/client";
import { ErrorState, LoadingState } from "../../components/StateViews";
import { useAsync } from "../../hooks/useAsync";

const { Text } = Typography;

/**
 * 财务域页面共用的显示约定。
 *
 * 三个约定写在这里而不是各页各写一遍：
 * 1. **金额永远带币种**。系统里同时有 USD 和 CNY，一个不带币种的数字在财务域
 *    等于没有意义——12,480 到底是人民币还是美元，差 7 倍。
 * 2. **多币种合计必须显示折算口径**。看到"合计 6,293"却不知道是按哪天的汇率折的，
 *    复核时只能重算一遍。
 * 3. **状态用中文标签 + 颜色**，不直接显示 `pending` 这类枚举值。
 *
 * 格式化实现已下沉到 `src/calc`：原来这里的 `toFixed(2)` 在 1.005 这类值上
 * 会给出 1.00，而后端 `q2()` 给的是 1.01，同一份数据在两个地方显示不同的数。
 * 这里保留同名函数转出去，40 多个财务页面的调用一处都不用改。
 */

import { fmtAmount, fmtInt as fmtIntExact, fmtPct, totalOf } from "../../calc";

export type Money = { amount: string; currency: string };

export type MoneyBlock = {
  by_currency: Record<string, string>;
  usd_total: string;
  unconverted: Record<string, string>;
  fx_date: string | null;
  unconverted_note: string | null;
};

/**
 * 金额展示。
 *
 * `null` 按 0 显示——这是本函数原有的语义（财务表格里的空格子读作 0 比读作
 * 「无数据」更符合习惯），保留它以免改变现有页面的观感。
 * 需要区分"没有数据"的地方请直接用 `calc` 的 `fmtAmount`。
 */
export function fmt(value?: string | number | null, digits = 2): string {
  if (value === null || value === undefined) return fmtAmount(0, digits);
  return fmtAmount(value, digits);
}

export function fmtInt(value?: string | number | null): string {
  if (value === null || value === undefined) return fmtIntExact(0);
  return fmtIntExact(value);
}

/** 精确合计，替代 `rows.reduce((s, r) => s + Number(r.amount), 0)`。 */
export function fmtTotal(values: readonly (string | number | null | undefined)[], digits = 2): string {
  return totalOf(values, digits);
}


/** 单币种金额。 */
export function MoneyText({ value }: { value?: Money | null }) {
  if (!value) return <Text type="secondary">—</Text>;
  return (
    <span className="mono">
      {fmt(value.amount)}
      <Text type="secondary" style={{ fontSize: 11, marginLeft: 4 }}>
        {value.currency}
      </Text>
    </span>
  );
}

/** 比率 → 百分比。实现走 `calc`，避免 `(0.0456 * 100).toFixed(1)` 的浮点尾巴。 */
export function pct(value?: number | null, digits = 1): string {
  return fmtPct(value, digits);
}

/**
 * 多币种金额块。
 *
 * 只有一种币时不显示"折美元合计"——单币种再折一次只会让人怀疑是不是有别的币。
 * 多币种时主行是美元合计，副行是各币种原值，两者都能看见，谁也不会被藏起来。
 */
export function MoneyBlockView({ block, size = 20 }: { block?: MoneyBlock | null; size?: number }) {
  if (!block) return <Text type="secondary">—</Text>;
  const codes = Object.keys(block.by_currency || {});
  if (codes.length === 0) {
    return <Text type="secondary">0.00</Text>;
  }
  if (codes.length === 1) {
    const code = codes[0];
    return (
      <Tooltip title={block.fx_date ? `汇率日期 ${block.fx_date}` : undefined}>
        <span style={{ fontSize: size, fontWeight: 600, lineHeight: 1.4 }}>
          {fmt(block.by_currency[code])}
          <Text type="secondary" style={{ fontSize: 12, marginLeft: 4 }}>
            {code}
          </Text>
        </span>
      </Tooltip>
    );
  }
  return (
    <div>
      <div style={{ fontSize: size, fontWeight: 600, lineHeight: 1.4 }}>
        {fmt(block.usd_total)}
        <Text type="secondary" style={{ fontSize: 12, marginLeft: 4 }}>
          USD 合计
        </Text>
      </div>
      <Text type="secondary" style={{ fontSize: 11 }}>
        {codes.map((code) => `${code} ${fmt(block.by_currency[code])}`).join(" · ")}
        {block.fx_date ? ` · 汇率 ${block.fx_date}` : ""}
      </Text>
      {block.unconverted_note ? (
        <div>
          <Text type="danger" style={{ fontSize: 11 }}>
            {block.unconverted_note}
          </Text>
        </div>
      ) : null}
    </div>
  );
}

/** 状态标签。没有映射时原样显示，绝不吞掉未知状态。 */
export function StatusTag({ value, map }: { value: string; map: Record<string, { label: string; color: string }> }) {
  const item = map[value];
  if (!item) return <Tag bordered={false}>{value}</Tag>;
  return (
    <Tag bordered={false} color={item.color}>
      {item.label}
    </Tag>
  );
}

export function SectionTitle({ title, hint, extra }: { title: string; hint?: string; extra?: ReactNode }) {
  return (
    <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between", marginBottom: 8 }}>
      <Space size={8} align="baseline">
        <Text strong>{title}</Text>
        {hint ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {hint}
          </Text>
        ) : null}
      </Space>
      {extra}
    </div>
  );
}

/** 页面级三态：加载 / 出错 / 内容。每页都用同一个，避免各页各写一套骨架。 */
export function FinPage({
  loading,
  error,
  reload,
  tip,
  children,
}: {
  loading: boolean;
  error: unknown;
  reload: () => void;
  tip?: string;
  children: ReactNode;
}) {
  if (loading) return <LoadingState tip={tip || "正在取财务单据…"} />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  return <div>{children}</div>;
}

/** 口径说明条。财务页最怕"数字没有说法"，所以每个页面底部都有一条。 */
export function BasisNote({ children }: { children: ReactNode }) {
  return (
    <Alert
      type="info"
      showIcon={false}
      className="basis-note"
      style={{ marginTop: 12, background: "rgba(31,95,191,0.04)", border: "none" }}
      message={
        <Text type="secondary" style={{ fontSize: 12 }}>
          {children}
        </Text>
      }
    />
  );
}

/** 取数：统一解包 envelope 的 data。 */
export function useFin<T>(path: string, deps: unknown[] = []) {
  return useAsync<T>(() => api.get<T>(path).then((res) => res.data), deps);
}

export function KpiGrid({ children, cols = 4 }: { children: ReactNode; cols?: number }) {
  const span = 24 / cols;
  return (
    <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
      {Array.isArray(children)
        ? children.map((child, index) => (
            <Col key={index} xs={24} md={span}>
              {child}
            </Col>
          ))
        : children}
    </Row>
  );
}

export function TableCard({ children, extra }: { children: ReactNode; extra?: ReactNode }) {
  return (
    <Card size="small" extra={extra}>
      {children}
    </Card>
  );
}
