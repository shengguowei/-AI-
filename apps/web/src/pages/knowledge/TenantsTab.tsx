import { useState } from "react";
import { Button, Card, Form, Input, Modal, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import { fetchData, postData } from "../../api/client";
import { ErrorState, LoadingState } from "../../components/StateViews";
import { useAuth } from "../../auth/AuthProvider";
import { useAsync } from "../../hooks/useAsync";
import type { KbTenantRow } from "./constants";

const { Text } = Typography;

/**
 * Tab 3 租户管理：仅多租户模式渲染（显隐由 /meta 的 rag_multi_tenant 驱动，
 * 由 KnowledgePage 决定，这里不做第二次判断——显隐逻辑放一处）。
 *
 * 文案要点：租户编码即数据边界（kb_* 行的 tenant_id），创建后不可改编码；
 * 编码缺省自动分配 TN-xxxx，手工指定时系统自动补前缀并转大写——409 与 400
 * 的文案分开，一个是"已存在"，一个是"字符不合法"。
 */

export default function TenantsTab() {
  const { has } = useAuth();
  const canAdmin = has("knowledge:admin");
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [form] = Form.useForm();

  const state = useAsync<{ items: KbTenantRow[] }>(() => fetchData<{ items: KbTenantRow[] }>("/knowledge/tenants"), []);

  const submit = async () => {
    const values = await form.validateFields();
    setBusy(true);
    try {
      await postData("/knowledge/tenants", {
        name: values.name,
        ...(values.code?.trim() ? { code: values.code.trim() } : {}),
        ...(values.member_user_id?.trim() ? { member_user_id: values.member_user_id.trim() } : {}),
      });
      message.success("租户已创建");
      form.resetFields();
      setOpen(false);
      state.reload();
    } catch (error) {
      const err = error as { status?: number; message?: string };
      if (err.status === 409) {
        message.error("租户编码已存在");
        return;
      }
      if (err.status === 400) {
        message.error(err.message || "租户编码只允许字母、数字与连字符");
        return;
      }
      message.error(err.message || "创建失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap>
          <Tooltip title={canAdmin ? undefined : "需要租户管理权限（knowledge:admin）"}>
            <Button type="primary" icon={<PlusOutlined />} disabled={!canAdmin} onClick={() => setOpen(true)}>
              新建租户
            </Button>
          </Tooltip>
          <Button onClick={() => state.reload()}>刷新</Button>
          <Text type="secondary" style={{ fontSize: 12 }}>
            租户编码即数据边界（kb_* 行的 tenant_id），创建后不可改编码
          </Text>
        </Space>
      </Card>

      {state.error ? <ErrorState error={state.error} onRetry={state.reload} /> : null}
      {state.loading && !state.data ? <LoadingState rows={3} /> : null}

      {state.data ? (
        <Table<KbTenantRow>
          size="small"
          rowKey="code"
          dataSource={state.data.items}
          pagination={false}
          columns={[
            { title: "编码", dataIndex: "code", width: 140 },
            { title: "名称", dataIndex: "name" },
            {
              title: "隔离方式",
              dataIndex: "isolation",
              width: 120,
              render: (value: string) => <Tag>{value === "logical" ? "逻辑隔离" : value}</Tag>,
            },
            {
              title: "状态",
              dataIndex: "status",
              width: 100,
              render: (value: string) =>
                value === "active" ? <Tag color="green">启用</Tag> : <Tag color="red">停用</Tag>,
            },
            {
              title: "创建时间",
              dataIndex: "created_at",
              width: 160,
              render: (value: string) => (value ? value.replace("T", " ").slice(0, 16) : "—"),
            },
          ]}
        />
      ) : null}

      <Modal
        title="新建租户"
        open={open}
        onCancel={() => {
          form.resetFields();
          setOpen(false);
        }}
        onOk={submit}
        okText="创建"
        confirmLoading={busy}
        destroyOnClose
      >
        <Form form={form} layout="vertical">
          <Form.Item
            name="name"
            label="名称"
            rules={[{ required: true, min: 2, max: 128, message: "名称 2–128 字符" }]}
          >
            <Input placeholder="如：华南事业部" />
          </Form.Item>
          <Form.Item
            name="code"
            label="编码（选填，缺省自动分配 TN-xxxx）"
            extra="只允许字母、数字与连字符；系统自动补 TN- 前缀并转大写。创建后不可改。"
          >
            <Input placeholder="如 TN-0001（可留空自动分配）" maxLength={16} />
          </Form.Item>
          <Form.Item name="member_user_id" label="初始成员 user_id（选填）" extra="作为初始 owner 写入成员表；多租户模式下非成员用户无法访问该租户。">
            <Input placeholder="ULID" maxLength={64} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
