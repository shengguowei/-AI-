import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Drawer,
  Form,
  Input,
  Modal,
  Popconfirm,
  Radio,
  Result,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Timeline,
  Tooltip,
  Typography,
  Upload,
  message,
} from "antd";
import type { UploadFile } from "antd";
import { CloudUploadOutlined, InboxOutlined, ReloadOutlined } from "@ant-design/icons";
import { api, fetchData, postData, uploadFile } from "../../api/client";
import { ErrorState, LoadingState } from "../../components/StateViews";
import { KpiCard } from "../../components/ui";
import { useAuth } from "../../auth/AuthProvider";
import { useAsync } from "../../hooks/useAsync";
import {
  KB_PROCESSING,
  KB_STAGE_TEXT,
  type KbDocDetail,
  type KbDocList,
  type KbDocument,
  type KbUploadResult,
  kbBytes,
  kbErrorText,
  kbUploadRejectReason,
} from "./constants";

const { Text, Paragraph } = Typography;

/**
 * Tab 1 文档库：上传、列表、详情、删除、重建。
 *
 * 与全站一致的三条纪律在这里的具体落法：
 *
 * 1. **失败是文档状态，不是报错。** 上传返回 202 + status=failed 时给橙色提示、
 *    文档行照常出现在列表里——绝不弹全局错误（那是把「文件没变成知识」
 *    误报成「系统坏了」）。
 * 2. **删除文案说真话。** 软删 + chunk 物理清除，检索立即不再返回；
 *    成功提示里给出 chunks_removed。不出现"永久删除"字样——它不是。
 * 3. **「死在哪一步」要看得见。** 入库任务每一步都落库了（状态机），
 *    详情抽屉把 jobs 画成 Timeline，UI 不把排查线索藏起来。
 */

const STATUS_TAG: Record<string, { color: string; text: string }> = {
  ready: { color: "green", text: "就绪" },
  failed: { color: "red", text: "入库失败" },
  superseded: { color: "default", text: "已被新版取代" },
};

function statusTag(row: KbDocument) {
  if (row.deleted_at) return <Tag color="default">已删除</Tag>;
  if (KB_PROCESSING.has(row.status)) {
    // 处理中的具体阶段值得悬浮看见：pending 和 embedding 给人的预期不一样
    return (
      <Tooltip title={`当前阶段：${KB_STAGE_TEXT[row.status] ?? row.status}`}>
        <Tag color="blue">处理中 · {KB_STAGE_TEXT[row.status] ?? row.status}</Tag>
      </Tooltip>
    );
  }
  if (row.status === "failed") {
    return (
      <Tooltip title={kbErrorText(row.error_code)}>
        <Tag color="red">入库失败</Tag>
      </Tooltip>
    );
  }
  const tag = STATUS_TAG[row.status] ?? { color: "default", text: row.status };
  return <Tag color={tag.color}>{tag.text}</Tag>;
}

type StoreOption = { items: { code: string; name?: string }[] };

