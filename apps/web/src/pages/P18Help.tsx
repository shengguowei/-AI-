import { useMemo, useState } from "react";
import { Alert, Card, Col, Empty, Input, Row, Space, Table, Tabs, Tag, Typography } from "antd";
import { BookOutlined, SearchOutlined } from "@ant-design/icons";
import { PageTitle } from "../components/AgentOutput";
import HelpArticle from "../components/HelpContent";
import { FAQ, GLOSSARY, HELP_ENTRIES, HELP_GROUPS, SHORTCUTS } from "../help/content";

const { Text, Title, Paragraph } = Typography;

const MODULE_MAP: { group: string; what: string; entry: string }[] = [
  { group: "我的工作台", what: "进门先看这里：本部门指标与待办；管理层看全公司八部门对比。", entry: "home" },
  { group: "仓储作业", what: "补货、账实差异、库龄、退货、入库质检——货的全生命周期。", entry: "p2" },
  { group: "采购与物流", what: "把净需求变成采购单，再跟踪在途到仓。", entry: "p12" },
  { group: "运营与客服", what: "促销对库存的冲击、客服工单与客户声音。", entry: "p13" },
  { group: "财务与成本", what: "库存占用多少钱、持有成本多少、两种成本口径差在哪。", entry: "p15" },
  { group: "决策与审计", what: "审批排队与全量留痕，事后能回放每一步是谁做的。", entry: "p6" },
  { group: "组织与系统", what: "账号、角色权限、仿真控制台、运行监控与我的账号。", entry: "p9" },
];

const FLOW = [
  "补货与断货：发现覆盖不足 14 天的 SKU",
  "采购管理：按净需求下单，选供应商报价",
  "审批与审计：金额超阈值逐级审批",
  "在途与入仓：跟踪 ETA，到仓确认",
  "入库质检：八道卡点全过后转可售",
  "资金与成本：确认这批货占用了多少钱",
];

/**
 * 帮助中心。
 *
 * 这一页本身就是「使用说明」的实体：左侧目录按模块排，右侧正文与页面里的
 * 帮助抽屉同源。顶部额外给了术语表、常见问题、快捷键三个附录——
 * 这三类内容不适合塞进单页说明里，但用户又经常要查。
 *
 * 目录第一项是「系统总览」而不是第一个页面：新人进来先要知道这套系统
 * 一共有几块、一条业务链是怎么走的，再决定看哪一页。
 */
