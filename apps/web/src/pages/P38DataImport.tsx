import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Popconfirm,
  Row,
  Space,
  Statistic,
  Switch,
  Table,
  Tabs,
  Tag,
  Typography,
  Upload,
  message,
} from "antd";
import { DownloadOutlined, InboxOutlined, UploadOutlined } from "@ant-design/icons";
import { downloadCsv, fetchData, uploadFile } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { useAuth } from "../auth/AuthProvider";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 数据导入导出：把"导数据"这件事拆成三步，每一步都能停下来。
 *
 * 为什么不是一个按钮：几百行里一定有几行脏的。单按钮的两种结局都不可接受——
 * 全量失败（用户不知道错在哪几行），或部分成功（系统里一半有一半没有，
 * 而且没人知道是哪一半）。所以：**选文件 → 预览（一行不写库）→ 提交（全对才写）**。
 *
 * 期初库存单独一个页签，并且在界面上直接把风险讲清楚：它不是主数据，
 * 落进去的是批次 + 分段 + 台账 + 快照四件事，写错了要回滚数据库才能修。
 */

type SpecColumn = {
  name: string;
  label: string;
  required: boolean;
  kind: string;
  choices: string[];
  example: string;
};

type Spec = { kind: string; label: string; key: string[]; note: string; columns: SpecColumn[] };

type Preview = {
  kind: string;
  total: number;
  valid: number;
  invalid: number;
  ready: boolean;
  errors: { row: number; column: string; value: string; reason: string }[];
  warnings: { row: number; column: string; reason: string }[];
  preview: Record<string, unknown>[];
  requires_snapshot_rebuild: boolean;
};

type CommitResult = Preview & {
  created: number;
  updated: number;
  skipped: number;
  source_file: string;
  created_batches?: number;
  created_segments?: number;
  qty_total?: number;
  amount_total?: string;
  snapshot_version?: string;
};

/** 各导入类型要求的目标域权限。和路由里的 IMPORT_PERMISSIONS 一一对应。 */
const KIND_PERMISSION: Record<string, string> = {
  partners: "finance:draft",
  listings: "listing:write",
  opening_stock: "inventory:opening",
};

const KIND_HAZARD: Record<string, string> = {
  opening_stock:
    "期初库存会同时写批次、拆四量分段、记库存台账，并重建快照。它会改变全仓的可售数量，且不可撤销——批次号已存在时整行报错，不会覆盖。不确定就先导出模板填两行试一遍。",
};

const EXPORTS = [
  { path: "/exports/payments.csv", name: "payments.csv", label: "请款明细", hint: "含到期日与账期天数" },
  { path: "/exports/settlements.csv", name: "settlements.csv", label: "结算差异", hint: "含平台净额与核销差额" },
  { path: "/exports/partners.csv", name: "partners.csv", label: "往来单位", hint: "档案与账期" },
];

/** 列类型的中文说法。直接显示 str / int 会让不写代码的人以为自己填错了格式。 */
const KIND_TEXT: Record<string, string> = {
  str: "文本",
  int: "整数",
  decimal: "金额/小数",
  date: "日期 YYYY-MM-DD",
  enum: "枚举",
};

export default function P38DataImport() {
  const { has } = useAuth();
  const [tab, setTab] = useState("partners");
  const specs = useAsync<{ items: Spec[] }>(() => fetchData<{ items: Spec[] }>("/imports/specs"), []);

  return (
    <div>
      <PageTitle title="数据导入导出" desc="主数据与期初库存批量导入（预览 → 全对才写）+ 单据 CSV 导出" />

      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="导入分两步，预览阶段一行都不写库"
        description={
          <Text style={{ fontSize: 12 }}>
            预览会逐行校验并指出「第几行、哪一列、为什么不行」。提交时默认<b>全对才导</b>；
            如果你明确知道要跳过坏行，可以在提交时打开「跳过错误行」，被跳过的行会单独计数并在结果里列出。
            每次提交都会把源文件归档成附件，三个月后能回答「这批数据是哪次导进来的」。
          </Text>
        }
      />

      {specs.error ? <ErrorState error={specs.error} onRetry={specs.reload} /> : null}
      {specs.loading && !specs.data ? <LoadingState rows={4} /> : null}

      {specs.data ? (
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={specs.data.items.map((spec) => ({
            key: spec.kind,
            label: (
              <Space size={4}>
                {spec.label}
                {spec.kind === "opening_stock" ? <Tag color="red">高风险</Tag> : null}
              </Space>
            ),
            children: (
              <ImportPanel
                spec={spec}
                allowed={has(KIND_PERMISSION[spec.kind] || "file:read")}
                permission={KIND_PERMISSION[spec.kind]}
              />
            ),
          }))}
        />
      ) : null}

      <Card size="small" title="单据导出" style={{ marginTop: 16 }}>
        <Row gutter={[12, 12]}>
          {EXPORTS.map((item) => (
            <Col xs={24} md={8} key={item.path}>
              <Card size="small" styles={{ body: { padding: 12 } }}>
                <Space direction="vertical" size={6} style={{ width: "100%" }}>
                  <Text strong>{item.label}</Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {item.hint}
                  </Text>
                  <Button
                    block
                    icon={<DownloadOutlined />}
                    onClick={() =>
                      downloadCsv(item.path, item.name).catch((error) =>
                        message.error((error as Error).message || "导出失败"),
                      )
                    }
                  >
                    导出 CSV
                  </Button>
                </Space>
              </Card>
            </Col>
          ))}
        </Row>
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 8 }}>
          导出文件带 UTF-8 BOM：不带的话中文列在 Excel 里必然乱码。只导明细不导汇总——
          汇总口径以页面为准，两处各算一遍迟早对不上。
        </Text>
      </Card>
    </div>
  );
}

