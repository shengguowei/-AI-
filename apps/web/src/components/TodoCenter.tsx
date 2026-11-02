import { useCallback, useEffect, useState } from "react";
import { Badge, Button, Empty, Popover, Space, Spin, Tag, Typography } from "antd";
import { BellOutlined, ReloadOutlined, RightOutlined } from "@ant-design/icons";
import { api } from "../api/client";

const { Text } = Typography;

type TodoItem = {
  key: string;
  title: string;
  count: number;
  page: string;
  permission: string;
  severity: "info" | "warn" | "danger";
  detail: string;
  items: { label: string; page: string }[];
};

type TodoData = { total: number; danger: number; items: TodoItem[] };

const SEVERITY_COLOR: Record<TodoItem["severity"], string> = {
  danger: "#cf1322",
  warn: "#d46b08",
  info: "#1f5fbf",
};

/**
 * 顶部待办中心。
 *
 * 领星那类 ERP 的铃铛不是"消息列表"，而是**跨模块的今天要处理什么**：
 * 待审批、在检未放行、库存风险、差异、退货、工单。这个系统里这些数字原本
 * 分散在六个页面，用户得挨个点开才知道今天忙不忙。
 *
 * 一条硬约束：**只统计当前账号有权限的模块**。角标上的数字也是一种信息泄露——
 * 客服看到"12 张待审批"就知道公司审批积压，这不该是他知道的。
 */
export default function TodoCenter({ onNavigate }: { onNavigate: (key: string) => void }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<TodoData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    api
      .get<TodoData>("/assistant/todos")
      .then((res) => {
        setData(res.data);
        setError(null);
      })
      .catch((err) => setError(err?.message || "待办加载失败"))
      .finally(() => setLoading(false));
  }, []);

  // 打开时才拉：角标数字要求"打开就是新的"，但没必要在每次切页都请求一次
  useEffect(() => {
    if (open) load();
  }, [open, load]);

  const total = data?.total ?? 0;
  const danger = data?.danger ?? 0;

  const content = (
    <div className="todo-panel">
      <div className="todo-panel-head">
        <Space size={8}>
          <Text strong>待办</Text>
          {data ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              共 {data.total} 项
            </Text>
          ) : null}
        </Space>
        <Button size="small" type="text" icon={<ReloadOutlined />} onClick={load} loading={loading}>
          刷新
        </Button>
      </div>

      {loading && !data ? (
        <div style={{ padding: "28px 0", textAlign: "center" }}>
          <Spin />
        </div>
      ) : error ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={error} style={{ padding: "20px 0" }} />
      ) : !data || data.items.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前没有待办" style={{ padding: "20px 0" }} />
      ) : (
        <div className="todo-list">
          {data.items.map((item) => (
            <div
              key={item.key}
              className="todo-row"
              onClick={() => {
                onNavigate(item.page);
                setOpen(false);
              }}
            >
              <div className="todo-row-main">
                <div className="todo-row-title">
                  <span className="todo-dot" style={{ background: SEVERITY_COLOR[item.severity] }} />
                  <Text strong={item.severity !== "info"}>{item.title}</Text>
                  <Tag bordered={false} color={item.severity === "danger" ? "red" : item.severity === "warn" ? "orange" : "default"}>
                    {item.count}
                  </Tag>
                </div>
                {item.detail ? (
                  <Text type="secondary" className="todo-row-detail">
                    {item.detail}
                  </Text>
                ) : null}
                {item.items.length ? (
                  <div className="todo-row-items">
                    {item.items.slice(0, 2).map((sub) => (
                      <span key={sub.label} className="todo-sub">
                        {sub.label}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>
              <RightOutlined style={{ color: "#bfbfbf", fontSize: 11 }} />
            </div>
          ))}
        </div>
      )}

      <div className="todo-panel-foot">
        <Text type="secondary" style={{ fontSize: 11 }}>
          只统计你有权限的模块 · 数字与各业务页的「待处理」一致
        </Text>
      </div>
    </div>
  );

  return (
    <Popover
      content={content}
      trigger="click"
      placement="bottomRight"
      open={open}
      onOpenChange={setOpen}
      arrow={false}
      styles={{ body: { padding: 0, width: 360 } }}
    >
      <Button type="text" size="small" className="topbar-icon-btn" data-tour="todo" aria-label="待办">
        <Badge count={total} size="small" offset={[2, -2]} color={danger > 0 ? "#cf1322" : "#1f5fbf"}>
          <BellOutlined style={{ fontSize: 16 }} />
        </Badge>
      </Button>
    </Popover>
  );
}
