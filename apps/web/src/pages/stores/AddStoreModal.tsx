import { useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Input,
  Modal,
  Radio,
  Row,
  Select,
  Space,
  Steps,
  Tag,
  Typography,
  message,
} from "antd";
import { api, ApiError } from "../../api/client";
import { AuthorizeStart, CredentialRow, PlatformRow, StoreRow } from "./types";

const { Text } = Typography;

const CURRENCIES = ["USD", "EUR", "GBP", "JPY", "CAD", "AUD"];
const TIMEZONES = [
  { value: "America/Los_Angeles", label: "美西 America/Los_Angeles" },
  { value: "America/New_York", label: "美东 America/New_York" },
  { value: "Europe/London", label: "英国 Europe/London" },
  { value: "Europe/Berlin", label: "欧洲 Europe/Berlin" },
  { value: "Asia/Tokyo", label: "日本 Asia/Tokyo" },
  { value: "UTC", label: "UTC" },
];

type Created = {
  store: StoreRow;
  enroll: { credential: { source: string; auto_refresh: boolean }; sync: { status: string } } | null;
};

/**
 * 添加店铺：选平台 → 确认接入凭证 → 店铺信息与令牌。
 *
 * 三个刻意的设计：
 *
 * 1. **凭证不过关就不让往下走。** 授权/绑定令牌是"以这家店的身份去读平台数据"，
 *    凭证错了这一步之后全是白做。后端也只认 `verify_status=ok`，前端这道门是同一个规则的
 *    提前反馈，不是另一套判断。
 * 2. **不可授权的平台仍然可选，但只到"人工维护"。** 直接隐藏会让人以为系统不认识
 *    Walmart；让它建出来、标成人工维护，才是这个平台当前的真实状态。
 * 3. **两种接入方式并列，默认跳转授权。** 跳转授权是正路（令牌能自动续期）；
 *    粘贴令牌只在"平台应用还在审核、拿不到授权回调"时用，页面必须标出
 *    "不会自动续期"——否则半年后令牌过期，没人知道当初为什么选了这个。
 *    跳转授权是**先建店、再跳转**：中途关掉页面，列表里留下一条"待授权"，
 *    看得见、点得动、能重试；反过来什么都不留，用户只会觉得"点了没反应"。
 */