export default function DocumentsTab({
  jumpDocId,
  jumpSeq,
  onJumpConsumed,
}: {
  jumpDocId?: string;
  jumpSeq?: number | null;
  onJumpConsumed?: () => void;
}) {
  const { has } = useAuth();
  const canWrite = has("knowledge:write");
  const [q, setQ] = useState("");
  const [status, setStatus] = useState<string | undefined>();
  const [includeDeleted, setIncludeDeleted] = useState(false);
  const [page, setPage] = useState(1);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [jumpFocusSeq, setJumpFocusSeq] = useState<number | null>(null);
  const pageSize = 20;

  const state = useAsync<KbDocList>(
    () =>
      fetchData<KbDocList>(
        `/knowledge/documents?${new URLSearchParams({
          limit: String(pageSize),
          offset: String((page - 1) * pageSize),
          ...(q.trim() ? { q: q.trim() } : {}),
          ...(status ? { status } : {}),
          ...(includeDeleted ? { include_deleted: "true" } : {}),
        }).toString()}`,
      ),
    [q, status, includeDeleted, page],
  );

  const stores = useAsync<StoreOption>(() => fetchData<StoreOption>("/stores"), []);

  // 问答工作台的引用跳转：?doc=<id> 语义的页内实现——App 的 tab 是 key 导航不是
  // URL 路由，把跳转做成组件状态比伪造一个 URL 参数诚实；语义一致：打开抽屉并
  // 滚到对应切块。
  const activeDetailId = detailId ?? jumpDocId ?? null;
  const closeDetail = () => {
    setDetailId(null);
    setJumpFocusSeq(null);
    if (jumpDocId && onJumpConsumed) onJumpConsumed();
  };

  // 外部跳转（问答引用）携带的切块序号：抽屉打开时高亮对应块
  useEffect(() => {
    if (jumpDocId && jumpSeq != null) setJumpFocusSeq(jumpSeq);
  }, [jumpDocId, jumpSeq]);

  const items = state.data?.items ?? [];
  const kpis = useMemo(() => {
    const ready = items.filter((row) => row.status === "ready" && !row.deleted_at).length;
    const failed = items.filter((row) => row.status === "failed" && !row.deleted_at).length;
    const chunks = items.reduce((sum, row) => sum + (row.chunk_count ?? 0), 0);
    return { ready, failed, chunks };
  }, [items]);

  const onDelete = async (row: KbDocument) => {
    try {
      const result = await api
        .delete<{ document_id: string; chunks_removed: number; deleted: boolean }>(`/knowledge/documents/${row.id}`)
        .then((envelope) => envelope.data);
      message.success(`已删除（软删）。检索立即不再返回其片段，本次物理清除 ${result.chunks_removed} 个切块。`);
      state.reload();
    } catch (error) {
      message.error((error as Error).message || "删除失败");
    }
  };

  const onReindex = async (row: KbDocument) => {
    try {
      await postData(`/knowledge/documents/${row.id}/reindex`);
      message.success("重建完成，文档已是终态");
      state.reload();
    } catch (error) {
      const err = error as { status?: number; message?: string };
      // 409 与 400 的原因和处置完全不同，不合并成一句"重建失败"：
      // 409 → 等它跑完再点；400 → 原文丢了，只能重新上传。
      if (err.status === 409) {
        message.warning("该文档正在处理中，等当前任务结束后再重建");
        return;
      }
      if (err.status === 400) {
        message.error("原文缺失，无法重建：source=text 的文档请重新上传");
        return;
      }
      message.error(err.message || "重建失败");
    }
  };

  return (
    <div>
      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="文档总数" value={state.data?.total ?? "—"} hint="不含已删文档" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="就绪可检索"
            value={kpis.ready}
            hint="本页统计；点击下方状态过滤查看全部"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="入库失败"
            value={kpis.failed}
            tone={kpis.failed > 0 ? "warn" : "normal"}
            hint="失败是文档的一种状态，行内悬浮可见原因"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard title="切块总量" value={kpis.chunks} suffix="块" hint="本页合计；超过规模上限时上传会被拒" />
        </Col>
      </Row>

      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap>
          <Input.Search
            placeholder="标题关键词"
            style={{ width: 220 }}
            allowClear
            onSearch={(value) => {
              setQ(value);
              setPage(1);
            }}
          />
          <Select
            allowClear
            placeholder="状态"
            style={{ width: 150 }}
            value={status}
            onChange={(value) => {
              setStatus(value);
              setPage(1);
            }}
            options={[
              { value: "ready", label: "就绪" },
              { value: "failed", label: "入库失败" },
              { value: "pending", label: "处理中 · 排队" },
              { value: "parsing", label: "处理中 · 解析" },
              { value: "chunking", label: "处理中 · 切块" },
              { value: "embedding", label: "处理中 · 向量" },
            ]}
          />
          <Space size={4}>
            <Switch
              size="small"
              checked={includeDeleted}
              onChange={(value) => {
                setIncludeDeleted(value);
                setPage(1);
              }}
            />
            <Text style={{ fontSize: 12 }}>含已删文档</Text>
          </Space>
          <Tooltip title={canWrite ? undefined : "需要知识库写入权限（knowledge:write）"}>
            <Button type="primary" icon={<CloudUploadOutlined />} disabled={!canWrite} onClick={() => setUploadOpen(true)}>
              上传文档
            </Button>
          </Tooltip>
          <Button onClick={() => state.reload()}>刷新</Button>
        </Space>
      </Card>

      {state.error ? <ErrorState error={state.error} onRetry={state.reload} /> : null}
      {state.loading && !state.data ? <LoadingState rows={5} /> : null}

      {state.data ? (
        <Table<KbDocument>
          size="small"
          rowKey="id"
          dataSource={items}
          scroll={{ x: 1200 }}
          pagination={{
            current: page,
            pageSize,
            total: state.data.total,
            showSizeChanger: false,
            showTotal: (total) => `共 ${total} 篇`,
            onChange: setPage,
          }}
          columns={[
            {
              title: "标题",
              dataIndex: "title",
              width: 240,
              render: (value: string, row) => (
                <Space size={4}>
                  <Text strong delete={Boolean(row.deleted_at)} style={row.deleted_at ? { color: "inherit" } : undefined}>
                    {value}
                  </Text>
                  {row.deleted_at ? (
                    <Tooltip title={`删除时间 ${row.deleted_at.replace("T", " ").slice(0, 16)}`}>
                      <Tag color="default">已删除</Tag>
                    </Tooltip>
                  ) : null}
                </Space>
              ),
            },
            { title: "状态", dataIndex: "status", width: 120, render: (_, row) => statusTag(row) },
            {
              title: (
                <Tooltip title="重传同一份内容或重建会使版本 +1（(租户, 内容哈希) 唯一键决定的原位恢复语义）">
                  <span>版本</span>
                </Tooltip>
              ),
              dataIndex: "version",
              width: 70,
            },
            { title: "切块数", dataIndex: "chunk_count", width: 80 },
            { title: "大小", dataIndex: "byte_size", width: 90, render: (value: number) => kbBytes(value) },
            {
              title: "来源",
              dataIndex: "source",
              width: 80,
              render: (value: string) => <Tag>{value === "upload" ? "文件" : value === "text" ? "粘贴" : value}</Tag>,
            },
            {
              title: (
                <Tooltip title="仅标注归属，检索不按店铺过滤（方案 §12 已声明的 P0 限制）">
                  <span>店铺标注</span>
                </Tooltip>
              ),
              dataIndex: "store_key",
              width: 110,
              render: (value: string | null) => value ?? "—",
            },
            { title: "创建人", dataIndex: "created_by", width: 100 },
            {
              title: "创建时间",
              dataIndex: "created_at",
              width: 150,
              render: (value: string) => (value ? value.replace("T", " ").slice(0, 16) : "—"),
            },
            {
              title: "操作",
              width: 170,
              fixed: "right",
              render: (_, row) => (
                <Space size={0}>
                  <Button size="small" type="link" onClick={() => setDetailId(row.id)}>
                    详情
                  </Button>
                  {canWrite && !row.deleted_at ? (
                    <>
                      <Popconfirm
                        title="重建这篇文档？"
                        description="chunk 全部清空后重跑解析 / 切块 / 向量管线。"
                        onConfirm={() => onReindex(row)}
                      >
                        <Button size="small" type="link" icon={<ReloadOutlined />}>
                          重建
                        </Button>
                      </Popconfirm>
                      <Popconfirm
                        title="删除这篇文档？"
                        description={
                          <span>
                            软删后列表与详情不可见，<b>检索立即不再返回其片段</b>（chunk 物理清除）。
                            台账与审计仍可追溯；重传同一份内容会原位恢复。
                          </span>
                        }
                        onConfirm={() => onDelete(row)}
                      >
                        <Button size="small" type="link" danger>
                          删除
                        </Button>
                      </Popconfirm>
                    </>
                  ) : null}
                </Space>
              ),
            },
          ]}
        />
      ) : null}

      <UploadModal
        open={uploadOpen}
        onClose={() => setUploadOpen(false)}
        storeOptions={stores.data?.items ?? []}
        onUploaded={() => state.reload()}
      />

      <DetailDrawer docId={activeDetailId} focusSeq={jumpFocusSeq} onClose={closeDetail} canWrite={canWrite} />
    </div>
  );
}

