import { Component, type ErrorInfo, type ReactNode } from "react";
import { Alert, Button, Card, Space, Typography } from "antd";

const { Paragraph, Text } = Typography;

type Props = {
  /** 出问题时显示在标题里的位置，例如「P2 补货与断货」 */
  scope?: string;
  children: ReactNode;
};

type State = {
  error: Error | null;
  info: ErrorInfo | null;
  traceId: string | null;
};

/**
 * 渲染期异常兜底。
 *
 * 触发场景不是「后端报错」——后端报错由请求层转成 ApiError，页面自己处理。
 * 这里接的是**渲染期抛异常**：接口少返一个字段，页面 `row.pay` 上取属性，
 * React 整棵树直接卸载 → 用户看到纯白屏、控制台才有一行红字。
 * 演示现场遇到一次就够致命，所以每个页面外面套一层，侧边栏和顶栏保持可用。
 */
export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, info: null, traceId: null };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // 把最后一次请求的 trace_id 带出来：白屏时用户唯一的抓手
    let traceId: string | null = null;
    try {
      traceId = localStorage.getItem("wh.last_trace");
    } catch {
      traceId = null;
    }
    this.setState({ info, traceId });
    // 留一份到控制台，便于截图上报
    console.error("[ErrorBoundary]", this.props.scope, error, info.componentStack);
  }

  private reset = () => {
    this.setState({ error: null, info: null, traceId: null });
  };

  private copy = async () => {
    const { error, info, traceId } = this.state;
    const report = [
      `位置：${this.props.scope || "未知"}`,
      `错误：${error?.name}: ${error?.message}`,
      `trace_id：${traceId || "无"}`,
      `时间：${new Date().toISOString()}`,
      `页面：${window.location.href}`,
      "",
      "组件栈：",
      info?.componentStack || "无",
      "",
      "调用栈：",
      error?.stack || "无",
    ].join("\n");
    try {
      await navigator.clipboard.writeText(report);
    } catch {
      // 非 https / 无剪贴板权限时退化成控制台输出
      console.warn(report);
    }
  };

  render() {
    const { error, traceId } = this.state;
    if (!error) return this.props.children;

    return (
      <Card size="small" style={{ margin: 16 }}>
        <Alert
          type="error"
          showIcon
          message={`${this.props.scope || "页面"}渲染出错，已拦截，其它页面仍可正常使用`}
          description={
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              <Paragraph style={{ margin: 0 }}>
                通常是某条数据缺字段导致的。点「重试」重新挂载本页；若仍失败，请把下方报告发给开发。
              </Paragraph>
              <Text code style={{ fontSize: 12 }}>
                {error.name}: {error.message}
              </Text>
              {traceId ? (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  最近一次请求 trace_id：<Text code>{traceId}</Text>
                </Text>
              ) : null}
              <Space wrap>
                <Button type="primary" size="small" onClick={this.reset}>
                  重试
                </Button>
                <Button size="small" onClick={this.copy}>
                  复制错误报告
                </Button>
                <Button size="small" onClick={() => window.location.reload()}>
                  重新加载页面
                </Button>
              </Space>
            </Space>
          }
        />
      </Card>
    );
  }
}
