import { useEffect, useMemo, useState } from "react";
import { App as AntApp, Button, Divider, Form, Input, Spin, Tag, Typography } from "antd";
import {
  ApartmentOutlined,
  LockOutlined,
  SafetyCertificateOutlined,
  UserOutlined,
} from "@ant-design/icons";
import {
  fetchDemoAccounts,
  fetchDepartments,
  type DemoAccount,
  type DeptSummary,
} from "../api/client";
import { useAuth } from "../auth/AuthProvider";

const { Title, Text, Paragraph } = Typography;

/**
 * 登录页。
 *
 * 左边一列部门，右边是「选中那个部门」的登录框——这个结构本身就是权限体系
 * 的第一层说明：不是"输入账号再看你是谁"，而是"先说清楚你从哪个门进来"。
 * 选中部门后，账号候选、部门职责、角色与账号数都跟着变；提交时部门也一起
 * 送到后端校验，走错门会被拒绝并记一条审计。
 *
 * 演示账号做成可点击的卡片，是给评审和联调用的快捷入口：九个账号靠手动输入
 * 没人记得住，而答辩现场最怕的就是"等一下我找一下密码"。
 */
export default function Login() {
  const { login } = useAuth();
  const { message } = AntApp.useApp();
  const [form] = Form.useForm<{ username: string; password: string }>();
  const [submitting, setSubmitting] = useState(false);
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [depts, setDepts] = useState<DeptSummary[]>([]);
  const [selected, setSelected] = useState<string>("");
  const [accounts, setAccounts] = useState<DemoAccount[]>([]);
  const [hintsEnabled, setHintsEnabled] = useState(false);
  const [accountsLoading, setAccountsLoading] = useState(false);
  const [username, setUsername] = useState("");

  useEffect(() => {
    // 部门清单是公开接口：登录页拿不到令牌，正是要用它才知道"有哪几个部门"。
    fetchDepartments()
      .then((response) => {
        setDepts(response.data);
        setSelected((prev) => prev || response.data[0]?.code || "");
      })
      .catch(() => setDepts([]));
  }, []);

  useEffect(() => {
    // 换部门就重新取该部门的账号。不一次性拉全量再前端过滤，
    // 是因为"分部门"这件事应该由接口保证，而不是靠前端自觉。
    if (!selected) return;
    let alive = true;
    setAccountsLoading(true);
    setAccounts([]);
    fetchDemoAccounts(selected)
      .then((response) => {
        if (!alive) return;
        setHintsEnabled(response.data.enabled);
        setAccounts(response.data.accounts);
      })
      .catch(() => {
        if (alive) setAccounts([]);
      })
      .finally(() => {
        if (alive) setAccountsLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [selected]);

  const activeDept = useMemo(
    () => depts.find((dept) => dept.code === selected) || null,
    [depts, selected],
  );

  const doLogin = async (account: string, password: string) => {
    setError(null);
    try {
      const profile = await login(account, password, selected || undefined);
      // 提示默认贴在视口顶端，正好压住一级模块导航——登录后第一眼看到的是被挡住的菜单。
      // 下移到顶栏之下，并缩短停留时间：欢迎语不该比页面本身更抢眼。
      message.success({
        content: `欢迎，${profile.display_name} · ${profile.dept.name}`,
        duration: 2,
        style: { marginTop: 56 },
      });
    } catch (caught) {
      const detail = caught as { message?: string };
      // 后端对「账号不存在」与「口令错误」统一返回同一句话，这里直接透传；
      // 「部门不符」是另一句话，因为它给的是可执行的动作（换部门），不是重试口令。
      setError(detail.message || "登录失败，请稍后重试");
    }
  };

  const onSubmit = async (values: { username: string; password: string }) => {
    setSubmitting(true);
    try {
      await doLogin(values.username, values.password);
    } finally {
      setSubmitting(false);
    }
  };

  const quickLogin = async (account: DemoAccount) => {
    setPending(account.username);
    form.setFieldsValue({ username: account.username, password: account.password });
    setUsername(account.username);
    try {
      await doLogin(account.username, account.password);
    } finally {
      setPending(null);
    }
  };

  const pickDept = (code: string) => {
    setSelected(code);
    setError(null);
    // 账号跟着部门变，上一个人留下的账号名会让人误以为"这个部门有这个人"，
    // 所以切换部门时清空账号，只保留口令（口令是演示统一的，清了反而多余）。
    setUsername("");
    form.setFieldValue("username", "");
  };

  return (
    <div className="login-shell">
      <section className="login-hero">
        <div className="login-hero-body">
          <div className="login-eyebrow">WH-CORE · 一站式跨境电商运营底座</div>
          <Title level={1} className="login-title">
            智能电商
            <br />
            管理平台
          </Title>
          <Paragraph className="login-lede">
            一条商品流从供应商到客户，中间要过采购、物流、仓储、运营、客服、财务六道手。
            平台把这条链上的数据、判断与审批收进同一套口径，每个部门用自己的账号登录，
            只看到与自己职责相关的那一部分。
          </Paragraph>

          <div className="login-dept-head">
            <ApartmentOutlined />
            <span>选择登录部门</span>
            <span className="login-dept-head-hint">点一下切换，右侧随部门变化</span>
          </div>
          <div className="login-dept-list">
            {depts.map((dept) => {
              const active = dept.code === selected;
              return (
                <button
                  key={dept.code}
                  type="button"
                  className={`login-dept${active ? " is-active" : ""}`}
                  onClick={() => pickDept(dept.code)}
                  aria-pressed={active}
                >
                  <span className={`login-dept-code login-dept-${dept.color}`}>{dept.code}</span>
                  <span className="login-dept-main">
                    <span className="login-dept-name">{dept.name}</span>
                    <span className="login-dept-desc">{dept.description}</span>
                  </span>
                  <span className="login-dept-count">
                    {dept.user_count} 人
                    <span className="login-dept-roles">{dept.role_count} 角色</span>
                  </span>
                </button>
              );
            })}
            {depts.length === 0 ? (
              <div className="login-dept-empty">部门清单加载中…</div>
            ) : null}
          </div>
        </div>
        <div className="login-hero-foot">
          <SafetyCertificateOutlined /> 口令经 PBKDF2 加盐哈希存储 · 登录令牌 8 小时过期 ·
          权限按部门授予，越权访问写入审计
        </div>
      </section>

      <section className="login-panel">
        <div className="login-form-wrap">
          <Title level={3} style={{ marginBottom: 4 }}>
            部门登录
          </Title>
          <Text type="secondary">
            {activeDept
              ? `正在从「${activeDept.name}」入口登录，账号必须属于该部门`
              : "请先在左侧选择部门，再使用该部门的账号登录"}
          </Text>

          {activeDept ? (
            <div className="login-scope">
              <span className={`login-scope-code login-dept-${activeDept.color}`}>
                {activeDept.code}
              </span>
              <div className="login-scope-body">
                <div className="login-scope-name">{activeDept.name}</div>
                <div className="login-scope-desc">{activeDept.description}</div>
              </div>
              <div className="login-scope-stats">
                <div className="login-scope-stat">
                  <span>{activeDept.user_count}</span>
                  <small>账号</small>
                </div>
                <div className="login-scope-stat">
                  <span>{activeDept.role_count}</span>
                  <small>角色</small>
                </div>
              </div>
            </div>
          ) : null}

          <Form form={form} layout="vertical" onFinish={onSubmit} style={{ marginTop: 18 }} requiredMark={false}>
            <Form.Item name="username" label="账号" rules={[{ required: true, message: "请输入账号" }]}>
              <Input
                size="large"
                prefix={<UserOutlined />}
                placeholder={
                  activeDept
                    ? `${activeDept.short_name}部账号${accounts[0] ? `，如 ${accounts[0].username}` : ""}`
                    : "请先选择部门"
                }
                autoComplete="username"
                onChange={(event) => setUsername(event.target.value)}
              />
            </Form.Item>
            <Form.Item name="password" label="口令" rules={[{ required: true, message: "请输入口令" }]}>
              <Input.Password
                size="large"
                prefix={<LockOutlined />}
                placeholder="请输入登录口令"
                autoComplete="current-password"
              />
            </Form.Item>
            {error ? (
              <div className="login-error" role="alert">
                {error}
              </div>
            ) : null}
            <Button
              type="primary"
              size="large"
              htmlType="submit"
              block
              loading={submitting}
              disabled={!selected}
            >
              {activeDept ? `登录 ${activeDept.name}` : "登录"}
            </Button>
          </Form>

          {hintsEnabled ? (
            <>
              <Divider plain style={{ margin: "22px 0 10px" }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {activeDept ? `${activeDept.name}演示账号` : "演示账号"} · 点击直接进入
                </Text>
              </Divider>
              <Spin spinning={accountsLoading} size="small">
                <div className="login-account-list">
                  {accounts.map((account) => (
                    <button
                      key={account.username}
                      type="button"
                      className={`login-account${username === account.username ? " is-active" : ""}`}
                      onClick={() => quickLogin(account)}
                      disabled={pending !== null}
                    >
                      <span className="login-account-name">{account.display_name}</span>
                      <span className="login-account-role">{account.role_name}</span>
                      <Tag className="login-account-perms" bordered={false}>
                        {account.permission_count} 项权限
                      </Tag>
                    </button>
                  ))}
                  {!accountsLoading && accounts.length === 0 ? (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      该部门暂无演示账号
                    </Text>
                  ) : null}
                </div>
              </Spin>
              <Text type="secondary" style={{ fontSize: 12 }}>
                演示口令统一为 <code>Demo@2026</code>；账号必须与所选部门一致，否则登录会被拒绝并记入审计。
              </Text>
            </>
          ) : null}
        </div>
      </section>
    </div>
  );
}