function ImportPanel({ spec, allowed, permission }: { spec: Spec; allowed: boolean; permission?: string }) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [committed, setCommitted] = useState<CommitResult | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [skipInvalid, setSkipInvalid] = useState(false);
  const [busy, setBusy] = useState<"preview" | "commit" | null>(null);

  const doPreview = async (next: File) => {
    setBusy("preview");
    setCommitted(null);
    const form = new FormData();
    form.append("file", next);
    try {
      const data = await uploadFile<Preview>(`/imports/preview?kind=${spec.kind}`, form);
      setPreview(data);
      if (!data.ready) {
        message.warning(`预览完成：${data.invalid} 行有问题，未写入任何数据`);
      } else {
        message.success(`预览通过：${data.valid} 行可导入`);
      }
    } catch (error) {
      setPreview(null);
      message.error((error as Error).message || "预览失败");
    } finally {
      setBusy(null);
    }
  };

  const doCommit = async () => {
    if (!file) return;
    setBusy("commit");
    const form = new FormData();
    form.append("file", file);
    try {
      const data = await uploadFile<CommitResult>(
        `/imports/commit?kind=${spec.kind}&skip_invalid=${skipInvalid}`,
        form,
      );
      setCommitted(data);
      message.success(
        spec.kind === "opening_stock"
          ? `已导入 ${data.created_batches} 个批次，快照 ${data.snapshot_version}`
          : `已写入：新建 ${data.created}，更新 ${data.updated}`,
      );
    } catch (error) {
      message.error((error as Error).message || "提交失败");
    } finally {
      setBusy(null);
    }
  };

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      {KIND_HAZARD[spec.kind] ? (
        <Alert type="error" showIcon message="这一步会改动库存四量并重建快照" description={KIND_HAZARD[spec.kind]} />
      ) : null}

      {!allowed ? (
        <Alert
          type="warning"
          showIcon
          message={`当前账号没有这个导入的权限（需要 ${permission}）`}
          description="可以下载模板与查看规格，但不能预览或提交。需要导入请联系对应部门主管。"
        />
      ) : null}

      <Card size="small" title="文件格式">
        <Descriptions size="small" column={2} style={{ marginBottom: 8 }}>
          <Descriptions.Item label="唯一键">
            <Text code>{spec.key.join(" + ")}</Text>
          </Descriptions.Item>
          <Descriptions.Item label="单次上限">2000 行（超了请拆文件）</Descriptions.Item>
          <Descriptions.Item label="说明" span={2}>
            <Text type="secondary">{spec.note}</Text>
          </Descriptions.Item>
        </Descriptions>
        <Table<SpecColumn>
          size="small"
          rowKey="name"
          dataSource={spec.columns}
          pagination={false}
          columns={[
            { title: "列名", dataIndex: "name", width: 160, render: (value: string) => <Text code>{value}</Text> },
            { title: "含义", dataIndex: "label", width: 140 },
            {
              title: "必填",
              dataIndex: "required",
              width: 70,
              render: (value: boolean) => (value ? <Tag color="red">必填</Tag> : <Text type="secondary">可空</Text>),
            },
            {
              title: "类型",
              dataIndex: "kind",
              width: 110,
              render: (value: string, row) =>
                value === "enum" ? (
                  <Tag>{row.choices.join(" / ")}</Tag>
                ) : (
                  <Text type="secondary">{KIND_TEXT[value] || value}</Text>
                ),
            },
            { title: "示例", dataIndex: "example", render: (value: string) => value || "—" },
          ]}
        />
        <Space style={{ marginTop: 8 }}>
          <Button
            icon={<DownloadOutlined />}
            onClick={() =>
              downloadCsv(`/imports/template/${spec.kind}`, `import_${spec.kind}_template.csv`).catch((error) =>
                message.error((error as Error).message || "模板下载失败"),
              )
            }
          >
            下载模板
          </Button>
          <Text type="secondary" style={{ fontSize: 12 }}>
            模板带一行示例；表头必须保留，列顺序可以调整。
          </Text>
        </Space>
      </Card>

      <Card size="small" title="上传与提交">
        <Upload.Dragger
          maxCount={1}
          disabled={!allowed}
          beforeUpload={(next) => {
            setFile(next);
            setPreview(null);
            setCommitted(null);
            void doPreview(next);
            return false;
          }}
          onRemove={() => {
            setFile(null);
            setPreview(null);
            setCommitted(null);
          }}
          showUploadList={false}
        >
          <p className="ant-upload-drag-icon">
            <InboxOutlined />
          </p>
          <p className="ant-upload-text">点击或拖拽 CSV 到此处，立即预览</p>
          <p className="ant-upload-hint">UTF-8 / GB18030 / 带 BOM 的 Excel 另存 CSV 都可以</p>
        </Upload.Dragger>

        {file ? (
          <Space style={{ marginTop: 12 }} wrap>
            <Text>
              已选：<Text strong>{file.name}</Text>
            </Text>
            <Button size="small" onClick={() => void doPreview(file)} loading={busy === "preview"}>
              重新预览
            </Button>
            <Space size={4}>
              <Switch size="small" checked={skipInvalid} onChange={setSkipInvalid} />
              <Text style={{ fontSize: 12 }}>跳过错误行（默认全对才导）</Text>
            </Space>
            <Popconfirm
              title="确认写入？"
              description={spec.kind === "opening_stock" ? "会改动库存并重建快照，不可撤销。" : "提交后可在导入记录里查到源文件。"}
              onConfirm={doCommit}
              disabled={!preview?.valid}
            >
              <Button
                type="primary"
                icon={<UploadOutlined />}
                disabled={!allowed || !preview?.valid}
                loading={busy === "commit"}
              >
                提交导入
              </Button>
            </Popconfirm>
          </Space>
        ) : null}

        {preview ? (
          <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
            <Col span={6}>
              <Statistic title="总行数" value={preview.total} />
            </Col>
            <Col span={6}>
              <Statistic title="可导入" value={preview.valid} valueStyle={{ color: "#3f8600" }} />
            </Col>
            <Col span={6}>
              <Statistic
                title="有问题"
                value={preview.invalid}
                valueStyle={{ color: preview.invalid ? "#cf1322" : undefined }}
              />
            </Col>
            <Col span={6}>
              <Statistic title="状态" value={preview.ready ? "可以提交" : "需要修正"} />
            </Col>
          </Row>
        ) : null}

        {preview?.warnings?.length ? (
          <Alert
            type="warning"
            showIcon
            style={{ marginTop: 12 }}
            message={`${preview.warnings.length} 条提醒（不拦，但建议看一眼）`}
            description={
              <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>
                {preview.warnings.slice(0, 8).map((item) => (
                  <li key={`${item.row}-${item.column}`}>
                    第 {item.row} 行 · {item.column}：{item.reason}
                  </li>
                ))}
              </ul>
            }
          />
        ) : null}

        {preview?.errors?.length ? (
          <Table
            size="small"
            style={{ marginTop: 12 }}
            rowKey={(row) => `${row.row}-${row.column}-${row.reason}`}
            dataSource={preview.errors}
            pagination={{ pageSize: 10, size: "small" }}
            columns={[
              { title: "行号", dataIndex: "row", width: 70 },
              { title: "列", dataIndex: "column", width: 150 },
              { title: "值", dataIndex: "value", width: 160, render: (value: string) => <Text code>{value}</Text> },
              { title: "原因", dataIndex: "reason" },
            ]}
          />
        ) : null}

        {committed ? (
          <Alert
            type="success"
            showIcon
            style={{ marginTop: 12 }}
            message="导入完成"
            description={
              <Space direction="vertical" size={2}>
                <Text style={{ fontSize: 12 }}>
                  新建 {committed.created} · 更新 {committed.updated} · 跳过 {committed.skipped} · 源文件{" "}
                  <Text code>{committed.source_file}</Text>
                </Text>
                {committed.created_batches !== undefined ? (
                  <Text style={{ fontSize: 12 }}>
                    批次 {committed.created_batches} 个 · 分段 {committed.created_segments} 条 · 数量{" "}
                    {committed.qty_total} · 金额 {committed.amount_total} · 快照{" "}
                    <Text code>{committed.snapshot_version}</Text>
                  </Text>
                ) : null}
              </Space>
            }
          />
        ) : null}
      </Card>
    </Space>
  );
}
