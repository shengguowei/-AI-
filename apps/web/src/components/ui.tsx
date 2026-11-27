import { Card, Empty, Tag, Tooltip, Typography, theme } from "antd";
// echarts 只做**类型**引入：运行时那 500KB 等真正要画图时再下载。
// 按需注册仍然保留（只注册用到的图表与组件），只是注册动作挪进了 loadECharts()。
// 新增图表类型时记得在 loadECharts 的 use([...]) 里同步登记，否则运行时图表空白。
import type { ComposeOption } from "echarts/core";
import type { BarSeriesOption, LineSeriesOption } from "echarts/charts";
import type {
  GridComponentOption,
  LegendComponentOption,
  MarkLineComponentOption,
  TitleComponentOption,
  TooltipComponentOption,
} from "echarts/components";
import type { ECharts } from "echarts/core";
import { useEffect, useMemo, useRef, useState } from "react";
import { useAppearance } from "../theme";
import type { EChartsCore } from "./echarts-ready";

/**
 * echarts 的懒加载入口。
 *
 * 之前是模块级 `import * as echarts from "echarts/core"` + 顶层 `echarts.use(...)`：
 * 结果只要哪个页面从 ui.tsx 拿了 KpiCard，浏览器就得先下 500KB 图表库——
 * 而 62 个页面里真正画图的不到 10 个。
 *
 * 现在指向 `./echarts-ready`（静态按需注册，tree-shake 正常的那份），
 * Promise 缓存住：同时挂载 6 张图也只触发一轮网络请求。
 */
let echartsPromise: Promise<{ default: EChartsCore }> | null = null;

function loadECharts(): Promise<{ default: EChartsCore }> {
  if (!echartsPromise) echartsPromise = import("./echarts-ready");
  return echartsPromise;
}

export type ChartOption = ComposeOption<
  | BarSeriesOption
  | LineSeriesOption
  | GridComponentOption
  | LegendComponentOption
  | MarkLineComponentOption
  | TitleComponentOption
  | TooltipComponentOption
>;

const { Text } = Typography;

export function KpiCard(props: {
  title: string;
  value: React.ReactNode;
  suffix?: string;
  /** 允许传节点：环比涨跌这类要在脚注里带颜色的，拼字符串就丢了语义 */
  hint?: React.ReactNode;
  tone?: "normal" | "warn" | "danger";
}) {
  // 颜色必须走 token：深色主题下 #1f1f1f 会和背景糊成一片，
  // 表现就是"KPI 有数字但看不见"。
  const { token } = theme.useToken();
  const color = props.tone === "danger" ? token.colorError : props.tone === "warn" ? token.colorWarning : token.colorText;
  return (
    <Card size="small" className="kpi-card" styles={{ body: { padding: "14px 16px" } }}>
      <Text type="secondary" style={{ fontSize: 12 }}>
        {props.title}
      </Text>
      <div style={{ color, fontSize: 24, fontWeight: 600, lineHeight: 1.4, marginTop: 2 }}>
        {props.value}
        {props.suffix ? (
          <span style={{ fontSize: 13, marginLeft: 4, color: token.colorTextTertiary }}>{props.suffix}</span>
        ) : null}
      </div>
      {props.hint ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {props.hint}
        </Text>
      ) : null}
    </Card>
  );
}

export function LevelTag({ level }: { level: string }) {
  const map: Record<string, { color: string; text: string }> = {
    red: { color: "red", text: "断货风险" },
    yellow: { color: "orange", text: "需关注" },
    green: { color: "green", text: "正常" },
  };
  const item = map[level] || { color: "default", text: level };
  return <Tag color={item.color}>{item.text}</Tag>;
}

