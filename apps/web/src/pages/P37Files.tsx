import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  Upload,
  message,
} from "antd";
import { DeleteOutlined, DownloadOutlined, InboxOutlined, SafetyOutlined } from "@ant-design/icons";
import { api, downloadFile, fetchData, uploadFile } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAuth } from "../auth/AuthProvider";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 附件中心：所有单据附件的唯一入口。
 *
 * 三个必须在界面上说清楚的事（不说清楚，用户一定会误判）：
 *
 * 1. **删除是软删。** 删掉之后列表里没了，但审计仍能查到"谁在什么时候传过、
 *    删于何时"。所以这里不叫"永久删除"，也不给一个看起来像清空的图标。
 * 2. **扫描状态要如实显示。** `skipped` 的意思是"这台服务器没接杀毒"，
 *    不是"检查过了没问题"。把两者显示成一样，等于让上传的人以为有人把关。
 * 3. **清理之后下载是 410，不是 404。** 410 说的是"这份附件曾经存在，
 *    字节已按保留策略销毁，台账与 sha256 仍可查"。这跟"从来没有过"是两件事，
 *    审计的人据此决定还要不要继续追。
 */

type FileRow = {
  file_no: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  biz_type: string;
  biz_ref: string;
  uploaded_by: string;
  note: string | null;
  scan_status: string;
  scan_detail: string | null;
  created_at: string;
  deleted_at: string | null;
  purged_at: string | null;
  downloadable: boolean;
  download_url: string;
};

type FileData = {
  items: FileRow[];
  summary: { total: number | null; count: number; bytes: number; unscanned: number };
};

type PurgeReport = {
  dry_run: boolean;
  retention_days: number;
  cutoff: string;
  candidates: number;
  purged: number;
  missing_on_disk: number;
  freed_bytes: number;
  orphan_count: number;
  orphans: { path: string; bytes: number }[];
  stale_temp: string[];
};

const BIZ_TEXT: Record<string, string> = {
  order: "订单",
  invoice: "发票",
  ticket: "工单",
  return: "退货",
  fba: "FBA 货件",
  import: "导入源文件",
  general: "其他",
};

const SCAN_TAG: Record<string, { color: string; text: string; tip: string }> = {
  passed: { color: "green", text: "已扫描通过", tip: "clamd 比对过病毒库，未命中" },
  infected: { color: "red", text: "命中病毒", tip: "已被拒绝，不会落盘" },
  skipped: {
    color: "gold",
    text: "未扫描",
    tip: "这台服务器没有接 ClamAV（CLAMAV_HOST 为空），只做了内容嗅探：扩展名与真实文件类型必须一致",
  },
  error: { color: "orange", text: "扫描失败", tip: "clamd 不可用。没扫成功不等于安全，请人工确认来源" },
};