// ---------------------------------------------------------------------------
// 上传 Modal
// ---------------------------------------------------------------------------

function UploadModal({
  open,
  onClose,
  storeOptions,
  onUploaded,
}: {
  open: boolean;
  onClose: () => void;
  storeOptions: { code: string; name?: string }[];
  onUploaded: () => void;
}) {
  const [form] = Form.useForm();
  const [mode, setMode] = useState<"file" | "text">("file");
  const [fileList, setFileList] = useState<UploadFile[]>([]);
  const [busy, setBusy] = useState(false);

  const reset = () => {
    form.resetFields();
    setFileList([]);
    setMode("file");
  };

  const submit = async () => {
    const values = await form.validateFields();
    setBusy(true);
    try {
      let result: KbUploadResult;
      if (mode === "file") {
        if (!fileList.length || !fileList[0].originFileObj) {
          message.warning("请选择语料文件");
          return;
        }
        const reject = kbUploadRejectReason(fileList[0]);
        if (reject) {
          message.warning(reject);
          return;
        }
        const form_ = new FormData();
        form_.append("file", fileList[0].originFileObj);
        if (values.title) form_.append("title", values.title);
        if (values.store_key) form_.append("store_key", values.store_key);
        // 上传接口对 202（failed）也返回 2xx：uploadFile 不抛错，failed 走下面的橙色提示
        result = await uploadFile<KbUploadResult>("/knowledge/documents", form_);
      } else {
        // 粘贴文本也走 multipart（后端端点只有一组 Form/File 参数，没有 JSON 形态）
        const form_ = new FormData();
        form_.append("text", values.text_body);
        form_.append("title", values.title || "粘贴文本");
        if (values.store_key) form_.append("store_key", values.store_key);
        result = await uploadFile<KbUploadResult>("/knowledge/documents", form_);
      }

      const doc = result.document;
      if (doc.status === "ready") {
        message.success(result.deduplicated ? "内容与已有文档相同（哈希一致），未重复入库" : "上传完成，文档已就绪，可立即检索");
      } else if (doc.status === "failed") {
        // 失败是文档状态不是报错：橙色提示 + 文档行照常在列表里
        Modal.warning({
          title: "文档已登记，但入库失败",
          content: (
            <div>
              <Paragraph style={{ marginBottom: 8 }}>
                <Tag color="red">{doc.status}</Tag>
                {kbErrorText(doc.error_code)}
              </Paragraph>
              <Text type="secondary" style={{ fontSize: 12 }}>
                文档行已出现在列表中，可打开详情查看任务历史定位失败步骤。
              </Text>
            </div>
          ),
        });
      } else {
        message.info(`文档已登记，当前状态：${KB_STAGE_TEXT[doc.status] ?? doc.status}`);
      }
      onUploaded();
      reset();
      onClose();
    } catch (error) {
      const err = error as { status?: number; message?: string };
      if (err.status === 413) {
        message.error("文件超过系统上传上限，请拆分后上传");
        return;
      }
      message.error(err.message || "上传失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      title="上传文档"
      open={open}
      onCancel={() => {
        reset();
        onClose();
      }}
      onOk={submit}
      okText={busy ? "解析并索引中…" : "上传并入库"}
      confirmLoading={busy}
      destroyOnClose
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="入库在本次请求内完成"
        description={<Text style={{ fontSize: 12 }}>提交后请等待返回（大文件可能需要数十秒），返回时状态已是终态。</Text>}
      />
      <Form form={form} layout="vertical">
        <Form.Item label="语料来源">
          <Radio.Group value={mode} onChange={(event) => setMode(event.target.value)} disabled={busy}>
            <Radio.Button value="file">上传文件</Radio.Button>
            <Radio.Button value="text">粘贴文本</Radio.Button>
          </Radio.Group>
        </Form.Item>

        {mode === "file" ? (
          <Form.Item label="语料文件（txt / md / pdf / docx）" required>
            <Upload.Dragger
              multiple={false}
              maxCount={1}
              fileList={fileList}
              beforeUpload={() => false}
              onChange={({ fileList: next }) => setFileList(next)}
              disabled={busy}
            >
              <p className="ant-upload-drag-icon">
                <InboxOutlined />
              </p>
              <p className="ant-upload-text">点击或拖拽文件到此处</p>
              <p className="ant-upload-hint">支持 txt / md / markdown / pdf / docx；加密 PDF 与扫描件无法解析</p>
            </Upload.Dragger>
          </Form.Item>
        ) : (
          <Form.Item
            name="text_body"
            label="正文"
            required
            rules={[{ required: true, message: "正文不能为空" }]}
          >
            <Input.TextArea rows={8} maxLength={2_000_000} showCount disabled={busy} />
          </Form.Item>
        )}

        <Form.Item
          name="title"
          label={mode === "file" ? "自定义标题（可选，缺省取文件名）" : "标题"}
          rules={mode === "text" ? [{ required: true, message: "粘贴文本必须填标题" }] : undefined}
        >
          <Input maxLength={256} placeholder={mode === "text" ? "如：FBA 入仓操作制度" : undefined} disabled={busy} />
        </Form.Item>
        <Form.Item
          name="store_key"
          label={
            <Tooltip title="仅标注归属，检索不按店铺过滤（方案 §12 已声明的 P0 限制）">
              <span>店铺标注（可选，仅标注）</span>
            </Tooltip>
          }
        >
          <Select
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择店铺（仅作标注）"
            options={storeOptions.map((store) => ({ value: store.code, label: store.name ? `${store.name}（${store.code}）` : store.code }))}
          />
        </Form.Item>
      </Form>
    </Modal>
  );
}

// ---------------------------------------------------------------------------
// 详情抽屉
// ---------------------------------------------------------------------------

function DetailDrawer({
  docId,
  focusSeq,
  onClose,
  canWrite,
}: {
  docId: string | null;
  focusSeq: number | null;
  onClose: () => void;
  canWrite: boolean;
}) {
  const detail = useAsync<KbDocDetail>(
    () => (docId ? fetchData<KbDocDetail>(`/knowledge/documents/${docId}`) : Promise.reject(new Error("no doc"))),
    [docId],
  );

  const onReindex = async () => {
    if (!docId) return;
    try {
      await postData(`/knowledge/documents/${docId}/reindex`);
      message.success("重建完成，文档已是终态");
      detail.reload();
    } catch (error) {
      const err = error as { status?: number; message?: string };
      if (err.status === 409) {
        message.warning("该文档正在处理中，等当前任务结束后再重建");
        return;
      }
      if (err.status === 400) {
        message.error("原文缺失，无法重建：source=text 的文档请重新上传");
        return;
      }
      message.error(err.message || "重建失败");
    }
  };

  const doc = detail.data?.document;

  return (
    <Drawer
      title={doc ? doc.title : "文档详情"}
      width={640}
      open={Boolean(docId)}
      onClose={onClose}
      destroyOnClose
      extra={
        doc && canWrite && !doc.deleted_at ? (
          <Popconfirm title="重建这篇文档？" description="chunk 全部清空后重跑整条管线。" onConfirm={onReindex}>
            <Button size="small" icon={<ReloadOutlined />}>
              重建
            </Button>
          </Popconfirm>
        ) : null
      }
    >
      {detail.error ? (
        // 已删文档的详情是 404（接口文档 §3.4）：这不是页面坏了，是语义如此
        <Result
          status="404"
          title="文档不可见"
          subTitle="文档可能已删除（软删后详情返回 404，台账与审计仍可追溯），或不在当前可见范围。"
        />
      ) : null}
      {detail.loading && !detail.data ? <LoadingState rows={4} /> : null}

      {detail.data ? (
        <>
          <Descriptions
            size="small"
            bordered
            column={2}
            style={{ marginBottom: 16 }}
            items={[
              { key: "status", label: "状态", children: statusTag(detail.data.document) },
              { key: "version", label: "版本", children: detail.data.document.version },
              {
                key: "source",
                label: "来源",
                children: detail.data.document.source === "upload" ? "文件" : detail.data.document.source === "text" ? "粘贴" : detail.data.document.source,
              },
              { key: "ext", label: "格式", children: detail.data.document.ext || "—" },
              { key: "store_key", label: "店铺标注", children: detail.data.document.store_key ?? "—" },
              { key: "byte_size", label: "大小", children: kbBytes(detail.data.document.byte_size) },
              { key: "created_by", label: "创建人", children: detail.data.document.created_by },
              {
                key: "created_at",
                label: "创建时间",
                children: detail.data.document.created_at.replace("T", " ").slice(0, 16),
              },
              {
                key: "error_code",
                label: "错误码",
                span: 2,
                children: detail.data.document.error_code ? (
                  <Text type="danger">{kbErrorText(detail.data.document.error_code)}</Text>
                ) : (
                  "—"
                ),
              },
            ]}
          />

          <Text strong style={{ display: "block", marginBottom: 8 }}>
            入库任务历史（最近 10 次）
          </Text>
          {detail.data.jobs.length ? (
            <Timeline
              style={{ marginBottom: 16 }}
              items={detail.data.jobs.map((job) => ({
                color: job.error_code ? "red" : job.stage === "ready" ? "green" : "blue",
                children: (
                  <div>
                    <Space size={6} wrap>
                      <Text strong>{KB_STAGE_TEXT[job.stage] ?? job.stage}</Text>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        第 {job.attempts} 次尝试
                      </Text>
                      {job.started_at ? (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {job.started_at.replace("T", " ").slice(0, 16)}
                        </Text>
                      ) : null}
                    </Space>
                    {job.error_code || job.error_message ? (
                      <div>
                        <Text type="danger" style={{ fontSize: 12 }}>
                          {kbErrorText(job.error_code)}
                          {job.error_message ? `：${job.error_message}` : ""}
                        </Text>
                      </div>
                    ) : null}
                  </div>
                ),
              }))}
            />
          ) : (
            <Text type="secondary">暂无任务记录</Text>
          )}

          <Text strong style={{ display: "block", marginBottom: 8 }}>
            切块预览（仅前 20 块）
          </Text>
          {detail.data.chunk_preview.length ? (
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              {detail.data.chunk_preview.map((chunk) => (
                <Card
                  key={chunk.seq}
                  size="small"
                  styles={{ body: { padding: "8px 12px" } }}
                  style={focusSeq === chunk.seq ? { borderColor: "#1677ff" } : undefined}
                  title={
                    <Space size={6} wrap>
                      <Tag>#{chunk.seq}</Tag>
                      <Text style={{ fontSize: 12 }}>{chunk.heading_path || "（无标题路径）"}</Text>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {chunk.token_count} tokens
                      </Text>
                    </Space>
                  }
                >
                  <Paragraph style={{ marginBottom: 0, fontSize: 12, whiteSpace: "pre-wrap" }} ellipsis={{ rows: 4, expandable: true }}>
                    {chunk.text}
                  </Paragraph>
                </Card>
              ))}
            </Space>
          ) : (
            <Text type="secondary">{doc?.status === "failed" ? "入库失败，没有生成切块" : "暂无切块"}</Text>
          )}
        </>
      ) : null}
    </Drawer>
  );
}