export function JsonBlock({ value, maxHeight = 260 }: { value: unknown; maxHeight?: number }) {
  if (value === undefined || value === null) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="无" />;
  return (
    <pre className="json-block" style={{ maxHeight }}>
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

/** 深色主题下把图表里的浅色常量换掉。
 *
 *  图表的颜色是各页面在 option 里写死的（轴线 #e8e8e8、辅助线 #f0f0f0、
 *  轴文字 #8c8c8c），深色底上这三样分别变成"刺眼白线"和"看不清的灰字"。
 *  逐个页面改 option 意味着 20 多处维护两份颜色，所以统一在渲染前做一次
 *  字符串到字符串的替换：只认这几个语义色，别的颜色一律不动。
 */
const DARK_RECOLOR: Record<string, string> = {
  "#e8e8e8": "#1e3050",
  "#f0f0f0": "#1b2a44",
  "#f0f2f5": "#15263f",
  "#fafbfd": "#101f36",
  "#8c8c8c": "#8ba6c9",
  "#595959": "#a8c2e2",
  "#1f1f1f": "#dbe8f8",
};

function recolor<T>(node: T): T {
  if (typeof node === "string") return (DARK_RECOLOR[node.toLowerCase()] ?? node) as T;
  if (Array.isArray(node)) return node.map((item) => recolor(item)) as T;
  if (node && typeof node === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(node as Record<string, unknown>)) out[key] = recolor(value);
    return out as T;
  }
  return node;
}

function darkenOption(option: ChartOption): ChartOption {
  const next = recolor(option) as ChartOption & { tooltip?: Record<string, unknown> };
  if (next.tooltip) {
    const tip = next.tooltip as Record<string, unknown>;
    next.tooltip = {
      backgroundColor: "rgba(13,24,41,0.96)",
      borderColor: "rgba(76,141,255,0.35)",
      ...tip,
      textStyle: { color: "#dbe8f8", ...(tip.textStyle as object | undefined) },
    };
  }
  return next;
}

export function EChart({ option, height = 260, ariaLabel }: { option: ChartOption; height?: number; ariaLabel?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const chartRef = useRef<ECharts | null>(null);
  const { theme } = useAppearance();
  const dark = theme === "tech-dark";
  // 引擎到位前只渲染一个等高的空 div：先把位置和高度占住，
  // 图表出现时不会把下面的内容顶下去。
  const [engine, setEngine] = useState<EChartsCore | null>(null);

  useEffect(() => {
    let alive = true;
    loadECharts().then((mod) => {
      if (alive) setEngine(mod.default);
    });
    return () => {
      alive = false;
    };
  }, []);

  // 深色只在渲染前换一次颜色，不重建实例：看板的 option 每 5 秒刷新，
  // 每次 dispose 再 init 会闪一下，盯盘时很刺眼。
  const themed = useMemo(() => (dark ? darkenOption(option) : option), [option, dark]);

  useEffect(() => {
    if (!engine || !ref.current) return;
    if (!chartRef.current) {
      chartRef.current = engine.init(ref.current);
    }
    chartRef.current.setOption(themed, true);

    // 只监听 window.resize 不够：侧边栏折叠、卡片换列时窗口尺寸没变，
    // 但容器宽度变了，图表会停在旧宽度上留一片空白。
    const observer = new ResizeObserver(() => chartRef.current?.resize());
    observer.observe(ref.current);
    const onResize = () => chartRef.current?.resize();
    window.addEventListener("resize", onResize);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", onResize);
    };
  }, [themed, engine]);

  // 卸载必须 dispose：不销毁的话 echarts 实例和它的 canvas 会一直挂在
  // 已经脱离文档的节点上，切页十几轮之后内存就上去了。
  useEffect(
    () => () => {
      chartRef.current?.dispose();
      chartRef.current = null;
    },
    [],
  );

  return <div ref={ref} role="img" aria-label={ariaLabel} style={{ width: "100%", height }} />;
}

export function DegradedTag({ degraded }: { degraded?: boolean }) {
  if (!degraded) return <Tag color="green">LLM 在线</Tag>;
  return (
    <Tooltip title="未配置模型或调用失败：结论由规则模板生成，数值与方案不受影响">
      <Tag color="gold">降级运行</Tag>
    </Tooltip>
  );
}

export function MoneyText({ value }: { value?: string | null }) {
  if (value === undefined || value === null) return <Text type="secondary">—</Text>;
  return <span>{Number(value).toLocaleString("en-US", { maximumFractionDigits: 2 })}</span>;
}