export function AddStoreModal({
  open,
  onClose,
  onDone,
  platforms,
  credentials,
}: {
  open: boolean;
  onClose: () => void;
  onDone: () => void;
  platforms: PlatformRow[];
  credentials: CredentialRow[];
}) {
  const [step, setStep] = useState(0);
  const [platform, setPlatform] = useState<PlatformRow | null>(null);
  const [name, setName] = useState("");
  const [marketplace, setMarketplace] = useState("US");
  const [currency, setCurrency] = useState("USD");
  const [timezone, setTimezone] = useState("America/Los_Angeles");
  const [token, setToken] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [savingCred, setSavingCred] = useState(false);
  const [verifyState, setVerifyState] = useState<{ status: string; detail: string } | null>(null);
  // oauth=跳转授权（推荐）；manual=粘贴令牌
  const [enrollMode, setEnrollMode] = useState<"oauth" | "manual">("oauth");

  const credential = useMemo(
    () => credentials.find((item) => item.platform === platform?.code) || null,
    [credentials, platform],
  );

  const steps = platform?.authable
    ? ["选择平台", "接入凭证", "店铺信息"]
    : ["选择平台", "店铺信息"];
  const credOk = Boolean(credential?.configured && credential?.verify_status === "ok");

  const reset = () => {
    setStep(0);
    setPlatform(null);
    setName("");
    setMarketplace("US");
    setCurrency("USD");
    setTimezone("America/Los_Angeles");
    setToken("");
    setClientId("");
    setSecret("");
    setVerifyState(null);
    setEnrollMode("oauth");
    setSubmitting(false);
    setSavingCred(false);
  };

  const close = () => {
    reset();
    onClose();
  };

  const pickPlatform = (row: PlatformRow) => {
    setPlatform(row);
    setMarketplace(row.marketplaces[0] || "US");
    setStep(1);
  };

  const saveCredential = async () => {
    if (!platform) return;
    if (clientId.trim().length < 8 || secret.trim().length < 8) {
      message.error("client_id 与 secret 都至少 8 位");
      return;
    }
    setSavingCred(true);
    setVerifyState(null);
    try {
      await api.put(`/stores/credentials/${platform.code}`, {
        client_id: clientId.trim(),
        secret: secret.trim(),
      });
      const result = await api
        .post<{ status: string; detail: string }>(`/stores/credentials/${platform.code}/verify`)
        .then((envelope) => envelope.data);
      setVerifyState(result);
      if (result.status === "ok") message.success("凭证验证通过");
      else if (result.status === "invalid") message.warning("平台拒绝了这对凭证");
      else message.warning("连不上平台，这不代表凭证有错");
      onDone();
    } catch (caught) {
      message.error((caught as ApiError).message || "保存失败");
    } finally {
      setSavingCred(false);
    }
  };

  const submit = async () => {
    if (!platform) return;
    if (name.trim().length < 2) {
      message.error("店铺名至少 2 个字");
      return;
    }
    const useOauth = Boolean(platform.authable) && enrollMode === "oauth";
    if (platform.authable && !useOauth && token.trim().length < 8) {
      message.error("请粘贴平台令牌（沙箱格式 sbx_ 开头），或改用「跳转平台授权」");
      return;
    }
    setSubmitting(true);
    try {
      const created = await api
        .post<Created>("/stores", {
          name: name.trim(),
          platform: platform.code,
          marketplace,
          currency,
          timezone,
          ...(platform.authable && !useOauth ? { access_token: token.trim() } : {}),
        })
        .then((envelope) => envelope.data);

      if (useOauth) {
        // 店已建为 pending，再取授权地址整页跳转。两次请求分开是有意的：
        // 授权失败时店铺仍然存在，运营回列表点「去授权」就能重试，不必重填一遍。
        const started = await api
          .post<AuthorizeStart>("/stores/authorize", {
            platform: platform.code,
            store_code: created.store.code,
          })
          .then((envelope) => envelope.data);
        message.success(`${created.store.name} 已建为待授权，正在跳转平台…`);
        window.location.href = started.auth_url;
        return;
      }

      message.success(`${created.store.name} 已添加（${created.store.code}）`);
      reset();
      onDone();
      onClose();
    } catch (caught) {
      message.error((caught as ApiError).message || "添加失败");
    } finally {
      setSubmitting(false);
    }
  };

  const back = () => {
    if (step === 0) {
      close();
      return;
    }
    setStep(step - 1);
  };

  return (
    <Modal
      title="添加店铺"
      open={open}
      onCancel={close}
      width={720}
      destroyOnClose
      footer={
        <Space>
          <Button onClick={back}>{step === 0 ? "取消" : "上一步"}</Button>
          {step < steps.length - 1 ? (
            <Button
              type="primary"
              disabled={platform?.authable ? !credOk : !platform}
              onClick={() => setStep(step + 1)}
            >
              下一步
            </Button>
          ) : (
            <Button type="primary" loading={submitting} onClick={submit}>
              {!platform?.authable
                ? "添加为人工维护"
                : enrollMode === "oauth"
                  ? "建店并去授权"
                  : "绑定令牌并添加"}
            </Button>
          )}
        </Space>
      }
    >
      <Steps
        size="small"
        current={step}
        items={steps.map((title) => ({ title }))}
        style={{ marginBottom: 16 }}
      />

      {step === 0 ? (
        <Row gutter={12}>
          {platforms.map((row) => (
            <Col span={6} key={row.code}>
              <Card
                size="small"
                hoverable
                onClick={() => pickPlatform(row)}
                style={{ textAlign: "center", cursor: "pointer" }}
              >
                <div style={{ fontWeight: 500 }}>{row.label}</div>
                <Tag color={row.authable ? "blue" : "default"} style={{ marginTop: 6 }}>
                  {row.authable ? "可对接" : "人工维护"}
                </Tag>
                <div style={{ marginTop: 6 }}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {row.marketplaces.join(" / ")}
                  </Text>
                </div>
              </Card>
            </Col>
          ))}
        </Row>
      ) : null}

      {step === 1 && platform?.authable ? (
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          {credOk ? (
            <Alert
              type="success"
              showIcon
              message={`${platform.label} 凭证已验证，可以继续`}
              description={
                credential?.client_id
                  ? `应用 ${credential.client_id}（secret ••••${credential.secret_tail}）`
                  : undefined
              }
            />
          ) : (
            <>
              <Alert
                type="warning"
                showIcon
                message="还没有可用的平台凭证"
                description={`先去 ${platform.label} 开发者后台建一个应用，把 client_id / secret 填进来并验证。凭证不过关时，后面绑定的令牌也没有意义。`}
              />
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  client_id / app_key
                </Text>
                <Input value={clientId} onChange={(event) => setClientId(event.target.value)} />
              </div>
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  client_secret / app_secret
                </Text>
                <Input.Password value={secret} onChange={(event) => setSecret(event.target.value)} />
              </div>
              <Button type="primary" loading={savingCred} onClick={saveCredential}>
                保存并验证
              </Button>
              {verifyState ? (
                <Alert
                  type={verifyState.status === "ok" ? "success" : verifyState.status === "invalid" ? "error" : "warning"}
                  showIcon
                  message={
                    verifyState.status === "ok"
                      ? "凭证有效"
                      : verifyState.status === "invalid"
                        ? "平台拒绝了这对凭证"
                        : "无法连接平台（不代表凭证有错）"
                  }
                  description={verifyState.detail}
                />
              ) : null}
            </>
          )}
        </Space>
      ) : null}

      {step === steps.length - 1 ? (
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              店铺名（与历史单据里的店铺名同一套取值，重名会让两家的数合并）
            </Text>
            <Input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如 Amazon-US-新店" />
          </div>
          <Row gutter={10}>
            <Col span={8}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                站点
              </Text>
              <Select
                style={{ width: "100%" }}
                value={marketplace}
                onChange={setMarketplace}
                options={(platform?.marketplaces.length ? platform.marketplaces : ["US"]).map((code) => ({
                  value: code,
                  label: code,
                }))}
              />
            </Col>
            <Col span={8}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                币种
              </Text>
              <Select
                style={{ width: "100%" }}
                value={currency}
                onChange={setCurrency}
                options={CURRENCIES.map((code) => ({ value: code, label: code }))}
              />
            </Col>
            <Col span={8}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                时区
              </Text>
              <Select style={{ width: "100%" }} value={timezone} onChange={setTimezone} options={TIMEZONES} />
            </Col>
          </Row>

          {platform?.authable ? (
            <>
              <Radio.Group
                value={enrollMode}
                onChange={(event) => setEnrollMode(event.target.value)}
                optionType="button"
                buttonStyle="solid"
                options={[
                  { label: "跳转平台授权（推荐）", value: "oauth" },
                  { label: "粘贴令牌", value: "manual" },
                ]}
              />
              {enrollMode === "oauth" ? (
                <Alert
                  type="info"
                  showIcon
                  message="先建店，再整页跳转到平台完成授权"
                  description="卖家在平台侧登录并同意后自动跳回，系统换令牌、加密落库并触发首次同步。令牌能自动续期。中途放弃也可以回列表点「去授权」重试。"
                />
              ) : (
                <>
                  <Alert
                    type="warning"
                    showIcon
                    message="粘贴令牌不会自动续期"
                    description="系统会立刻用它读一次店铺资料：读得到才建店。只在平台应用还在审核、拿不到授权回调时用；到期前需要重新粘贴。"
                  />
                  <div>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      访问令牌（沙箱格式 sbx_ 开头，至少 8 位）
                    </Text>
                    <Input.Password
                      value={token}
                      onChange={(event) => setToken(event.target.value)}
                      placeholder="sbx_demo1234"
                    />
                  </div>
                </>
              )}
            </>
          ) : (
            <Alert
              type="info"
              showIcon
              message={`${platform?.label} 没有对接通道`}
              description="会建为「人工维护」店铺：数据靠导入或手工录入，不参与自动同步，也不挂授权告警。"
            />
          )}
        </Space>
      ) : null}
    </Modal>
  );
}
