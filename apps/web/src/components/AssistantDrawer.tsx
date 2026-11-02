import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Button, Drawer, Input, Space, Spin, Table, Tag, Typography } from "antd";
import { ClearOutlined, RobotOutlined, SendOutlined, UserOutlined } from "@ant-design/icons";
import { api } from "../api/client";

const { Text, Paragraph } = Typography;

type AskTable = { columns: { key: string; label: string }[]; rows: Record<string, string>[] };

export type AskAnswer = {
  kind: "data" | "guide" | "navigate" | "unknown" | "forbidden" | "page_help";
  intent?: string;
  title?: string;
  guide_key?: string | null;
  page?: string;
  answer: string;
  facts: { label: string; value: string }[];
  table: AskTable | null;
  citations: { table: string; pk: string; label: string }[];
  actions: { page: string; label: string; permission: string }[];
  suggestions?: string[];
  steps?: string[];
};

type Turn =
  | { role: "user"; text: string }
  | { role: "assistant"; data: AskAnswer; question: string };

const GREETING =
  "我是这个系统里的助手。可以直接问我数字（库存金额、断货 SKU、待审批），也可以问流程（怎么下单、质检走哪几关）。每条答案都会标出依据表，点得进去核对。";

/**
 * 全局 AI 助手抽屉。
 *
 * 这不是接一个大模型聊天框，而是**把系统里已经算好的东西用一句话取出来**：
 * 数字全部来自后端确定性计算，模型只负责把口语问题归类到意图上（规则先命中，
 * 命不中才让模型选），所以助手说的数字和页面上看到的永远一致。
 *
 * UI 上刻意保留三样东西，缺一样就会变成"看起来很智能但不能信"：
 * 1. **依据**：每条数据答案下面列出来源表与主键；
 * 2. **可执行动作**：答完直接给「打开补货页」这类按钮，不让用户自己找；
 * 3. **能力边界**：没权限就明说缺哪个权限点，不知道就给能问的清单。
 */
