import { Card, Empty, Tag, Tooltip, Typography } from "antd";
// 只注册用到的图表与组件：全量 import 会把 echarts 打成 1MB，
// 这里按需注册后约 300KB。新增图表类型时记得同步注册。
import * as echarts from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TitleComponent,
  TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { ComposeOption } from "echarts/core";
import type { BarSeriesOption, LineSeriesOption } from "echarts/charts";
import type {
  GridComponentOption,
  LegendComponentOption,
  MarkLineComponentOption,
  TitleComponentOption,
  TooltipComponentOption,
} from "echarts/components";
import { useEffect, useRef } from "react";

echarts.use([
  BarChart,
  LineChart,
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TitleComponent,
  TooltipComponent,
  CanvasRenderer,
]);

type ChartOption = ComposeOption<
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
  hint?: string;
  tone?: "normal" | "warn" | "danger";
}) {
  const color = props.tone === "danger" ? "#cf1322" : props.tone === "warn" ? "#d46b08" : "#1f1f1f";
  return (
    <Card size="small" className="kpi-card" styles={{ body: { padding: "14px 16px" } }}>
      <Text type="secondary" style={{ fontSize: 12 }}>
        {props.title}
      </Text>
      <div style={{ color, fontSize: 24, fontWeight: 600, lineHeight: 1.4, marginTop: 2 }}>
        {props.value}
        {props.suffix ? <span style={{ fontSize: 13, marginLeft: 4, color: "#8c8c8c" }}>{props.suffix}</span> : null}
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

export function EChart({ option, height = 260, ariaLabel }: { option: ChartOption; height?: number; ariaLabel?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);

  useEffect(() => {
    if (!ref.current) return;
    if (!chartRef.current) {
      chartRef.current = echarts.init(ref.current);
    }
    chartRef.current.setOption(option, true);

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
  }, [option]);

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
