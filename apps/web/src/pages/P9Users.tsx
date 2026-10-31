import { useCallback, useMemo, useState } from "react";
import {
  Alert,
  App as AntApp,
  Button,
  Card,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { PlusOutlined, ReloadOutlined, SafetyOutlined, SearchOutlined } from "@ant-design/icons";
import { api, type DeptSummary, type RoleSummary, type UserRow } from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { ErrorState, LoadingState } from "../components/StateViews";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 用户管理。
 *
 * 这里刻意保留后端强制校验（`user:manage`），没有跟着"菜单级隔离"一起简化：
 * 账号管理是权限体系的根，如果这个页面只是靠前端隐藏，任何人打开 DevTools
 * 把按钮的 disabled 去掉就能给自己开一个管理员账号，前面所有部门划分都白做。
 */

type FormValues = {
  username: string;
  display_name: string;
  password: string;
  dept_code: string;
  role_code: string;
  email?: string;
  must_change_password: boolean;
};

export default function P9Users() {
  const { profile } = useAuth();
  const { message, modal } = AntApp.useApp();
  const [deptFilter, setDeptFilter] = useState<string | undefined>();
  const [keyword, setKeyword] = useState("");
  const [editing, setEditing] = useState<UserRow | null>(null);
  const [creating, setCreating] = useState(false);
  const [form] = Form.useForm<FormValues>();
  const [submitting, setSubmitting] = useState(false);
  const [issued, setIssued] = useState<{ username: string; password: string } | null>(null);

  const load = useCallback(async () => {
    const query = new URLSearchParams();
    if (deptFilter) query.set("dept_code", deptFilter);
    if (keyword.trim()) query.set("keyword", keyword.trim());
    const suffix = query.toString() ? `?${query.toString()}` : "";
    const [users, depts, roles] = await Promise.all([
      api.get<UserRow[]>(`/org/users${suffix}`),
      api.get<DeptSummary[]>("/org/departments"),
      api.get<RoleSummary[]>("/org/roles"),
    ]);
    return { users: users.data, depts: depts.data, roles: roles.data };
  }, [deptFilter, keyword]);

  const { data, error, loading, reload } = useAsync(load, [deptFilter, keyword]);

  const rolesByDept = useMemo(() => {
    const map = new Map<string, RoleSummary[]>();
    for (const role of data?.roles || []) {
      map.set(role.dept_code, [...(map.get(role.dept_code) || []), role]);
    }
    return map;
  }, [data?.roles]);

  const openCreate = () => {
    setCreating(true);
    form.resetFields();
    form.setFieldsValue({
      dept_code: profile?.dept.code,
      role_code: profile?.role.code,
      must_change_password: true,
      password: "Demo@2026",
    });
  };

  const openEdit = (row: UserRow) => {
    setEditing(row);
    form.setFieldsValue({
      username: row.username,
      display_name: row.display_name,
      dept_code: row.dept_code,
      role_code: row.role_code,
      email: row.email || undefined,
      must_change_password: row.must_change_password,
      password: "",
    });
  };

  const submitCreate = async () => {
    const values = await form.validateFields();
    setSubmitting(true);
    try {
      await api.post<UserRow>("/org/users", {
        username: values.username,
        display_name: values.display_name,
        password: values.password,
        dept_code: values.dept_code,
        role_code: values.role_code,
        email: values.email,
        must_change_password: values.must_change_password,
      });
      message.success(`已创建账号 ${values.username}`);
      setCreating(false);
      reload();
    } catch (caught) {
      message.error((caught as Error).message || "创建失败");
    } finally {
      setSubmitting(false);
    }
  };

  const submitEdit = async () => {
    if (!editing) return;
    const values = await form.validateFields();
    setSubmitting(true);
    try {
      await api.patch<UserRow>(`/org/users/${editing.user_id}`, {
        display_name: values.display_name,
        email: values.email,
        dept_code: values.dept_code,
        role_code: values.role_code,
      });
      message.success("已保存。若调整了部门或角色，该账号需要重新登录。");
      setEditing(null);
      reload();
    } catch (caught) {
      message.error((caught as Error).message || "保存失败");
    } finally {
      setSubmitting(false);
    }
  };

  const toggleStatus = async (row: UserRow) => {
    const next = row.status === "active" ? "disabled" : "active";
    try {
      await api.patch<UserRow>(`/org/users/${row.user_id}`, { status: next });
      message.success(next === "active" ? `已启用 ${row.username}` : `已停用 ${row.username}，其令牌立即失效`);
      reload();
    } catch (caught) {
      message.error((caught as Error).message || "操作失败");
    }
  };

  const resetPassword = (row: UserRow) => {
    modal.confirm({
      title: `重置 ${row.display_name}（${row.username}）的口令？`,
      content: "重置后该账号的所有登录令牌立即失效，且下次登录必须修改口令。",
      okText: "重置",
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          const response = await api.post<{ username: string; password: string }>(
            `/org/users/${row.user_id}/reset-password`,
            {},
          );
          setIssued({ username: response.data.username, password: response.data.password });
          reload();
        } catch (caught) {
          message.error((caught as Error).message || "重置失败");
        }
      },
    });
  };

  const removeUser = async (row: UserRow) => {
    try {
      await api.delete(`/org/users/${row.user_id}`);
      message.success(`已删除 ${row.username}`);
      reload();
    } catch (caught) {
      message.error((caught as Error).message || "删除失败");
    }
  };

  const deptOptions = (data?.depts || []).map((item) => ({ value: item.code, label: item.name }));

  return (
    <div>
      <Card
        size="small"
        title={
          <Space>
            <SafetyOutlined />
            账号与部门
            <Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
              共 {data?.users.length ?? 0} 个账号 · 每个账号绑定一个部门与一个角色
            </Text>
          </Space>
        }
        extra={
          <Space>
            <Select
              allowClear
              placeholder="按部门筛选"
              style={{ width: 140 }}
              value={deptFilter}
              onChange={(value) => setDeptFilter(value)}
              options={deptOptions}
            />
            <Input
              allowClear
              prefix={<SearchOutlined />}
              placeholder="账号或姓名"
              style={{ width: 170 }}
              onPressEnter={(event) => setKeyword((event.target as HTMLInputElement).value)}
              onChange={(event) => {
                if (!event.target.value) setKeyword("");
              }}
            />
            <Button icon={<ReloadOutlined />} onClick={reload} />
            <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
              新增账号
            </Button>
          </Space>
        }
      >
        {error ? (
          <ErrorState error={error} onRetry={reload} />
        ) : loading ? (
          <LoadingState rows={4} />
        ) : (
          <Table<UserRow>
            size="small"
            rowKey="user_id"
            dataSource={data?.users || []}
            pagination={{ pageSize: 12, hideOnSinglePage: true }}
            columns={[
              {
                title: "账号",
                dataIndex: "username",
                width: 130,
                render: (value: string, row) => (
                  <Space direction="vertical" size={0}>
                    <Text strong className="mono">
                      {value}
                    </Text>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {row.display_name}
                    </Text>
                  </Space>
                ),
              },
              { title: "部门", dataIndex: "dept_name", width: 100 },
              {
                title: "角色",
                dataIndex: "role_name",
                width: 120,
                render: (value: string, row) => (
                  <Tooltip title={row.role_code}>
                    <Tag bordered={false}>{value}</Tag>
                  </Tooltip>
                ),
              },
              {
                title: "状态",
                dataIndex: "status",
                width: 110,
                render: (value: string, row) => (
                  <Space size={4}>
                    <Tag color={value === "active" ? "green" : "default"}>{value === "active" ? "启用" : "停用"}</Tag>
                    {row.locked ? <Tag color="red">已锁定</Tag> : null}
                    {row.must_change_password ? (
                      <Tooltip title="下次登录必须修改口令">
                        <Tag color="gold">待改密</Tag>
                      </Tooltip>
                    ) : null}
                  </Space>
                ),
              },
              {
                title: "最近登录",
                dataIndex: "last_login_at",
                width: 160,
                render: (value: string | null) =>
                  value ? <Text style={{ fontSize: 12 }}>{new Date(value).toLocaleString("zh-CN")}</Text> : <Text type="secondary">从未登录</Text>,
              },
              {
                title: "失败次数",
                dataIndex: "failed_attempts",
                width: 84,
                render: (value: number) => (value > 0 ? <Text type="warning">{value}</Text> : <Text type="secondary">0</Text>),
              },
              {
                title: "操作",
                width: 210,
                render: (_, row) => (
                  <Space size={4} wrap>
                    <Button size="small" type="link" onClick={() => openEdit(row)}>
                      编辑
                    </Button>
                    <Button size="small" type="link" onClick={() => resetPassword(row)}>
                      重置口令
                    </Button>
                    <Button size="small" type="link" onClick={() => toggleStatus(row)}>
                      {row.status === "active" ? "停用" : "启用"}
                    </Button>
                    <Popconfirm
                      title="删除账号？"
                      description="该账号将无法再登录，历史审计记录保留。"
                      okText="删除"
                      okButtonProps={{ danger: true }}
                      onConfirm={() => removeUser(row)}
                    >
                      <Button size="small" type="link" danger>
                        删除
                      </Button>
                    </Popconfirm>
                  </Space>
                ),
              },
            ]}
          />
        )}
      </Card>

      <Alert
        style={{ marginTop: 12 }}
        type="info"
        showIcon
        message="部门与角色必须匹配"
        description="一个账号的角色必须属于它所在的部门：把仓储主管的角色分配给采购部账号会被后端拒绝。这是为了让「这个部门到底谁有权限」在审计时能被直接回答。"
      />

      <Modal
        open={creating || editing !== null}
        title={creating ? "新增账号" : `编辑 ${editing?.username ?? ""}`}
        onCancel={() => {
          setCreating(false);
          setEditing(null);
        }}
        onOk={creating ? submitCreate : submitEdit}
        confirmLoading={submitting}
        okText="保存"
        destroyOnClose
      >
        <Form form={form} layout="vertical" requiredMark={false} style={{ marginTop: 16 }}>
          <Form.Item name="username" label="登录账号" rules={[{ required: true, min: 3, message: "至少 3 位" }]}>
            <Input disabled={!creating} placeholder="小写字母/数字/下划线，例如 liuyang" />
          </Form.Item>
          <Form.Item name="display_name" label="姓名" rules={[{ required: true, message: "请输入姓名" }]}>
            <Input placeholder="例如 刘洋" />
          </Form.Item>
          <Form.Item noStyle shouldUpdate={(prev, next) => prev.dept_code !== next.dept_code}>
            {() => {
              const currentDept = form.getFieldValue("dept_code") as string | undefined;
              const deptRoles = rolesByDept.get(currentDept || "") || [];
              return (
                <>
                  <Form.Item name="dept_code" label="所属部门" rules={[{ required: true, message: "请选择部门" }]}>
                    <Select
                      options={deptOptions}
                      placeholder="选择部门"
                      onChange={(value) => {
                        // 部门一变，原来选的角色必然不匹配，直接清空逼用户重选，
                        // 比留在那里让后端返回 400 更友好
                        const options = rolesByDept.get(value) || [];
                        form.setFieldValue("role_code", options.length === 1 ? options[0].code : undefined);
                      }}
                    />
                  </Form.Item>
                  <Form.Item
                    name="role_code"
                    label="角色"
                    rules={[{ required: true, message: "请选择角色" }]}
                    extra={deptRoles.length ? `该部门可选：${deptRoles.map((item) => item.name).join(" / ")}` : "请先选择部门"}
                  >
                    <Select
                      placeholder="选择角色"
                      options={deptRoles.map((item) => ({ value: item.code, label: `${item.name}（${item.code}）` }))}
                    />
                  </Form.Item>
                </>
              );
            }}
          </Form.Item>
          {creating ? (
            <>
              <Form.Item
                name="password"
                label="初始口令"
                rules={[{ required: true, min: 8, message: "至少 8 位" }]}
                extra="需包含大写、小写、数字、符号中的至少三类"
              >
                <Input.Password placeholder="至少 8 位" />
              </Form.Item>
              <Form.Item name="must_change_password" label="首次登录强制改密" valuePropName="checked">
                <Switch />
              </Form.Item>
            </>
          ) : null}
          <Form.Item name="email" label="邮箱（可选）">
            <Input placeholder="name@company.com" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        open={issued !== null}
        title="新口令已生成"
        onCancel={() => setIssued(null)}
        onOk={() => setIssued(null)}
        okText="我已记下"
        cancelButtonProps={{ style: { display: "none" } }}
      >
        <Alert
          type="warning"
          showIcon
          message="这个口令只显示这一次"
          description="数据库里只有哈希，关掉窗口后就再也查不回来了。请立即转交给本人，并提醒其首次登录后修改。"
          style={{ marginBottom: 12 }}
        />
        <p>
          账号 <Text strong className="mono">{issued?.username}</Text>
        </p>
        <p>
          新口令 <Text strong copyable className="mono">{issued?.password}</Text>
        </p>
      </Modal>
    </div>
  );
}
