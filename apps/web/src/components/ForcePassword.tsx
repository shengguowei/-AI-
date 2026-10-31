import { useState } from "react";
import { Alert, App as AntApp, Button, Form, Input, Modal, Typography } from "antd";
import { changePassword } from "../api/client";
import { useAuth } from "../auth/AuthProvider";

const { Text, Paragraph } = Typography;

/**
 * 首次登录强制改密。
 *
 * 这个弹窗**不能关闭**（无关闭按钮、点遮罩不消失、ESC 无效）。理由很直接：
 * 管理员重置出来的初始口令是公开的（写在文档和培训材料里），
 * 如果"必须修改"只是登录后的一条黄色提示，那么绝大多数人不会去点它，
 * 最终全公司长期共用同一个口令——这正是安全事故最常见的成因。
 *
 * 改密成功后后端会把 token_version +1，当前令牌立刻失效，
 * 所以这里直接登出，让用户用新口令重新进入，而不是留在一个"令牌已废"的界面里
 * 到处报 401。
 */
export default function ForcePassword() {
  const { profile, signOut } = useAuth();
  const { message } = AntApp.useApp();
  const [form] = Form.useForm<{ old_password: string; new_password: string; confirm: string }>();
  const [submitting, setSubmitting] = useState(false);

  const onSubmit = async (values: { old_password: string; new_password: string; confirm: string }) => {
    if (values.new_password !== values.confirm) {
      message.error("两次输入的新口令不一致");
      return;
    }
    setSubmitting(true);
    try {
      await changePassword(values.old_password, values.new_password);
      message.success("口令已修改，请用新口令重新登录");
      await signOut();
    } catch (caught) {
      message.error((caught as Error).message || "修改失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open
      closable={false}
      keyboard={false}
      maskClosable={false}
      title="首次登录需要修改口令"
      footer={null}
      width={448}
    >
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 14 }}
        message="当前口令由管理员重置生成，属于公开初始口令"
        description="为了账号安全，必须设置一个只有你自己知道的新口令后才能继续使用系统。"
      />
      <Paragraph type="secondary" style={{ fontSize: 12 }}>
        账号 <Text strong>{profile?.username}</Text> · {profile?.dept.name} · {profile?.role.name}
      </Paragraph>
      <Form form={form} layout="vertical" requiredMark={false} onFinish={onSubmit}>
        <Form.Item name="old_password" label="当前口令" rules={[{ required: true, message: "请输入当前口令" }]}>
          <Input.Password autoComplete="current-password" />
        </Form.Item>
        <Form.Item
          name="new_password"
          label="新口令"
          rules={[{ required: true, min: 8, message: "至少 8 位" }]}
          extra="需包含大写、小写、数字、符号中的至少三类"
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
        <Button type="primary" htmlType="submit" block loading={submitting}>
          修改口令并重新登录
        </Button>
      </Form>
    </Modal>
  );
}
