import { useCallback, useState } from "react";
import {
  Alert,
  App as AntApp,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  Progress,
  Row,
  Space,
  Tag,
  Typography,
} from "antd";
import { KeyOutlined } from "@ant-design/icons";
import { changePassword, fetchPermissionDict, type PermissionDict } from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { ErrorState, LoadingState } from "../components/StateViews";
import { useAsync } from "../hooks/useAsync";

const { Text, Title, Paragraph } = Typography;

/** 与 DeptWorkbench 同一套部门配色，保证同一个人在两个页面的颜色一致 */
const DEPT_COLORS: Record<string, string> = {
  blue: "#1f5fbf",
  cyan: "#13a8a8",
  geekblue: "#2f54eb",
  purple: "#722ed1",
  gold: "#d48806",
  orange: "#d46b08",
  magenta: "#c41d7f",
  default: "#8c8c8c",
};

/**
 * 我的账号。
 *
 * 这个页面存在的理由不是"让用户改密码"，而是**让每个人看得见自己的边界**：
 * 右边把系统全部权限点列出来，拥有的高亮、没有的置灰。这样"我为什么看不到采购
 * 成本"这个问题有一个明确的答案——不是系统坏了，是你的部门没有被授予
 * `finance:read`。权限从后台配置变成了一件可自查的事。
 */
