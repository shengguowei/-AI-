import {
  Alert,
  Button,
  Card,
  Divider,
  Empty,
  Form,
  Input,
  InputNumber,
  List,
  Modal,
  Select,
  Space,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import { useEffect, useState } from "react";
import {
  ApiError,
  AgentOutput,
  RevisionItem,
  RevisionOp,
  fetchRevisionDiff,
  listRevisions,
  submitRevision,
} from "../api/client";
import { ErrorState } from "./StateViews";

const { Text, Paragraph } = Typography;

/**
 * 人工修订面板。
 *
 * 设计上刻意不让用户「直接改 JSON」：每个改动都对应一个后端认可的 op，
 * 这样后端才能审：改数有没有依据、删证据有没有说明、改完还符不符合七段式。
 */
export function RevisionPanel(props: {
  open: boolean;
  runId: string | null;
  output: AgentOutput | null;
  onClose: () => void;
  onApplied: (output: AgentOutput) => void;
}) {
  const { open, runId, output } = props;
  const [current, setCurrent] = useState(0);
  const [history, setHistory] = useState<RevisionItem[]>([]);
  const [submitError, setSubmitError] = useState<unknown | null>(null);
  const [reason, setReason] = useState("");
  const [saving, setSaving] = useState(false);

  const [conclusion, setConclusion] = useState("");
  const [note, setNote] = useState("");
  const [confirmText, setConfirmText] = useState("");
  const [risks, setRisks] = useState<{ type: string; detail: string; impact: string }[]>([]);
  const [actionEdits, setActionEdits] = useState<Record<number, { qty?: number; action?: string }>>({});
  const [removedActions, setRemovedActions] = useState<Record<number, string>>({});
  const [newAction, setNewAction] = useState<{ action: string; qty?: number; action_type: string }>({
    action: "",
    action_type: "manual_adjust",
  });
  const [evidence, setEvidence] = useState<{ claim: string; value?: number; basis: string }>({ claim: "", basis: "" });

  const reload = async () => {
    if (!runId) return;
    const res = await listRevisions(runId);
    setCurrent(res.data.current_revision);
    setHistory(res.data.items.slice().reverse());
  };

  useEffect(() => {
    if (!open || !runId) return;
    setReason("");
    setActionEdits({});
    setRemovedActions({});
    setRisks([]);
    setNewAction({ action: "", action_type: "manual_adjust" });
    setEvidence({ claim: "", basis: "" });
    setConclusion(output?.conclusion || "");
    reload().catch(() => message.error("读取修订历史失败"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, runId]);

  const collectOps = (): RevisionOp[] => {
    const ops: RevisionOp[] = [];
    if (output && conclusion.trim() && conclusion.trim() !== output.conclusion.trim()) {
      ops.push({ op: "set_conclusion", value: { conclusion: conclusion.trim() } });
    }
    Object.entries(actionEdits).forEach(([index, patch]) => {
      const value: Record<string, unknown> = { index: Number(index) };
      if (patch.qty !== undefined && patch.qty !== null) value.qty = patch.qty;
      if (patch.action) value.action = patch.action;
      if (Object.keys(value).length > 1) ops.push({ op: "update_action", value });
    });
    Object.entries(removedActions).forEach(([index, note]) => {
      if (note.trim().length >= 2) ops.push({ op: "remove_action", value: { index: Number(index), note: note.trim() } });
    });
    if (newAction.action.trim()) {
      ops.push({
        op: "add_action",
        value: {
          action: newAction.action.trim(),
          qty: newAction.qty ?? null,
          action_type: newAction.action_type,
          priority: 2,
        },
      });
    }
    if (confirmText.trim()) ops.push({ op: "add_human_confirm", value: { text: confirmText.trim() } });
    risks.forEach((risk) => {
      if (risk.detail.trim()) ops.push({ op: "add_risk", value: risk });
    });
    if (note.trim()) ops.push({ op: "annotate", value: { text: note.trim() } });
    if (evidence.claim.trim()) {
      ops.push({
        op: "add_evidence",
        value: {
          claim: evidence.claim.trim(),
          value: evidence.value ?? null,
          basis: evidence.basis.trim(),
          source_table: "manual_entry",
        },
      });
    }
    return ops;
  };

  const submit = async () => {
    if (!runId) return;
    const ops = collectOps();
    if (ops.length === 0) {
      message.warning("没有检测到任何改动");
      return;
    }
    if (reason.trim().length < 8) {
      message.warning("修订理由至少 8 个字，便于事后追溯");
      return;
    }
    setSaving(true);
    setSubmitError(null);
    try {
      const res = await submitRevision(runId, { reason: reason.trim(), expected_revision: current, ops });
      message.success(`修订 r${res.data.revision_no} 已生效`);
      props.onApplied(res.data.output);
      props.onClose();
    } catch (error) {
      // 409 版本冲突是最常见的一种失败：别人先提交了，你的 expected_revision 已过期。
      // 只弹 toast 的话用户根本不知道该重读还是该丢弃自己刚填的内容，所以留在弹窗里。
      setSubmitError(error);
      if (error instanceof ApiError) {
        message.error(`[${error.code}] ${error.message}`);
        if (error.code === "WH-409-VERSION_CONFLICT") reload().catch(() => undefined);
      } else {
        message.error("提交失败");
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      open={open}
      title={
        <Space>
          <span>人工修订</span>
          <Tag color="blue">当前 r{current}</Tag>
          <Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
            原始输出不可变，每次修改都会生成新版本
          </Text>
        </Space>
      }
      width={920}
      onCancel={props.onClose}
      footer={
        <Space>
          <Button onClick={props.onClose}>取消</Button>
          <Button type="primary" loading={saving} onClick={submit}>
            提交修订
          </Button>
        </Space>
      }
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="修订不是覆盖：系统会保存修改前后完整快照，重新过七段式校验，并作废受影响的审批单要求重签。"
      />
      {submitError ? <ErrorState error={submitError} compact onRetry={() => setSubmitError(null)} /> : null}
      <Tabs
        items={[
          {
            key: "conclusion",
            label: "结论与备注",
            children: (
              <Form layout="vertical">
                <Form.Item label="结论（改数字前请先确认口径，系统不会替你重算）">
                  <Input.TextArea rows={5} value={conclusion} onChange={(event) => setConclusion(event.target.value)} />
                </Form.Item>
                <Form.Item label="人工备注（追加到输出 extra.manual_notes）">
                  <Input.TextArea
                    rows={2}
                    value={note}
                    placeholder="例如：业务侧已核对数值，无需重算"
                    onChange={(event) => setNote(event.target.value)}
                  />
                </Form.Item>
                <Form.Item label="追加待人工确认项">
                  <Input
                    value={confirmText}
                    placeholder="例如：确认 800 件的采购价是否仍为 26 USD"
                    onChange={(event) => setConfirmText(event.target.value)}
                  />
                </Form.Item>
                <Form.Item label="补充风险与缺失">
                  <Space direction="vertical" style={{ width: "100%" }}>
                    {risks.map((risk, index) => (
                      <Space.Compact key={index} style={{ width: "100%" }}>
                        <Input
                          style={{ width: 140 }}
                          value={risk.type}
                          placeholder="类型"
                          onChange={(event) => {
                            const next = [...risks];
                            next[index] = { ...next[index], type: event.target.value };
                            setRisks(next);
                          }}
                        />
                        <Input
                          value={risk.detail}
                          placeholder="问题描述"
                          onChange={(event) => {
                            const next = [...risks];
                            next[index] = { ...next[index], detail: event.target.value };
                            setRisks(next);
                          }}
                        />
                        <Input
                          value={risk.impact}
                          placeholder="影响"
                          onChange={(event) => {
                            const next = [...risks];
                            next[index] = { ...next[index], impact: event.target.value };
                            setRisks(next);
                          }}
                        />
                        <Button onClick={() => setRisks(risks.filter((_, i) => i !== index))}>删</Button>
                      </Space.Compact>
                    ))}
                    <Button size="small" onClick={() => setRisks([...risks, { type: "manual", detail: "", impact: "" }])}>
                      添加一条
                    </Button>
                  </Space>
                </Form.Item>
              </Form>
            ),
          },
          {
            key: "actions",
            label: `动作（${output?.actions.length ?? 0}）`,
            children: (
              <Space direction="vertical" style={{ width: "100%" }} size="middle">
                {(output?.actions || []).map((action, index) => (
                  <Card key={index} size="small" style={{ background: "var(--wb-surface-2)" }}>
                    <Space direction="vertical" style={{ width: "100%" }}>
                      <Space>
                        <Tag>{action.priority}</Tag>
                        <Text strong>{action.action}</Text>
                        {action.action_id ? <Text type="secondary">#{action.action_id.slice(-6)}</Text> : null}
                        <Tag color={action.status === "executed" ? "red" : "default"}>{action.status}</Tag>
                      </Space>
                      <Space>
                        <span>数量</span>
                        <InputNumber
                          min={0}
                          value={actionEdits[index]?.qty ?? action.qty ?? undefined}
                          onChange={(value) =>
                            setActionEdits({ ...actionEdits, [index]: { ...actionEdits[index], qty: value ?? undefined } })
                          }
                        />
                        {action.arrival_date ? <Text type="secondary">到货 {action.arrival_date}</Text> : null}
                        <Input
                          style={{ width: 240 }}
                          placeholder="改写动作描述（可选）"
                          value={actionEdits[index]?.action ?? ""}
                          onChange={(event) =>
                            setActionEdits({ ...actionEdits, [index]: { ...actionEdits[index], action: event.target.value } })
                          }
                        />
                      </Space>
                      <Space>
                        <Input
                          style={{ width: 320 }}
                          placeholder="删除原因（必填，至少 2 字）"
                          value={removedActions[index] || ""}
                          onChange={(event) => setRemovedActions({ ...removedActions, [index]: event.target.value })}
                        />
                        <Button
                          danger
                          size="small"
                          disabled={action.status === "executed"}
                          onClick={() => {
                            if ((removedActions[index] || "").trim().length < 2) {
                              message.warning("请先填写删除原因");
                              return;
                            }
                            message.info("已标记删除，提交后生效");
                          }}
                        >
                          标记删除
                        </Button>
                      </Space>
                    </Space>
                  </Card>
                ))}
                <Divider style={{ margin: "8px 0" }} />
                <Space>
                  <Input
                    style={{ width: 320 }}
                    placeholder="新增动作，例如：联系供应商确认可否分批提货"
                    value={newAction.action}
                    onChange={(event) => setNewAction({ ...newAction, action: event.target.value })}
                  />
                  <Select
                    style={{ width: 180 }}
                    value={newAction.action_type}
                    onChange={(value) => setNewAction({ ...newAction, action_type: value })}
                    options={[
                      { value: "manual_adjust", label: "人工处置" },
                      { value: "purchase_request", label: "采购申请" },
                      { value: "transfer_request", label: "调拨申请" },
                    ]}
                  />
                  <InputNumber
                    placeholder="数量"
                    value={newAction.qty}
                    onChange={(value) => setNewAction({ ...newAction, qty: value ?? undefined })}
                  />
                </Space>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  新增动作会生成新的审批单；改动已落库的动作会作废原审批单，需重新审批。
                </Text>
              </Space>
            ),
          },
          {
            key: "evidence",
            label: "补充证据",
            children: (
              <Form layout="vertical">
                <Alert
                  type="warning"
                  showIcon
                  style={{ marginBottom: 12 }}
                  message="人工添加的证据必须写明依据，否则无法与模型推断区分——这是审计要求，不是可选项。"
                />
                <Form.Item label="结论陈述">
                  <Input
                    value={evidence.claim}
                    placeholder="例如：供应商确认可提前 3 天发货"
                    onChange={(event) => setEvidence({ ...evidence, claim: event.target.value })}
                  />
                </Form.Item>
                <Form.Item label="数值（可选，填了就进证据表）">
                  <InputNumber
                    value={evidence.value}
                    onChange={(value) => setEvidence({ ...evidence, value: value ?? undefined })}
                  />
                </Form.Item>
                <Form.Item label="依据（必填）">
                  <Input.TextArea
                    rows={2}
                    value={evidence.basis}
                    placeholder="例如：2026-10-29 供应商邮件回复"
                    onChange={(event) => setEvidence({ ...evidence, basis: event.target.value })}
                  />
                </Form.Item>
              </Form>
            ),
          },
          {
            key: "history",
            label: `修订历史（${history.length}）`,
            children:
              history.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有人工修订" />
              ) : (
                <List
                  size="small"
                  dataSource={history}
                  renderItem={(item) => (
                    <List.Item>
                      <Space direction="vertical" style={{ width: "100%" }}>
                        <Space>
                          <Tag color="blue">r{item.revision_no}</Tag>
                          <Text strong>{item.editor_id}</Text>
                          <Tag>{item.editor_role}</Tag>
                          <Text type="secondary">{new Date(item.created_at).toLocaleString()}</Text>
                          <Tag color={item.status === "applied" ? "green" : "red"}>{item.status}</Tag>
                        </Space>
                        <Paragraph style={{ margin: 0 }} type="secondary">
                          {item.reason}
                        </Paragraph>
                        <Space wrap>
                          {item.diff_summary.map((diff, index) => (
                            <Tag key={index}>{diff.op}</Tag>
                          ))}
                        </Space>
                        <Button
                          size="small"
                          type="link"
                          onClick={async () => {
                            if (!runId) return;
                            const res = await fetchRevisionDiff(runId, item.revision_no - 1, item.revision_no);
                            Modal.info({
                              title: `r${item.revision_no} 变更详情`,
                              width: 720,
                              content: (
                                <pre className="json-block" style={{ maxHeight: 420 }}>
                                  {JSON.stringify(res.data.changes, null, 2)}
                                </pre>
                              ),
                            });
                          }}
                        >
                          查看该版本 diff
                        </Button>
                      </Space>
                    </List.Item>
                  )}
                />
              ),
          },
        ]}
      />
      <Divider style={{ margin: "8px 0 12px" }} />
      <Form layout="vertical">
        <Form.Item
          label="修订理由（必填，至少 8 字）"
          required
          validateStatus={reason.length > 0 && reason.trim().length < 8 ? "error" : undefined}
          help={reason.length > 0 && reason.trim().length < 8 ? "太短了，事后没人看得懂为什么改" : undefined}
        >
          <Input.TextArea
            rows={2}
            value={reason}
            placeholder="例如：与采购确认后修正到货时间，原结论未考虑供应商提前发货"
            onChange={(event) => setReason(event.target.value)}
          />
        </Form.Item>
      </Form>
    </Modal>
  );
}
