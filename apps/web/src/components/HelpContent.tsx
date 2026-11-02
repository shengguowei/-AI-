import { Alert, Button, Divider, Space, Tag, Typography } from "antd";
import { BulbOutlined } from "@ant-design/icons";
import type { HelpEntry } from "../help/content";
import { HELP_BY_KEY } from "../help/content";

const { Text, Title, Paragraph } = Typography;

/**
 * 一页使用说明的正文。
 *
 * 抽出来给两个地方共用：页面右侧的帮助抽屉、帮助中心的正文区。
 * 如果各写一份，"抽屉说三步、帮助中心说四步"这种事一定会发生，
 * 而用户按哪一份做都可能做错。
 */
export default function HelpArticle({
  entry,
  onNavigate,
}: {
  entry: HelpEntry;
  onNavigate?: (key: string) => void;
}) {
  return (
    <Space direction="vertical" size={18} style={{ width: "100%" }}>
      <section>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {entry.group} · 这页解决什么问题
        </Text>
        <Paragraph style={{ margin: "4px 0 0", fontSize: 14, lineHeight: 1.85 }}>{entry.purpose}</Paragraph>
        <Text type="secondary" style={{ fontSize: 12 }}>
          适用角色：{entry.audience}
        </Text>
      </section>

      <section>
        <Title level={5} style={{ marginBottom: 8 }}>
          操作步骤
        </Title>
        <ol className="help-steps">
          {entry.steps.map((step, index) => (
            <li key={index}>{step}</li>
          ))}
        </ol>
      </section>

      <section>
        <Title level={5} style={{ marginBottom: 8 }}>
          字段口径
        </Title>
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          {entry.fields.map((field) => (
            <div key={field.name} className="help-field">
              <Tag bordered={false} color="blue">
                {field.name}
              </Tag>
              <Text style={{ fontSize: 13, lineHeight: 1.75 }}>{field.meaning}</Text>
            </div>
          ))}
        </Space>
      </section>

      <section>
        <Title level={5} style={{ marginBottom: 8 }}>
          <BulbOutlined style={{ color: "#d48806" }} /> 会卡住的地方
        </Title>
        <Space direction="vertical" size={8} style={{ width: "100%" }}>
          {entry.notes.map((note, index) => (
            <Alert key={index} type="warning" showIcon message={<span style={{ fontSize: 13 }}>{note}</span>} />
          ))}
        </Space>
      </section>

      {entry.related.length ? (
        <section>
          <Divider style={{ margin: "4px 0 10px" }} />
          <Space size={6} wrap>
            <Text type="secondary" style={{ fontSize: 12 }}>
              相关页面：
            </Text>
            {entry.related.map((key) => (
              <Button key={key} size="small" onClick={() => onNavigate?.(key)}>
                {HELP_BY_KEY[key]?.title || key}
              </Button>
            ))}
          </Space>
        </section>
      ) : null}
    </Space>
  );
}
