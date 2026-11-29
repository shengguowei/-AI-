import { useState } from "react";
import { Alert, Button, Card, Input, Modal, Popconfirm, Space, Tag, Tooltip, Typography, message } from "antd";
import { KeyOutlined } from "@ant-design/icons";
import { api, ApiError } from "../../api/client";
import {
  CredentialData,
  CredentialRow,
  MODE_TEXT,
  SOURCE_TEXT,
  VERIFY_TEXT,
  VerifyResult,
} from "./types";

const { Text } = Typography;

/**
 * 平台接入凭证面板。
 *
 * 这里填的是**平台应用凭证**（Amazon client_id/secret、TikTok app_key/secret），
 * 不是 `STORE_TOKEN_KEY`。后者是服务端母钥，只在进程内存里：它能解开所有店铺的
 * refresh_token，一旦能从这里读写，加密就退化成"看起来加密"。
 *
 * 三条界面约定：
 *
 * 1. **secret 永远不回显**。表单只进不出，展示时打码到末四位。回显过一次，
 *    页面上"我们不会显示密钥"的说明就没人信了。
 * 2. **保存与验证是两个动作**。保存不验证会让状态打回未验证——这是刻意的门槛，
 *    不是遗漏：没验证过的密钥不许拿去换令牌。
 * 3. **「无法连接」单独一档**。并进"平台拒绝"的话，用户会去重置一份其实没问题的
 *    secret，然后发现问题依旧。
 */
