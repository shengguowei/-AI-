/**
 * echarts 的按需注册入口（异步 chunk）。
 *
 * 为什么单独放一个文件，而不是在 `ui.tsx` 里 `import("echarts/charts")`：
 *   动态 import 拿到的是整个模块命名空间，Rollup 无法证明"你只用 BarChart / LineChart"，
 *   于是把 charts 包里的所有图表类型都打进来——实测从 519KB 涨到 1014KB，
 *   比不拆还慢。
 *
 * 这个文件用的是**静态命名导入**：打包器能看见只有 BarChart / LineChart 被引用，
 * 其余图表类型全部摇掉。对外只暴露一个 `import()` 入口，所以它天然是独立 chunk，
 * 只有真正画图的页面才会下载。
 *
 * 新增图表类型时在这里补两处：`import` 与 `use([...])`。
 */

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

export type EChartsCore = typeof echarts;
export default echarts;
