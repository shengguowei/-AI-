import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  App as AntApp,
  Button,
  Card,
  Checkbox,
  Col,
  Empty,
  Row,
  Space,
  Tag,
  Typography,
} from "antd";
import { SaveOutlined } from "@ant-design/icons";
import { api, type PermissionSummary, type RoleSummary } from "../api/client";
import { ErrorState, LoadingState } from "../components/StateViews";
import { useAsync } from "../hooks/useAsync";

const { Text, Title, Paragraph } = Typography;

/**
 * 角色权限矩阵。
 *
 * 交互上只做一件事：给某个角色勾选它"能看什么、能做什么"。
 * 三个刻意的取舍：
 *
 * 1. **保存时整体替换**，不做逐条增删。用户按下保存时看到的是一个完整的勾选状态，
 *    服务端就按这个完整状态落库；增量接口只会带来"我取消了但没生效"这类争议。
 * 2. **管理员角色只读**。允许编辑 admin 的权限，就等于给自己留了一条
 *    "把唯一全权账号改瞎"的路，恢复成本极高。
 * 3. **保存后强制该角色全部重新登录**。这是权限变更能被验证的前提——
 *    不踢的话，用户看到的是旧菜单，会以为没保存成功。
 */
export default function P10Roles() {
  const { message, modal } = AntApp.useApp();
  const [selected, setSelected] = useState<string | null>(null);
  const [draft, setDraft] = useState<Set<string>>(new Set());
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    const [roles, permissions] = await Promise.all([
      api.get<RoleSummary[]>("/org/roles"),
      api.get<PermissionSummary[]>("/org/permissions"),
    ]);
    return { roles: roles.data, permissions: permissions.data };
  }, []);

  const { data, error, loading, reload } = useAsync(load, []);

  // 首次加载后默认选中第一个非 admin 角色——admin 是只读的，
  // 默认停在它上面会让人以为"这个页面什么都不能改"。
  useEffect(() => {
    if (!selected && data?.roles.length) {
      const first = data.roles.find((item) => item.code !== "admin") || data.roles[0];
      setSelected(first.code);
    }
  }, [data?.roles, selected]);

  const current = useMemo(
    () => data?.roles.find((item) => item.code === selected) || null,
    [data?.roles, selected],
  );

  useEffect(() => {
    if (current) setDraft(new Set(current.permissions));
  }, [current]);

  const grouped = useMemo(() => {
    const map = new Map<string, PermissionSummary[]>();
    for (const item of data?.permissions || []) {
      map.set(item.group, [...(map.get(item.group) || []), item]);
    }
    return Array.from(map.entries());
  }, [data?.permissions]);

  const dirty = useMemo(() => {
    if (!current) return false;
    const original = new Set(current.permissions);
    if (original.size !== draft.size) return true;
    for (const item of draft) if (!original.has(item)) return true;
    return false;
  }, [current, draft]);

  const toggle = (code: string, checked: boolean) => {
    setDraft((previous) => {
      const next = new Set(previous);
      if (checked) next.add(code);
      else next.delete(code);
      return next;
    });
  };

  const save = () => {
    if (!current) return;
    const added = [...draft].filter((item) => !current.permissions.includes(item));
    const removed = current.permissions.filter((item) => !draft.has(item));
    if (!added.length && !removed.length) return;

    modal.confirm({
      title: `保存「${current.name}」的权限变更？`,
      content: (
        <div>
          <p>保存后，该角色下的 {current.user_count} 个账号全部需要重新登录。</p>
          {added.length ? (
            <p>
              <Text type="success">新增 {added.length} 项：</Text>
              <Text code>{added.join(", ")}</Text>
            </p>
          ) : null}
          {removed.length ? (
            <p>
              <Text type="danger">移除 {removed.length} 项：</Text>
              <Text code>{removed.join(", ")}</Text>
            </p>
          ) : null}
        </div>
      ),
      okText: "保存并强制重新登录",
      okButtonProps: { danger: removed.length > 0 },
      onOk: async () => {
        setSaving(true);
        try {
          await api.put(`/org/roles/${current.code}/permissions`, { permissions: [...draft].sort() });
          message.success("权限已更新，该角色的账号需重新登录");
          reload();
        } catch (caught) {
          message.error((caught as Error).message || "保存失败");
        } finally {
          setSaving(false);
        }
      },
    });
  };

  if (loading) return <LoadingState rows={5} tip="加载角色与权限点…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;

  const readOnly = current?.code === "admin";

  return (
    <Row gutter={12}>
      <Col xs={24} lg={7}>
        <Card size="small" title="角色" styles={{ body: { padding: 8 } }}>
          <div className="role-list">
            {(data?.roles || []).map((role) => (
              <button
                key={role.code}
                type="button"
                className={`role-item ${selected === role.code ? "role-item-active" : ""}`}
                onClick={() => setSelected(role.code)}
              >
                <div className="role-item-main">
                  <span className="role-item-name">{role.name}</span>
                  <Tag bordered={false} className="role-item-dept">
                    {role.dept_name}
                  </Tag>
                </div>
                <div className="role-item-meta">
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {role.code} · {role.user_count} 人 · {role.permissions.length} 项权限
                  </Text>
                </div>
              </button>
            ))}
          </div>
        </Card>
      </Col>

      <Col xs={24} lg={17}>
        {current ? (
          <Card
            size="small"
            title={
              <Space wrap>
                <span>{current.name}</span>
                <Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
                  {current.code} · {current.dept_name}
                </Text>
                {readOnly ? <Tag color="red">只读</Tag> : null}
                {dirty ? <Tag color="gold">有未保存的变更</Tag> : null}
              </Space>
            }
            extra={
              <Button
                type="primary"
                icon={<SaveOutlined />}
                disabled={readOnly || !dirty}
                loading={saving}
                onClick={save}
              >
                保存
              </Button>
            }
          >
            <Paragraph type="secondary" style={{ fontSize: 12 }}>
              {current.description}
            </Paragraph>
            {readOnly ? (
              <Alert
                type="warning"
                showIcon
                style={{ marginBottom: 12 }}
                message="内置管理员的权限不可修改"
                description="允许编辑这个角色，等于给自己留了一条把唯一全权账号改瞎的路径。需要调整权限请改其他角色。"
              />
            ) : null}

            {grouped.map(([group, items]) => (
              <div key={group} className="perm-group">
                <div className="perm-group-head">
                  <Title level={5} style={{ margin: 0 }}>
                    {group}
                  </Title>
                  <Checkbox
                    indeterminate={
                      items.some((item) => draft.has(item.code)) &&
                      !items.every((item) => draft.has(item.code))
                    }
                    checked={items.every((item) => draft.has(item.code))}
                    disabled={readOnly}
                    onChange={(event) => {
                      setDraft((previous) => {
                        const next = new Set(previous);
                        for (const item of items) {
                          if (event.target.checked) next.add(item.code);
                          else next.delete(item.code);
                        }
                        return next;
                      });
                    }}
                  >
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      全选本组
                    </Text>
                  </Checkbox>
                </div>
                <div className="perm-grid">
                  {items.map((item) => (
                    <label key={item.code} className={`perm-item ${draft.has(item.code) ? "perm-item-on" : ""}`}>
                      <Checkbox
                        checked={draft.has(item.code)}
                        disabled={readOnly}
                        onChange={(event) => toggle(item.code, event.target.checked)}
                      >
                        <span className="perm-item-name">{item.name}</span>
                        {item.reserved ? (
                          <Tag bordered={false} color="default" style={{ marginLeft: 6, fontSize: 10 }}>
                            预留
                          </Tag>
                        ) : null}
                        <span className="perm-item-code">{item.code}</span>
                        <span className="perm-item-desc">{item.description}</span>
                      </Checkbox>
                    </label>
                  ))}
                </div>
              </div>
            ))}
          </Card>
        ) : (
          <Card size="small">
            <Empty description="请选择左侧角色" />
          </Card>
        )}
      </Col>
    </Row>
  );
}