export default function AssistantDrawer({
  open,
  onClose,
  onNavigate,
  onOpenPageHelp,
  currentPage,
  canAccess,
}: {
  open: boolean;
  onClose: () => void;
  onNavigate: (key: string) => void;
  onOpenPageHelp: (key: string) => void;
  currentPage: string;
  /** 页面权限判定。后端给的 action 也带 permission，这里再挡一层，避免点了 403 */
  canAccess: (page: string) => boolean;
}) {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [asking, setAsking] = useState(false);
  const [suggestions, setSuggestions] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const bodyRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    api
      .get<{ items: { question: string }[] }>("/assistant/suggestions")
      .then((res) => setSuggestions(res.data.items.map((item) => item.question).slice(0, 6)))
      .catch(() => setSuggestions([]));
  }, [open]);

  useEffect(() => {
    // 新消息进来滚到底：用户提问后看不到自己的问题会以为没发出去
    if (bodyRef.current) bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, [turns, asking]);

  const ask = useCallback(
    (question: string) => {
      const text = question.trim();
      if (!text || asking) return;
      setError(null);
      setInput("");
      setTurns((prev) => [...prev, { role: "user", text }]);
      setAsking(true);
      api
        .post<AskAnswer>("/assistant/ask", { question: text, page: currentPage })
        .then((res) => setTurns((prev) => [...prev, { role: "assistant", data: res.data, question: text }]))
        .catch((err) => setError(err?.message || "助手暂时不可用"))
        .finally(() => setAsking(false));
    },
    [asking, currentPage],
  );

  const renderAnswer = (data: AskAnswer, question: string) => {
    const actions = (data.actions || []).filter((action) => canAccess(action.page));
    const common = (
      <Space direction="vertical" size={10} style={{ width: "100%" }}>
        <Paragraph style={{ margin: 0, fontSize: 13.5, lineHeight: 1.85, whiteSpace: "pre-wrap" }}>{data.answer}</Paragraph>

        {data.facts?.length ? (
          <div className="assistant-facts">
            {data.facts.map((fact) => (
              <div key={fact.label} className="assistant-fact">
                <Text type="secondary" style={{ fontSize: 11 }}>
                  {fact.label}
                </Text>
                <Text strong style={{ fontSize: 13 }}>
                  {fact.value}
                </Text>
              </div>
            ))}
          </div>
        ) : null}

        {data.steps?.length ? (
          <ol className="assistant-steps">
            {data.steps.map((step, index) => (
              <li key={index}>{step}</li>
            ))}
          </ol>
        ) : null}

        {data.table && data.table.rows.length ? (
          <Table
            size="small"
            bordered
            pagination={false}
            scroll={{ x: "max-content" }}
            rowKey={(_, index) => String(index)}
            dataSource={data.table.rows}
            columns={data.table.columns.map((column) => ({
              title: column.label,
              dataIndex: column.key,
              key: column.key,
              ellipsis: true,
            }))}
          />
        ) : null}

        {data.citations?.length ? (
          <div className="assistant-citations">
            <Text type="secondary" style={{ fontSize: 11 }}>
              依据：
            </Text>
            {data.citations.map((cite) => (
              <Tag key={`${cite.table}-${cite.pk}`} bordered={false} className="assistant-cite">
                <Text code style={{ fontSize: 10 }}>
                  {cite.table}
                </Text>
                <span style={{ marginLeft: 4, fontSize: 11 }}>{cite.label}</span>
              </Tag>
            ))}
          </div>
        ) : null}

        {actions.length ? (
          <Space size={6} wrap>
            {actions.map((action) => (
              <Button
                key={action.page}
                size="small"
                type="primary"
                ghost
                onClick={() => {
                  onNavigate(action.page);
                  onClose();
                }}
              >
                {action.label}
              </Button>
            ))}
          </Space>
        ) : null}

        {data.kind === "page_help" && data.page ? (
          <Button
            size="small"
            onClick={() => {
              onOpenPageHelp(data.page || currentPage);
            }}
          >
            打开本页使用说明
          </Button>
        ) : null}

        {data.suggestions?.length ? (
          <div className="assistant-followup">
            <Text type="secondary" style={{ fontSize: 11 }}>
              还可以问：
            </Text>
            <Space size={6} wrap style={{ marginTop: 6 }}>
              {data.suggestions.map((item) => (
                <Tag key={item} className="assistant-chip" onClick={() => ask(item)}>
                  {item}
                </Tag>
              ))}
            </Space>
          </div>
        ) : null}

        <Text type="secondary" style={{ fontSize: 10 }}>
          问题原文：{question}
        </Text>
      </Space>
    );

    if (data.kind === "forbidden") {
      return <Alert type="warning" showIcon message="这个问题的数据不在你的权限范围内" description={common} />;
    }
    if (data.kind === "unknown") {
      return <Alert type="info" showIcon message="这个问题我没法从系统数据里回答" description={common} />;
    }
    return common;
  };

  return (
    <Drawer
      title={
        <Space size={8}>
          <RobotOutlined style={{ color: "#1f5fbf" }} />
          <span>AI 助手</span>
          <Tag bordered={false} color="blue">
            带依据
          </Tag>
        </Space>
      }
      placement="right"
      width={480}
      open={open}
      onClose={onClose}
      extra={
        turns.length ? (
          <Button size="small" type="text" icon={<ClearOutlined />} onClick={() => setTurns([])}>
            清空
          </Button>
        ) : null
      }
      styles={{ body: { display: "flex", flexDirection: "column", padding: 0 } }}
    >
      <div className="assistant-body" ref={bodyRef}>
        <div className="assistant-msg assistant-msg-bot">
          <div className="assistant-avatar">
            <RobotOutlined />
          </div>
          <div className="assistant-bubble">
            <Paragraph style={{ margin: 0, fontSize: 13.5, lineHeight: 1.85 }}>{GREETING}</Paragraph>
            <Text type="secondary" style={{ fontSize: 11 }}>
              助手和页面用同一套权限：看不到的模块，问也答不了，但会告诉你缺哪个权限。
            </Text>
          </div>
        </div>

        {turns.map((turn, index) =>
          turn.role === "user" ? (
            <div key={index} className="assistant-msg assistant-msg-user">
              <div className="assistant-bubble assistant-bubble-user">
                <Text style={{ color: "#fff", fontSize: 13.5 }}>{turn.text}</Text>
              </div>
              <div className="assistant-avatar assistant-avatar-user">
                <UserOutlined />
              </div>
            </div>
          ) : (
            <div key={index} className="assistant-msg assistant-msg-bot">
              <div className="assistant-avatar">
                <RobotOutlined />
              </div>
              <div className="assistant-bubble assistant-bubble-wide">{renderAnswer(turn.data, turn.question)}</div>
            </div>
          ),
        )}

        {asking ? (
          <div className="assistant-msg assistant-msg-bot">
            <div className="assistant-avatar">
              <RobotOutlined />
            </div>
            <div className="assistant-bubble">
              <Space size={8}>
                <Spin size="small" />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  正在按你的权限取数…
                </Text>
              </Space>
            </div>
          </div>
        ) : null}

        {error ? <Alert type="error" showIcon message={error} style={{ margin: "8px 0" }} /> : null}
      </div>

      {suggestions.length ? (
        <div className="assistant-suggest">
          <Text type="secondary" style={{ fontSize: 11 }}>
            试试这些（按你的权限筛过）
          </Text>
          <Space size={6} wrap style={{ marginTop: 6 }}>
            {suggestions.slice(0, 4).map((item) => (
              <Tag key={item} className="assistant-chip" onClick={() => ask(item)}>
                {item}
              </Tag>
            ))}
          </Space>
        </div>
      ) : null}

      <div className="assistant-input">
        <Input.TextArea
          value={input}
          autoSize={{ minRows: 1, maxRows: 4 }}
          placeholder="问点什么，例如「现在有哪些 SKU 有断货风险」"
          onChange={(event) => setInput(event.target.value)}
          onPressEnter={(event) => {
            if (!event.shiftKey) {
              event.preventDefault();
              ask(input);
            }
          }}
        />
        <Button type="primary" icon={<SendOutlined />} loading={asking} onClick={() => ask(input)} aria-label="发送" />
      </div>
    </Drawer>
  );
}