export default function P18Help({ onNavigate }: { onNavigate?: (key: string) => void }) {
  const [query, setQuery] = useState("");
  const [active, setActive] = useState<string>("overview");

  const filtered = useMemo(() => {
    const keyword = query.trim();
    if (!keyword) return HELP_ENTRIES;
    return HELP_ENTRIES.filter(
      (entry) =>
        entry.title.includes(keyword) ||
        entry.purpose.includes(keyword) ||
        entry.keywords.some((word) => word.includes(keyword)) ||
        entry.steps.some((step) => step.includes(keyword)),
    );
  }, [query]);

  const entry = HELP_ENTRIES.find((item) => item.key === active);

  const overview = (
    <Space direction="vertical" size={18} style={{ width: "100%" }}>
      <section>
        <Text type="secondary" style={{ fontSize: 12 }}>
          这套系统是什么
        </Text>
        <Paragraph style={{ margin: "4px 0 0", fontSize: 14, lineHeight: 1.9 }}>
          一个跨境电商中台：把「卖了多少、还剩多少、什么时候会断、这批货算不算库存、谁签的字」这几件事
          放进同一套数据和同一套闸门里。每个业务动作都有确定的口径和可追溯的记录，Agent 只负责
          把证据整理成人能读的结论，不替人做决定。
        </Paragraph>
      </section>

      <section>
        <Title level={5} style={{ marginBottom: 8 }}>
          七个模块分别管什么
        </Title>
        <Row gutter={[10, 10]}>
          {MODULE_MAP.map((item) => (
            <Col xs={24} md={12} key={item.group}>
              <Card
                size="small"
                hoverable
                onClick={() => onNavigate?.(item.entry)}
                styles={{ body: { padding: "10px 12px" } }}
              >
                <Text strong style={{ fontSize: 13 }}>
                  {item.group}
                </Text>
                <div>
                  <Text type="secondary" style={{ fontSize: 12, lineHeight: 1.7 }}>
                    {item.what}
                  </Text>
                </div>
              </Card>
            </Col>
          ))}
        </Row>
      </section>

      <section>
        <Title level={5} style={{ marginBottom: 8 }}>
          一条主流程串起来
        </Title>
        <div className="flow-strip">
          {FLOW.map((step, index) => (
            <div key={step} className="flow-step">
              <span className="flow-index">{index + 1}</span>
              <Text style={{ fontSize: 12.5 }}>{step}</Text>
            </div>
          ))}
        </div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          这条链上每一步都有闸门：跳过任何一步，后面的数字都不成立。
        </Text>
      </section>

      <Alert
        type="info"
        showIcon
        message="三个最快的上手方式"
        description={
          <Space direction="vertical" size={4}>
            <Text style={{ fontSize: 13 }}>① 按 Ctrl+K 搜「覆盖天数」「转可售」这类词，直接跳到相关页面或术语。</Text>
            <Text style={{ fontSize: 13 }}>② 按 Ctrl+J 问 AI 助手，例如「现在有哪些 SKU 有断货风险」，答案带依据表。</Text>
            <Text style={{ fontSize: 13 }}>③ 任意页面点右上角「本页说明」或按 ?，看这页的字段口径和会卡住的地方。</Text>
          </Space>
        }
      />
    </Space>
  );

  return (
    <div>
      <PageTitle title="使用说明" desc="按模块查怎么用、字段怎么算、卡住时怎么办。" />

      <Row gutter={16}>
        <Col xs={24} lg={7} xl={6}>
          <Card size="small" styles={{ body: { padding: 10 } }} className="help-catalog">
            <Input
              allowClear
              prefix={<SearchOutlined style={{ color: "#8c8c8c" }} />}
              placeholder="搜页面或功能"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              style={{ marginBottom: 10 }}
            />
            <div className="help-catalog-list">
              <div
                className={`help-catalog-item${active === "overview" ? " is-active" : ""}`}
                onClick={() => setActive("overview")}
              >
                <BookOutlined style={{ marginRight: 6 }} />
                系统总览与模块地图
              </div>
              {HELP_GROUPS.map((group) => {
                const items = filtered.filter((item) => item.group === group);
                if (items.length === 0) return null;
                return (
                  <div key={group} className="help-catalog-group">
                    <Text type="secondary" className="help-catalog-group-title">
                      {group}
                    </Text>
                    {items.map((item) => (
                      <div
                        key={item.key}
                        className={`help-catalog-item${active === item.key ? " is-active" : ""}`}
                        onClick={() => setActive(item.key)}
                      >
                        {item.title}
                      </div>
                    ))}
                  </div>
                );
              })}
              {filtered.length === 0 ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的页面" /> : null}
            </div>
          </Card>
        </Col>

        <Col xs={24} lg={17} xl={18}>
          <Card size="small" styles={{ body: { padding: "16px 20px" } }}>
            {active === "overview" || !entry ? (
              overview
            ) : (
              <div>
                <Space size={8} align="center" style={{ marginBottom: 6 }}>
                  <Title level={4} style={{ margin: 0 }}>
                    {entry.title}
                  </Title>
                  <Tag bordered={false}>{entry.group}</Tag>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    页面代号 {entry.key}
                  </Text>
                </Space>
                <HelpArticle entry={entry} onNavigate={onNavigate} />
              </div>
            )}
          </Card>

          <Card size="small" style={{ marginTop: 12 }} styles={{ body: { paddingTop: 4 } }}>
            <Tabs
              size="small"
              items={[
                {
                  key: "glossary",
                  label: `术语表（${GLOSSARY.length}）`,
                  children: (
                    <Table
                      size="small"
                      pagination={false}
                      rowKey="term"
                      dataSource={GLOSSARY}
                      columns={[
                        { title: "术语", dataIndex: "term", width: 200, render: (value: string) => <Text strong>{value}</Text> },
                        { title: "含义与口径", dataIndex: "meaning" },
                        {
                          title: "出现位置",
                          dataIndex: "where",
                          width: 180,
                          render: (value: string) => <Text type="secondary">{value}</Text>,
                        },
                      ]}
                    />
                  ),
                },
                {
                  key: "faq",
                  label: `常见问题（${FAQ.length}）`,
                  children: (
                    <Space direction="vertical" size={10} style={{ width: "100%" }}>
                      {FAQ.map((item) => (
                        <div key={item.question} className="faq-row">
                          <Text strong style={{ fontSize: 13 }}>
                            {item.question}
                          </Text>
                          <Paragraph style={{ margin: "4px 0 0", fontSize: 13, lineHeight: 1.8, color: "#595959" }}>
                            {item.answer}
                          </Paragraph>
                          {item.page ? (
                            <a style={{ fontSize: 12 }} onClick={() => onNavigate?.(item.page as string)}>
                              去对应页面 →
                            </a>
                          ) : null}
                        </div>
                      ))}
                    </Space>
                  ),
                },
                {
                  key: "shortcuts",
                  label: "快捷键",
                  children: (
                    <Table
                      size="small"
                      pagination={false}
                      rowKey="keys"
                      dataSource={SHORTCUTS}
                      columns={[
                        {
                          title: "按键",
                          dataIndex: "keys",
                          width: 200,
                          render: (value: string) => <Text code>{value}</Text>,
                        },
                        { title: "作用", dataIndex: "action" },
                      ]}
                    />
                  ),
                },
              ]}
            />
          </Card>

          <Text type="secondary" style={{ fontSize: 11, display: "block", marginTop: 10 }}>
            说明与代码同源：如果发现文档和页面对不上，以页面为准并反馈，不要按旧文档操作。
          </Text>
        </Col>
      </Row>
    </div>
  );
}