export default function P11Profile() {
  const { profile, has, signOut, refresh } = useAuth();
  const { message } = AntApp.useApp();
  const [form] = Form.useForm<{ old_password: string; new_password: string; confirm: string }>();
  const [submitting, setSubmitting] = useState(false);

  const load = useCallback(() => fetchPermissionDict(), []);
  const { data, error, loading, reload } = useAsync<{ data: PermissionDict }>(load, []);

  if (!profile) return null;
  if (loading) return <LoadingState rows={4} tip="加载权限字典…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;

  const dict = data?.data || {};
  const owned = new Set(profile.permissions);
  const total = Object.values(dict).reduce((sum, items) => sum + items.length, 0);
  const ratio = total ? Math.round((owned.size / total) * 100) : 0;

  const onSubmit = async (values: { old_password: string; new_password: string; confirm: string }) => {
    if (values.new_password !== values.confirm) {
      message.error("两次输入的新口令不一致");
      return;
    }
    setSubmitting(true);
    try {
      await changePassword(values.old_password, values.new_password);
      message.success("口令已修改，请用新口令重新登录");
      // 改密会让当前令牌立即失效，后端已把 token_version +1，
      // 这里主动登出，避免用户下一个操作莫名 401。
      await signOut();
    } catch (caught) {
      message.error((caught as Error).message || "修改失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Row gutter={12}>
      <Col xs={24} lg={9}>
        <Card size="small" title="我的身份">
          <Space size={14} align="start" style={{ marginBottom: 14 }}>
            <div
              className="profile-avatar"
              style={{ background: DEPT_COLORS[profile.dept.color] || DEPT_COLORS.blue }}
            >
              {profile.display_name.slice(0, 1)}
            </div>
            <div>
              <Title level={4} style={{ margin: 0 }}>
                {profile.display_name}
              </Title>
              <Text type="secondary" className="mono">
                {profile.username}
              </Text>
              <div style={{ marginTop: 6 }}>
                <Tag color={profile.dept.color === "default" ? undefined : profile.dept.color}>
                  {profile.dept.name}
                </Tag>
                <Tag bordered={false}>{profile.role.name}</Tag>
              </div>
            </div>
          </Space>

          <Descriptions column={1} size="small" bordered>
            <Descriptions.Item label="部门职责">
              <Text style={{ fontSize: 12 }}>{profile.dept.description || "—"}</Text>
            </Descriptions.Item>
            <Descriptions.Item label="角色说明">
              <Text style={{ fontSize: 12 }}>{profile.role.description || "—"}</Text>
            </Descriptions.Item>
            <Descriptions.Item label="邮箱">{profile.email || "—"}</Descriptions.Item>
            <Descriptions.Item label="最近登录">
              {profile.last_login_at ? new Date(profile.last_login_at).toLocaleString("zh-CN") : "—"}
            </Descriptions.Item>
            <Descriptions.Item label="账号状态">
              <Tag color={profile.status === "active" ? "green" : "default"}>
                {profile.status === "active" ? "正常" : profile.status}
              </Tag>
            </Descriptions.Item>
          </Descriptions>

          <div style={{ marginTop: 16 }}>
            <Space style={{ width: "100%", justifyContent: "space-between" }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                权限覆盖度
              </Text>
              <Text strong style={{ fontSize: 12 }}>
                {owned.size} / {total} 项（{ratio}%）
              </Text>
            </Space>
            <Progress percent={ratio} showInfo={false} size="small" strokeColor="#1f5fbf" />
            <Text type="secondary" style={{ fontSize: 12 }}>
              覆盖率低不代表权限不够——大多数角色只应该拿到与自己职责相关的那一小部分。
            </Text>
          </div>
        </Card>

        <Card size="small" title={<Space><KeyOutlined />修改登录口令</Space>} style={{ marginTop: 12 }}>
          <Form form={form} layout="vertical" requiredMark={false} onFinish={onSubmit}>
            <Form.Item name="old_password" label="当前口令" rules={[{ required: true, message: "请输入当前口令" }]}>
              <Input.Password autoComplete="current-password" />
            </Form.Item>
            <Form.Item
              name="new_password"
              label="新口令"
              rules={[{ required: true, min: 8, message: "至少 8 位" }]}
              extra="需包含大写、小写、数字、符号中的至少三类；修改后所有设备上的登录都会失效"
            >
              <Input.Password autoComplete="new-password" />
            </Form.Item>
            <Form.Item
              name="confirm"
              label="确认新口令"
              dependencies={["new_password"]}
              rules={[
                { required: true, message: "请再次输入新口令" },
                ({ getFieldValue }) => ({
                  validator(_, value) {
                    if (!value || getFieldValue("new_password") === value) return Promise.resolve();
                    return Promise.reject(new Error("两次输入不一致"));
                  },
                }),
              ]}
            >
              <Input.Password autoComplete="new-password" />
            </Form.Item>
            <Button type="primary" htmlType="submit" loading={submitting} block>
              修改口令并重新登录
            </Button>
          </Form>
        </Card>
      </Col>

      <Col xs={24} lg={15}>
        <Card
          size="small"
          title="系统权限清单"
          extra={
            <Button size="small" onClick={() => refresh()}>
              刷新身份
            </Button>
          }
        >
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 12 }}
            message="高亮的是你当前拥有的权限，置灰的是其他部门的职责范围"
            description="如果你认为某项权限应该由本部门承担，正确的做法是让系统管理员调整角色授权，而不是临时借用别人的账号——每一次越权调用都会被写入审计。"
          />
          {Object.entries(dict).map(([group, items]) => (
            <div key={group} className="perm-group">
              <div className="perm-group-head">
                <Title level={5} style={{ margin: 0 }}>
                  {group}
                </Title>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {items.filter((item) => owned.has(item.code)).length} / {items.length}
                </Text>
              </div>
              <div className="perm-grid">
                {items.map((item) => {
                  const mine = owned.has(item.code) || profile.role.code === "admin";
                  return (
                    <div key={item.code} className={`perm-item ${mine ? "perm-item-on" : "perm-item-off"}`}>
                      <div className="perm-item-name">
                        {mine ? "✓ " : ""}
                        {item.name}
                      </div>
                      <div className="perm-item-code">{item.code}</div>
                      <div className="perm-item-desc">{item.description}</div>
                    </div>
                  );
                })}
              </div>
            </div>
          ))}
        </Card>
      </Col>
    </Row>
  );
}
