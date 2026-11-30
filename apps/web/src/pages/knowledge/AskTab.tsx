import { useState } from "react";
import { Alert, Button, Card, Col, Empty, Input, Row, Slider, Space, Switch, Tag, Tooltip, Typography, message } from "antd";
import { QuestionCircleOutlined, SendOutlined } from "@ant-design/icons";
import { fetchData, postData } from "../../api/client";
import { EmptyState } from "../../components/StateViews";
import { useAuth } from "../../auth/AuthProvider";
import type { KbCitation, KbQueryResult, KbMeta } from "./constants";

const { Text, Paragraph } = Typography;

/**
 * Tab 2 问答工作台：检索 + 可选生成。
 *
 * 回答区的四种状态一一对应 POST /knowledge/query 的真实返回（设计 §3.2），
 * 核心纪律是「UI 不替后端做语义决定」：
 *
 * - insufficient_context=true → **不渲染任何回答**。后端在零召回时根本不调 LLM，
 *   UI 若渲染"没有找到"以外的推测性文案，等于替模型编造；
 * - answer_model=null → 生成走了 NullLLM 回落，灰字标注"以上为系统回落文案"——
 *   降级必须可见，不能让回落文本冒充模型回答；
 * - 仅检索模式顶部说明怎么升级到生成模式，而不是让用户猜那个开关是干嘛的。
 */

const MAX_QUESTION = 2000; // 与后端 QueryRequest.question 约束一致

