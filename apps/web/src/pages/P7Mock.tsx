import { useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Descriptions,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState } from "../components/StateViews";
import { JsonBlock } from "../components/ui";

const { Text } = Typography;

export default function P7Mock() {
  const [datasets, setDatasets] = useState<any>(null);
  const [clock, setClock] = useState<any>(null);
  const [faults, setFaults] = useState<any[]>([]);
  const [scenarios, setScenarios] = useState<any[]>([]);
  const [scenarioResult, setScenarioResult] = useState<any>(null);
  const [invariants, setInvariants] = useState<any[]>([]);
  const [target, setTarget] = useState<string>(dayjs().format("YYYY-MM-DD"));
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState<unknown | null>(null);

  const load = () => {
    setLoadError(null);
    Promise.all([
      api.get<any>("/mock/datasets"),
      api.get<any>("/mock/clock"),
      api.get<any>("/mock/faults"),
      api.get<any[]>("/mock/scenarios"),
    ])
      .then(([datasetRes, clockRes, faultRes, scenarioRes]) => {
        setDatasets(datasetRes.data);
        setClock(clockRes.data);
        setFaults(faultRes.data.faults);
        setScenarios(scenarioRes.data);
        setTarget(clockRes.data.today);
      })
      .catch((error) => {
        setLoadError(error);
        message.error(error.message);
      });
  };

  useEffect(load, []);

  const reset = async (dataset: string) => {
    setBusy(true);
    try {
      const res = await api.post<any>("/mock/reset", { dataset });
      message.success(`已重置为 ${dataset}，首版快照 ${res.meta.snapshot_version}`);
      load();
    } catch (error: any) {
      message.error(`${error.code}：${error.message}`);
    } finally {
      setBusy(false);
    }
  };

  const advance = async () => {
    setBusy(true);
    try {
      const res = await api.put<any>("/mock/clock", { target: `${target}T08:00:00Z`, mode: "replay", step_days: 1 });
      message.success(`推进 ${res.data.advanced_days} 天，重放 ${res.data.events_applied} 个事件，生成 ${res.data.snapshots_created} 张快照`);
      load();
    } catch (error: any) {
      message.error(`${error.code}：${error.message}`);
    } finally {
      setBusy(false);
    }
  };

  const toggleFault = async (code: string, enabled: boolean) => {
    const next = faults.map((item) => (item.code === code ? { ...item, enabled } : item));
    setFaults(next);
    try {
      // 必须整体提交：后端只更新传入项，漏传的那条会保持原状态
      const res = await api.put<any>("/mock/faults", {
        faults: next.map((item) => ({ code: item.code, enabled: !!item.enabled, params: item.params || {} })),
      });
      message.success(`已注入 ${res.data.applied?.length ?? 0} 项故障（数据层生效）`);
    } catch (error: any) {
      message.error(`${error.code}：${error.message}`);
    }
  };

  const runScenario = async (id: string) => {
    setBusy(true);
    try {
      const res = await api.post<any>(`/mock/scenarios/${id}/run`);
      setScenarioResult(res.data);
      message[res.data.passed ? "success" : "error"](`${id} ${res.data.passed ? "通过" : "失败"}`);
      load();
    } catch (error: any) {
      message.error(`${error.code}：${error.message}`);
    } finally {
      setBusy(false);
    }
  };

  const checkInvariants = async () => {
    try {
      const res = await api.post<any>("/mock/invariants/check");
      setInvariants(res.data.results);
      message[res.data.all_ok ? "success" : "error"](res.data.all_ok ? "不变量全部通过" : "存在不变量失败");
    } catch (error: any) {
      message.error(`${error.code}：${error.message}`);
    }
  };

  return (
    <div>
      <PageTitle
        title="P7 Mock 控制台（仿真世界）"
        desc="时间旅行不是改日期字段，而是逐日重放收货/出库事件并重建快照；故障注入在数据层，不在页面层伪造。"
      />

      {loadError ? <ErrorState error={loadError} onRetry={load} /> : null}

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={10}>
          <Card size="small" title="数据集">
            <Space direction="vertical" style={{ width: "100%" }}>
              <Space wrap>
                {(datasets?.available || []).map((name: string) => (
                  <Button key={name} size="small" loading={busy} onClick={() => reset(name)}>
                    重置 {name}
                  </Button>
                ))}
                <Button size="small" type="primary" loading={busy} onClick={() => reset("all")}>
                  全部重置
                </Button>
              </Space>
              <Descriptions size="small" column={1}>
                <Descriptions.Item label="当前时钟">{clock?.now?.replace("T", " ").slice(0, 19)}</Descriptions.Item>
                <Descriptions.Item label="随机种子">{datasets?.seed}</Descriptions.Item>
                <Descriptions.Item label="激活数据集">
                  {(datasets?.active || []).map((item: any) => item.name).join("、") || "—"}
                </Descriptions.Item>
              </Descriptions>
            </Space>
          </Card>
        </Col>
        <Col xs={24} lg={14}>
          <Card size="small" title="时间旅行（逐日重放 + 生成快照）">
            <Space wrap>
              <DatePicker
                value={dayjs(target)}
                onChange={(value) => setTarget(value ? value.format("YYYY-MM-DD") : target)}
                allowClear={false}
              />
              <Button type="primary" loading={busy} onClick={advance}>
                推进到该日期
              </Button>
              <Text type="secondary" style={{ fontSize: 12 }}>
                回放会真实产生出库流水、收货入库与每日快照
              </Text>
            </Space>
          </Card>
          <Card size="small" title="故障注入（7 类，数据层生效）" style={{ marginTop: 12 }}>
            <Space direction="vertical" style={{ width: "100%" }}>
              {faults.map((item) => (
                <div key={item.code} style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <Space>
                    <Tag>{item.code}</Tag>
                    <Text style={{ fontSize: 12 }}>{item.label}</Text>
                  </Space>
                  <Switch size="small" checked={item.enabled} onChange={(checked) => toggleFault(item.code, checked)} />
                </div>
              ))}
              <Text type="secondary" style={{ fontSize: 12 }}>
                故障会把数据写成"脏的"（短装/晚到/错放/预留泄漏/重复入库/负库存/跨系统不同步），用来验证 Agent 是否说谎。
              </Text>
            </Space>
          </Card>
        </Col>
      </Row>

      <Card
        size="small"
        title="业务场景（C1–C12，与 make verify 同一份 YAML）"
        style={{ marginTop: 12 }}
        extra={
          <Button size="small" onClick={checkInvariants}>
            检查不变量
          </Button>
        }
        styles={{ body: { padding: 0 } }}
      >
        <Table
          size="small"
          rowKey="id"
          dataSource={scenarios}
          pagination={false}
          columns={[
            { title: "场景", dataIndex: "id", width: 230 },
            { title: "说明", dataIndex: "name" },
            { title: "用例", dataIndex: "case", width: 120 },
            {
              title: "操作",
              width: 90,
              render: (_: unknown, row: any) => (
                <Button type="link" size="small" style={{ padding: 0, height: "auto" }} onClick={() => runScenario(row.id)}>
                  运行
                </Button>
              ),
            },
          ]}
        />
      </Card>

      {scenarioResult ? (
        <Card size="small" title={`场景结果：${scenarioResult.id} ${scenarioResult.passed ? "PASS" : "FAIL"}`} style={{ marginTop: 12 }} styles={{ body: { padding: 0 } }}>
          <Alert
            style={{ margin: 12 }}
            type={scenarioResult.passed ? "success" : "error"}
            showIcon
            message={scenarioResult.passed ? "全部断言通过" : scenarioResult.failure}
          />
          <Table
            size="small"
            rowKey={(row: any, index) => `${row.path}-${index}`}
            dataSource={scenarioResult.checks}
            pagination={{ pageSize: 8 }}
            columns={[
              { title: "步骤", dataIndex: "step", width: 100 },
              { title: "断言路径", dataIndex: "path" },
              {
                title: "结果",
                dataIndex: "passed",
                width: 90,
                render: (value: boolean) => (value ? <Tag color="green">PASS</Tag> : <Tag color="red">FAIL</Tag>),
              },
              { title: "实际值", dataIndex: "actual", width: 160, render: (value: unknown) => <Text style={{ fontSize: 12 }}>{String(value)}</Text> },
              { title: "说明", dataIndex: "detail", width: 220 },
            ]}
          />
        </Card>
      ) : null}

      {invariants.length ? (
        <Card size="small" title="不变量检查（I1–I6）" style={{ marginTop: 12 }}>
          <Table
            size="small"
            rowKey="code"
            dataSource={invariants}
            pagination={false}
            columns={[
              { title: "编号", dataIndex: "code", width: 190 },
              { title: "含义", dataIndex: "name" },
              {
                title: "结果",
                dataIndex: "ok",
                width: 90,
                render: (value: boolean) => (value ? <Tag color="green">通过</Tag> : <Tag color="red">失败</Tag>),
              },
              { title: "明细", dataIndex: "detail", render: (value: unknown) => <span className="mono">{JSON.stringify(value)}</span> },
            ]}
          />
        </Card>
      ) : null}
    </div>
  );
}