export function CredentialPanel({
  data,
  canManage,
  onChanged,
}: {
  data: CredentialData | null;
  /** `store:manage`。只读用户（exec / 运营主管）能看状态，但不能改凭证 */
  canManage: boolean;
  onChanged: () => void;
}) {
  const [editing, setEditing] = useState<CredentialRow | null>(null);
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState<"save" | "saveVerify" | null>(null);
  const [verifying, setVerifying] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, VerifyResult>>({});

  if (!data) return null;
  const keyReady = data.master_key_ready;

  const openEdit = (row: CredentialRow) => {
    setEditing(row);
    setClientId(row.client_id || "");
    setSecret("");
    setResults((prev) => {
      const next = { ...prev };
      delete next[row.platform];
      return next;
    });
  };

  const closeEdit = () => {
    setEditing(null);
    setSecret("");
  };

  const save = async (thenVerify: boolean) => {
    if (!editing) return;
    if (clientId.trim().length < 8) {
      message.error("client_id 至少 8 位");
      return;
    }
    if (secret.trim().length < 8) {
      message.error("secret 至少 8 位");
      return;
    }
    setBusy(thenVerify ? "saveVerify" : "save");
    try {
      await api.put(`/stores/credentials/${editing.platform}`, {
        client_id: clientId.trim(),
        secret: secret.trim(),
      });
      if (thenVerify) {
        const result = await api
          .post<VerifyResult>(`/stores/credentials/${editing.platform}/verify`)
          .then((envelope) => envelope.data);
        setResults((prev) => ({ ...prev, [editing.platform]: result }));
      }
      message.success(thenVerify ? "已保存，验证结论见面板" : "已保存，状态为「未验证」");
      closeEdit();
      onChanged();
    } catch (caught) {
      const error = caught as ApiError;
      message.error(error.message || "保存失败");
    } finally {
      setBusy(null);
    }
  };

  const verify = async (row: CredentialRow) => {
    setVerifying(row.platform);
    try {
      const result = await api
        .post<VerifyResult>(`/stores/credentials/${row.platform}/verify`)
        .then((envelope) => envelope.data);
      setResults((prev) => ({ ...prev, [row.platform]: result }));
      if (result.status === "ok") message.success(`${row.label} 凭证有效`);
      else if (result.status === "invalid") message.warning(`${row.label} 平台拒绝了这对凭证`);
      else message.warning(`${row.label} 连不上平台，这不代表凭证有错`);
      onChanged();
    } catch (caught) {
      message.error((caught as ApiError).message || "验证失败");
    } finally {
      setVerifying(null);
    }
  };

  const remove = async (row: CredentialRow) => {
    try {
      await api.delete(`/stores/credentials/${row.platform}`);
      message.success("凭证已删除");
      onChanged();
    } catch (caught) {
      const error = caught as ApiError;
      message.error(error.message || "删除失败");
    }
  };

  return (
    <Card
      size="small"
      // 详情抽屉里的「去配置凭证」要能滚到这里。用一个稳定的 id 而不是 ref：
      // 两者跨组件，ref 需要层层转发，id 只是文档里的一个锚点。
      id="store-credentials"
      title={
        <Space>
          <KeyOutlined />
          <span>平台接入凭证</span>
          <Tag color={data.mode === "live" ? "blue" : "default"}>{MODE_TEXT[data.mode] || data.mode}</Tag>
        </Space>
      }
      extra={
        <Text type="secondary" style={{ fontSize: 12 }}>
          保存在服务端并加密；母钥 STORE_TOKEN_KEY 只在部署侧配置，不经页面
        </Text>
      }
      style={{ marginBottom: 12 }}
    >
      {!canManage ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 10 }}
          message="只读视图"
          description="查看店铺与凭证状态需要 store:read；配置与验证凭证需要 store:manage。"
        />
      ) : null}

      {!keyReady ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 10 }}
          message="母钥未配置，凭证无法保存"
          description="服务端缺少 STORE_TOKEN_KEY（32 字节 base64）。请部署侧补齐后重启，页面不会回落到明文存储。"
        />
      ) : null}

      <Space direction="vertical" size={10} style={{ width: "100%" }}>
        {data.items.map((row) => {
          const result = results[row.platform];
          const statusColor =
            row.verify_status === "ok" ? "green" : row.verify_status === "failed" ? "red" : "default";
          return (
            <div
              key={row.platform}
              style={{ borderBottom: "1px solid rgba(5,5,5,0.06)", paddingBottom: 10 }}
            >
              <Space wrap size={6}>
                <Text strong>{row.label}</Text>
                <Tag color={statusColor}>
                  {row.verify_status === "ok"
                    ? "已验证"
                    : row.verify_status === "failed"
                      ? "验证失败"
                      : "未验证"}
                </Tag>
                <Tag>{SOURCE_TEXT[row.source] || row.source}</Tag>
                {row.configured ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {row.client_id ? `${truncate(row.client_id)} · ` : ""}
                    secret ••••{row.secret_tail}
                  </Text>
                ) : (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    未配置，缺 {row.missing_env.join(" / ") || "平台凭证"}
                  </Text>
                )}
              </Space>

              {row.verify_error ? (
                <div style={{ marginTop: 4 }}>
                  <Text type="danger" style={{ fontSize: 12 }}>
                    {row.verify_error}
                  </Text>
                </div>
              ) : null}

              {result ? (
                <div style={{ marginTop: 6 }}>
                  <Alert
                    type={result.status === "ok" ? "success" : result.status === "invalid" ? "error" : "warning"}
                    showIcon
                    message={`${VERIFY_TEXT[result.status]} · ${result.latency_ms}ms`}
                    description={result.detail}
                  />
                </div>
              ) : null}

              {/* display:flex 不能省：Space 默认 inline-flex，会跟上面那行状态文字
                  挤在同一行，按钮看起来像截断的文本 */}
              <Space size={6} style={{ marginTop: 8, display: "flex" }}>
                <Button
                  size="small"
                  disabled={!keyReady || !row.editable || !canManage}
                  onClick={() => openEdit(row)}
                >
                  {row.configured ? "重新配置" : "配置凭证"}
                </Button>
                <Button
                  size="small"
                  type="link"
                  loading={verifying === row.platform}
                  disabled={!row.configured || !canManage}
                  onClick={() => verify(row)}
                >
                  验证凭证
                </Button>
                <Popconfirm
                  title="删除这份凭证？"
                  description="该平台还有已授权店铺时会被拒绝，请先撤销授权。"
                  okText="删除"
                  cancelText="取消"
                  onConfirm={() => remove(row)}
                >
                  <Button
                    size="small"
                    type="link"
                    danger
                    disabled={!row.configured || !row.editable || !canManage}
                  >
                    删除
                  </Button>
                </Popconfirm>
                {!row.editable ? (
                  <Tooltip title="该凭证来自环境变量，只能改部署侧配置">
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      只读
                    </Text>
                  </Tooltip>
                ) : null}
              </Space>
            </div>
          );
        })}
      </Space>

      <Modal
        title={editing ? `${editing.label} 应用凭证` : ""}
        open={Boolean(editing)}
        onCancel={closeEdit}
        destroyOnClose
        footer={[
          <Button key="cancel" onClick={closeEdit}>
            取消
          </Button>,
          <Button key="save" loading={busy === "save"} onClick={() => save(false)}>
            仅保存
          </Button>,
          <Button key="verify" type="primary" loading={busy === "saveVerify"} onClick={() => save(true)}>
            保存并验证
          </Button>,
        ]}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="填的是平台应用凭证，不是 STORE_TOKEN_KEY"
          description="Amazon 在 Seller Central 建应用后拿 client_id / client_secret；TikTok 在开发者后台拿 app_key / app_secret。secret 保存后只显示末四位。"
        />
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              client_id / app_key
            </Text>
            <Input
              value={clientId}
              onChange={(event) => setClientId(event.target.value)}
              placeholder="例如 amzn1.application-oa2-client.xxxx"
            />
          </div>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              client_secret / app_secret
            </Text>
            <Input.Password
              value={secret}
              onChange={(event) => setSecret(event.target.value)}
              placeholder="保存后不再回显"
            />
          </div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            「保存并验证」会真的打一次平台令牌端点：平台回「授权码无效」说明应用身份是对的
            （码是我们故意填的假值），回「应用无效」才是凭证错了。
          </Text>
        </Space>
      </Modal>
    </Card>
  );
}

function truncate(value: string): string {
  if (value.length <= 18) return value;
  return `${value.slice(0, 10)}…${value.slice(-4)}`;
}