export default function AskTab({
  meta,
  onJumpToDoc,
}: {
  meta: KbMeta | null;
  onJumpToDoc: (docId: string, seq: number) => void;
}) {
  const { has } = useAuth();
  const canQuery = has("knowledge:query");
  const [question, setQuestion] = useState("");
  const [topK, setTopK] = useState(8);
  const [generate, setGenerate] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<KbQueryResult | null>(null);

  if (!canQuery) {
    return (
      <Empty
        description="当前账号无问答权限（knowledge:query）。如需提问请联系管理员开通。"
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        style={{ padding: "80px 0" }}
      />
    );
  }

  const ask = async () => {
    const q = question.trim();
    if (!q) {
      message.warning("请输入问题");
      return;
    }
    setBusy(true);
    try {
      const data = await postData<KbQueryResult>("/knowledge/query", { question: q, top_k: topK, generate });
      setResult(data);
    } catch (error) {
      message.error((error as Error).message || "查询失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Row gutter={[16, 16]}>
      <Col xs={24} lg={9}>
        <Card size="small" title="提问">
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Input.TextArea
              rows={5}
              maxLength={MAX_QUESTION}
              showCount
              value={question}
              onChange={(event) => setQuestion(event.target.value)}
              placeholder="例如：退货时限是多少天？FBA 入仓超期怎么处理？"
              disabled={busy}
              onPressEnter={(event) => {
                // Ctrl/Cmd+Enter 提问；裸回车留给多行问题
                if (event.ctrlKey || event.metaKey) ask();
              }}
            />
            <div>
              <Text style={{ fontSize: 12 }}>返回片段数：{topK}</Text>
              <Slider min={1} max={20} value={topK} onChange={setTopK} disabled={busy} />
            </div>
            <Space size={4} align="center">
              <Switch checked={generate} onChange={setGenerate} disabled={busy} />
              <Text style={{ fontSize: 12 }}>生成回答</Text>
              <Tooltip title="只检索更快且零成本；生成回答会调用 LLM">
                <QuestionCircleOutlined style={{ color: "rgba(0,0,0,0.45)", fontSize: 12 }} />
              </Tooltip>
            </Space>
            <Button type="primary" icon={<SendOutlined />} loading={busy} onClick={ask}>
              提问
            </Button>
          </Space>
        </Card>
      </Col>

      <Col xs={24} lg={15}>
        <Card size="small" title="回答">
          {result ? (
            <AnswerView result={result} generate={generate} onJumpToDoc={onJumpToDoc} />
          ) : (
            <EmptyState
              title="输入问题开始检索"
              hint="回答会附带引用（标题 / 所在章节 / 相似度），可点回原文位置。"
            />
          )}
        </Card>
      </Col>
    </Row>
  );
}

function AnswerView({
  result,
  generate,
  onJumpToDoc,
}: {
  result: KbQueryResult;
  generate: boolean;
  onJumpToDoc: (docId: string, seq: number) => void;
}) {
  // 状态一：依据不足。不渲染任何回答正文——空态只说事实与两条建议。
  if (result.insufficient_context) {
    return (
      <Empty
        description={
          <Space direction="vertical" size={4}>
            <Text>知识库中没有相似度达到阈值的相关片段</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              可以换一种问法，或先在「文档库」上传相关制度文档
            </Text>
          </Space>
        }
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        style={{ padding: "48px 0" }}
      />
    );
  }

  const degraded = result.generated && result.answer_model === "null";

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      {!generate ? (
        <Alert
          type="info"
          showIcon
          message="当前为仅检索模式"
          description={<Text style={{ fontSize: 12 }}>打开左侧「生成回答」可获得综合回答；引用列表不受影响。</Text>}
        />
      ) : null}

      {result.answer ? (
        <Card size="small" styles={{ body: { padding: "12px 16px" } }}>
          <Paragraph style={{ marginBottom: 8, whiteSpace: "pre-wrap" }}>{result.answer}</Paragraph>
          <Space size={8} wrap>
            {result.generated ? (
              degraded ? (
                <Alert
                  type="warning"
                  showIcon
                  message="生成服务未配置，以上为系统回落文案，请以引用片段为准"
                  style={{ width: "100%", marginBottom: 8 }}
                />
              ) : (
                <Tag color="blue">模型：{result.answer_model}</Tag>
              )
            ) : null}
            {result.truncated ? (
              <Tooltip title="片段按相似度排序，超出上下文预算的尾部片段未参与生成">
                <Tag color="orange">上下文超预算，已截断</Tag>
              </Tooltip>
            ) : null}
            <Text type="secondary" style={{ fontSize: 12 }}>
              耗时 {result.latency_ms} ms
            </Text>
          </Space>
        </Card>
      ) : null}

      <div>
        <Text strong style={{ display: "block", marginBottom: 8 }}>
          引用（{result.citations.length} 条，按相似度排序）
        </Text>
        <Space direction="vertical" size={8} style={{ width: "100%" }}>
          {result.citations.map((citation, index) => (
            <CitationItem key={citation.chunk_id} citation={citation} index={index} onJumpToDoc={onJumpToDoc} />
          ))}
        </Space>
      </div>
    </Space>
  );
}

function CitationItem({
  citation,
  index,
  onJumpToDoc,
}: {
  citation: KbCitation;
  index: number;
  onJumpToDoc: (docId: string, seq: number) => void;
}) {
  return (
    <Card size="small" styles={{ body: { padding: "8px 12px" } }}>
      <Row justify="space-between" align="middle">
        <Col flex="auto">
          <Space size={6} wrap>
            <Text strong>
              [{index + 1}] {citation.title}
            </Text>
            {citation.heading_path ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {citation.heading_path}
              </Text>
            ) : null}
          </Space>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              切块 #{citation.seq}
            </Text>
          </div>
        </Col>
        <Col>
          <Space size={10}>
            <Tooltip title="语义相似度得分（已按 RAG_MIN_SCORE 下限过滤）">
              <Text code style={{ fontSize: 12 }}>
                {citation.score.toFixed(3)}
              </Text>
            </Tooltip>
            <Button size="small" type="link" onClick={() => onJumpToDoc(citation.document_id, citation.seq)}>
              查看原文
            </Button>
          </Space>
        </Col>
      </Row>
    </Card>
  );
}

/** 检索模式提示：内容由 /meta 驱动（meta.py §knowledge_meta）。 */
export function EmbedModeAlert({ meta }: { meta: KbMeta | null }) {
  if (!meta || meta.rag_embed_mode !== "hashing") return null;
  return (
    <Alert
      type="warning"
      showIcon
      closable
      style={{ marginBottom: 12 }}
      message="当前为词法检索演示模式（hashing-v1）"
      description={
        <Text style={{ fontSize: 12 }}>
          召回基于字词重合度，不是语义相似度；演示环境"看起来能答"与生产语义检索是两回事。
          接入 embedding 服务后此提示自动消失。
        </Text>
      }
    />
  );
}