function humanSize(bytes: number): string {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return `${(bytes / 1024 ** index).toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

export default function P37Files() {
  const { has } = useAuth();
  const [bizType, setBizType] = useState<string | undefined>();
  const [bizRef, setBizRef] = useState("");
  const [includeDeleted, setIncludeDeleted] = useState(false);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [purgeOpen, setPurgeOpen] = useState(false);
  const [purgeDays, setPurgeDays] = useState(180);
  const [purgeReport, setPurgeReport] = useState<PurgeReport | null>(null);
  const [purgeBusy, setPurgeBusy] = useState(false);

  const state = useAsync<FileData>(
    () =>
      fetchData<FileData>(
        `/files?${new URLSearchParams({
          ...(bizType ? { biz_type: bizType } : {}),
          ...(bizRef.trim() ? { biz_ref: bizRef.trim() } : {}),
          ...(includeDeleted ? { include_deleted: "true" } : {}),
        }).toString()}`,
      ),
    [bizType, bizRef, includeDeleted],
  );

  const onDownload = async (row: FileRow) => {
    try {
      await downloadFile(`/files/${row.file_no}/download`, row.filename);
    } catch (error) {
      // 410 与 404 的区别在这里就要讲明白，否则用户只会看到"下载失败"
      const err = error as { status?: number; message?: string };
      if (err.status === 410) {
        Modal.warning({
          title: "附件内容已按保留策略销毁",
          content: `${err.message}。台账与 sha256 仍在，可据此向对方核对同一份文件。`,
        });
        return;
      }
      message.error(err.message || "下载失败");
    }
  };

  const onDelete = async (row: FileRow) => {
    try {
      await api.delete(`/files/${row.file_no}`);
      message.success("已移除（软删，台账保留）");
      state.reload();
    } catch (error) {
      message.error((error as Error).message || "删除失败");
    }
  };

  const runPurge = async (dryRun: boolean) => {
    setPurgeBusy(true);
    try {
      const report = await api
        .post<PurgeReport>(`/files/purge?dry_run=${dryRun}&retention_days=${purgeDays}`)
        .then((envelope) => envelope.data);
      setPurgeReport(report);
      message.success(dryRun ? "已生成清理预案（未删除任何文件）" : `已清理 ${report.purged} 个附件`);
      if (!dryRun) state.reload();
    } catch (error) {
      message.error((error as Error).message || "清理失败");
    } finally {
      setPurgeBusy(false);
    }
  };

  const summary = state.data?.summary;

  return (
    <div>
      <PageTitle
        title="附件中心"
        desc="单据扫描件、装箱单、退货照片、导入源文件的统一台账：谁传的、多大、扫没扫过、删了没有"
      />

      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="删除是软删，清理是另一件事"
        description={
          <Text style={{ fontSize: 12 }}>
            删除后列表里不再出现，但台账（文件名、大小、sha256、上传人、删除人）永久保留。
            磁盘上的字节要等超过保留期后由清理任务销毁；销毁之后下载返回 <Text code>410</Text>，
            表示「这份附件曾经存在、内容已按策略销毁」，与「从来没有过」的 <Text code>404</Text> 是两件事。
          </Text>
        }
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="附件总数" value={summary?.total ?? summary?.count ?? "—"} hint="当前筛选条件下" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard title="占用空间" value={humanSize(summary?.bytes ?? 0)} hint="仅当前页合计" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="未扫描"
            value={summary?.unscanned ?? 0}
            tone={(summary?.unscanned ?? 0) > 0 ? "warn" : "normal"}
            hint="未接杀毒时只做内容嗅探"
          />
        </Col>
        <Col xs={12} md={6}>
          <Card size="small" styles={{ body: { padding: "14px 16px" } }}>
            <Space direction="vertical" size={6} style={{ width: "100%" }}>
              <Button type="primary" block icon={<InboxOutlined />} onClick={() => setUploadOpen(true)}>
                上传附件
              </Button>
              {has("file:purge") ? (
                <Button block icon={<SafetyOutlined />} onClick={() => setPurgeOpen(true)}>
                  清理与孤儿回收
                </Button>
              ) : null}
            </Space>
          </Card>
        </Col>
      </Row>

      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap>
          <Select
            allowClear
            placeholder="归属类型"
            style={{ width: 160 }}
            value={bizType}
            onChange={setBizType}
            options={Object.entries(BIZ_TEXT).map(([value, label]) => ({ value, label }))}
          />
          <Input
            placeholder="归属单号，如 PO-2026-001"
            style={{ width: 240 }}
            value={bizRef}
            onChange={(event) => setBizRef(event.target.value)}
            allowClear
          />
          <Space size={4}>
            <Switch size="small" checked={includeDeleted} onChange={setIncludeDeleted} />
            <Text style={{ fontSize: 12 }}>包含已删除（审计查证）</Text>
          </Space>
          <Button onClick={state.reload}>刷新</Button>
        </Space>
      </Card>

      {state.error ? <ErrorState error={state.error} onRetry={state.reload} /> : null}
      {state.loading && !state.data ? <LoadingState rows={5} /> : null}

      {state.data ? (
        <Table<FileRow>
          size="small"
          rowKey="file_no"
          dataSource={state.data.items}
          pagination={false}
          scroll={{ x: 1100 }}
          columns={[
            { title: "附件号", dataIndex: "file_no", width: 130 },
            {
              title: "文件名",
              dataIndex: "filename",
              width: 240,
              render: (value: string, row) => (
                <Space size={4}>
                  <Text delete={Boolean(row.deleted_at)}>{value}</Text>
                  {row.purged_at ? <Tag color="default">已清理</Tag> : null}
                  {row.deleted_at && !row.purged_at ? <Tag color="orange">已删除</Tag> : null}
                </Space>
              ),
            },
            {
              title: "归属",
              width: 210,
              render: (_, row) => (
                <Space size={4} wrap={false}>
                  <Tag style={{ marginInlineEnd: 0 }}>{BIZ_TEXT[row.biz_type] || row.biz_type}</Tag>
                  {row.biz_ref ? (
                    // 单号可能很长（opening_stock / PO-2026-0001），换行会把行高撑成两倍，
                    // 表格看上去像错位；这里截断 + tooltip，需要看全的可以展开行
                    <Tooltip title={row.biz_ref}>
                      <Text style={{ fontSize: 12, maxWidth: 120, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                        {row.biz_ref}
                      </Text>
                    </Tooltip>
                  ) : null}
                </Space>
              ),
            },
            { title: "大小", dataIndex: "size_bytes", width: 90, render: (value: number) => humanSize(value) },
            {
              title: "扫描",
              dataIndex: "scan_status",
              width: 110,
              render: (value: string) => {
                const tag = SCAN_TAG[value] || { color: "default", text: value, tip: "" };
                return (
                  <Tooltip title={tag.tip}>
                    <Tag color={tag.color}>{tag.text}</Tag>
                  </Tooltip>
                );
              },
            },
            { title: "上传人", dataIndex: "uploaded_by", width: 110 },
            {
              title: "上传时间",
              dataIndex: "created_at",
              width: 160,
              render: (value: string) => (value ? value.replace("T", " ").slice(0, 19) : "—"),
            },
            {
              title: "操作",
              width: 140,
              fixed: "right",
              render: (_, row) => (
                <Space size={4}>
                  <Button
                    size="small"
                    type="link"
                    icon={<DownloadOutlined />}
                    disabled={!row.downloadable}
                    onClick={() => onDownload(row)}
                  >
                    下载
                  </Button>
                  {has("file:write") && !row.deleted_at ? (
                    <Popconfirm
                      title="移除这个附件？"
                      description="台账会保留，磁盘文件在保留期后由清理任务销毁。"
                      onConfirm={() => onDelete(row)}
                    >
                      <Button size="small" type="link" danger icon={<DeleteOutlined />}>
                        删除
                      </Button>
                    </Popconfirm>
                  ) : null}
                </Space>
              ),
            },
          ]}
          expandable={{
            expandedRowRender: (row) => (
              <Descriptions size="small" column={1} bordered>
                <Descriptions.Item label="sha256">
                  <Text code copyable>
                    {row.sha256}
                  </Text>
                </Descriptions.Item>
                <Descriptions.Item label="扫描详情">{row.scan_detail || "—"}</Descriptions.Item>
                <Descriptions.Item label="备注">{row.note || "—"}</Descriptions.Item>
                <Descriptions.Item label="清理时间">{row.purged_at || "未清理"}</Descriptions.Item>
              </Descriptions>
            ),
          }}
        />
      ) : null}

      <UploadModal
        open={uploadOpen}
        onClose={() => setUploadOpen(false)}
        busy={uploading}
        onSubmit={async (values, file) => {
          const form = new FormData();
          form.append("file", file);
          form.append("biz_type", values.biz_type);
          form.append("biz_ref", values.biz_ref || "");
          if (values.note) form.append("note", values.note);
          setUploading(true);
          try {
            await uploadFile<FileRow>("/files", form);
            message.success("上传成功");
            setUploadOpen(false);
            state.reload();
          } catch (error) {
            // 嗅探/扫描失败都是 400，后端 message 已经说清原因，直接展示
            message.error((error as Error).message || "上传失败");
          } finally {
            setUploading(false);
          }
        }}
      />

      <Modal
        title="附件清理与孤儿回收"
        open={purgeOpen}
        onCancel={() => setPurgeOpen(false)}
        footer={null}
        width={680}
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="先看预案，再动手"
          description="清理会永久删除磁盘文件，不可恢复。默认只生成预案；确认数量与空间无误后再执行。"
        />
        <Space style={{ marginBottom: 12 }}>
          <Text>保留期</Text>
          <InputNumber min={0} max={3650} value={purgeDays} onChange={(value) => setPurgeDays(value ?? 180)} />
          <Text type="secondary">天（软删超过这个天数才清理）</Text>
        </Space>
        <Space style={{ marginBottom: 12 }}>
          <Button loading={purgeBusy} onClick={() => runPurge(true)}>
            生成预案（不删）
          </Button>
          <Popconfirm title="确认永久删除？" description="磁盘文件将不可恢复。" onConfirm={() => runPurge(false)}>
            <Button danger loading={purgeBusy} disabled={!purgeReport || purgeReport.candidates === 0}>
              执行清理
            </Button>
          </Popconfirm>
          <Button
            onClick={async () => {
              try {
                const data = await fetchData<{ orphan_count: number; orphans: { path: string; bytes: number }[] }>(
                  "/files/stats/orphans",
                );
                setPurgeReport((prev) => ({
                  ...(prev || {
                    dry_run: true,
                    retention_days: purgeDays,
                    cutoff: "",
                    candidates: 0,
                    purged: 0,
                    missing_on_disk: 0,
                    freed_bytes: 0,
                    stale_temp: [],
                  }),
                  orphan_count: data.orphan_count,
                  orphans: data.orphans,
                }));
              } catch (error) {
                message.error((error as Error).message || "孤儿扫描失败");
              }
            }}
          >
            只查孤儿文件
          </Button>
        </Space>
        {purgeReport ? (
          <Descriptions size="small" column={2} bordered>
            <Descriptions.Item label="待清理">{purgeReport.candidates}</Descriptions.Item>
            <Descriptions.Item label="实际清理">{purgeReport.purged}</Descriptions.Item>
            <Descriptions.Item label="可释放">{humanSize(purgeReport.freed_bytes)}</Descriptions.Item>
            <Descriptions.Item label="盘上缺失">{purgeReport.missing_on_disk}</Descriptions.Item>
            <Descriptions.Item label="孤儿文件">{purgeReport.orphan_count}</Descriptions.Item>
            <Descriptions.Item label="临时残片">{purgeReport.stale_temp.length}</Descriptions.Item>
            <Descriptions.Item label="截止时间" span={2}>
              {purgeReport.cutoff || "—"}
            </Descriptions.Item>
            {purgeReport.orphans.length ? (
              <Descriptions.Item label="孤儿明细" span={2}>
                <Text style={{ fontSize: 12 }}>
                  {purgeReport.orphans.slice(0, 8).map((item) => item.path).join("、")}
                  {purgeReport.orphans.length > 8 ? ` 等 ${purgeReport.orphans.length} 个` : ""}
                </Text>
              </Descriptions.Item>
            ) : null}
          </Descriptions>
        ) : null}
      </Modal>
    </div>
  );
}

function UploadModal({
  open,
  onClose,
  onSubmit,
  busy,
}: {
  open: boolean;
  onClose: () => void;
  onSubmit: (values: { biz_type: string; biz_ref?: string; note?: string }, file: File) => void;
  busy: boolean;
}) {
  const [form] = Form.useForm();
  const [file, setFile] = useState<File | null>(null);

  return (
    <Modal
      title="上传附件"
      open={open}
      onCancel={onClose}
      okText="上传"
      confirmLoading={busy}
      okButtonProps={{ disabled: !file }}
      onOk={async () => {
        const values = await form.validateFields();
        if (file) onSubmit(values, file);
      }}
      afterClose={() => {
        form.resetFields();
        setFile(null);
      }}
    >
      <Form form={form} layout="vertical" initialValues={{ biz_type: "general" }}>
        <Form.Item name="biz_type" label="归属类型" rules={[{ required: true }]}>
          <Select options={Object.entries(BIZ_TEXT).map(([value, label]) => ({ value, label }))} />
        </Form.Item>
        <Form.Item name="biz_ref" label="归属单号" extra="没有归属的文件在业务上不存在，后续也不会被任何页面引用">
          <Input placeholder="如 PO-2026-001 / RMA-000123" />
        </Form.Item>
        <Form.Item name="note" label="备注">
          <Input.TextArea rows={2} maxLength={200} />
        </Form.Item>
        <Form.Item label="文件" required>
          <Upload.Dragger
            maxCount={1}
            beforeUpload={(next) => {
              setFile(next);
              // 返回 false 阻止 antd 自己发请求：上传要带 biz_type 等表单字段，
              // 由这里统一组 FormData，才有统一的错误提示
              return false;
            }}
            onRemove={() => setFile(null)}
          >
            <p className="ant-upload-drag-icon">
              <InboxOutlined />
            </p>
            <p className="ant-upload-text">点击或拖拽文件到此处</p>
            <p className="ant-upload-hint">
              支持 PDF / 图片 / CSV / Office / ZIP，单文件 20MB。内容与扩展名不符会被拒绝。
            </p>
          </Upload.Dragger>
        </Form.Item>
      </Form>
    </Modal>
  );
}
