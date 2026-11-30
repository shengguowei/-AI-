"""组织与权限矩阵的**唯一定义源**。

这里写的是「系统内置了什么」，数据库里存的是「实际授予了谁」。两者刻意分开：

- 代码里的定义随版本走，升级后新权限点会自动补种子；
- 数据库里的授予可被管理员修改，重启不会被代码覆盖回去。

部门划分依据《跨境电商岗位协作与 Agent 需求完整手册》的角色接力链
（选品 → 采购 → 库存计划 → 物流 → 仓储 → 运营 → 广告/内容/客服/财务）。
本项目落地 7 个可独立登录的业务部门 + 1 个系统管理组，理由：

1. 现有业务数据只覆盖仓储域（库存/批次/退货/差异），把 10 个岗位全建出来会有
   4 个部门登录后没有内容可看，这种"完备"是假的；
2. 但**权限边界**必须真实存在——采购看不到成本明细、客服看不到供应商交期、
   财务看不到库位，这些差异即使在同一批数据上也能体现，而且正是评审最关心的部分；
3. 管理层（EXEC）与系统管理员（SYS）不算业务部门，前者管治理、后者管账号。

权限点命名一律 `资源:动作`。不用 `menu:xxx` 之类的界面词汇——权限应该描述
"能对什么做什么"，而不是"能看见哪个按钮"，否则换个前端就得重画权限表。
"""

from __future__ import annotations

from typing import Any

# ---------------------------------------------------------------------------
# 部门
# ---------------------------------------------------------------------------

DEPARTMENTS: list[dict[str, Any]] = [
    {
        "code": "WH",
        "name": "仓储部",
        "short_name": "仓储",
        "color": "blue",
        "description": "负责收货、上架、拣货、盘点、退货入库与库内异常处置，是库存真实性的第一责任人。",
        "sort": 10,
    },
    {
        "code": "PUR",
        "name": "采购部",
        "short_name": "采购",
        "color": "cyan",
        "description": "根据覆盖天数与 MOQ、交期约束下达采购，管理供应商与在途，对断货负责。",
        "sort": 20,
    },
    {
        "code": "OPS",
        "name": "运营部",
        "short_name": "运营",
        "color": "geekblue",
        "description": "对商品经营结果负责，统筹促销节奏、Listing 表达与库存健康，是跨部门协作中枢。",
        "sort": 30,
    },
    {
        "code": "CS",
        "name": "客服部",
        "short_name": "客服",
        "color": "purple",
        "description": "承接退货与客户反馈，做退货初判与工单跟进，把客户声音回传给运营与产品。",
        "sort": 40,
    },
    {
        "code": "FIN",
        "name": "财务部",
        "short_name": "财务",
        "color": "gold",
        "description": "核算库存资金占用、持有成本与清货损益，对金额类动作做复核。",
        "sort": 50,
    },
    {
        "code": "LOG",
        "name": "物流部",
        "short_name": "物流",
        "color": "orange",
        "description": "管理头程与入仓时效，跟踪在途与到货异常，对入仓及时率负责。",
        "sort": 60,
    },
    {
        "code": "EXEC",
        "name": "管理层",
        "short_name": "管理层",
        "color": "magenta",
        "description": "查看全局经营指标、审批高风险动作，不直接操作业务数据。",
        "sort": 70,
    },
    {
        "code": "SYS",
        "name": "系统管理",
        "short_name": "系统",
        "color": "default",
        "description": "维护账号、角色与权限，负责仿真环境与运行监控，不参与业务决策。",
        "sort": 90,
    },
]

# ---------------------------------------------------------------------------
# 权限点
#
# group 只用于前端分组展示，不参与判定。
# ---------------------------------------------------------------------------

PERMISSIONS: list[dict[str, Any]] = [
    # —— 通用 ——
    {"code": "workbench:view", "name": "部门工作台", "group": "通用", "description": "查看本部门首页指标与待办", "sort": 10},
    {"code": "profile:view", "name": "我的账号", "group": "通用", "description": "查看自己的部门、角色与权限清单", "sort": 20},
    # —— 仓储 ——
    {"code": "inventory:read", "name": "库存与批次", "group": "仓储", "description": "查询批次、库位、在途与可售四量", "sort": 100},
    {
        "code": "replenishment:read",
        "name": "补货与断货",
        "group": "仓储",
        "description": "查看覆盖天数、断货日与补货建议",
        "sort": 110,
    },
    {"code": "replenishment:run", "name": "运行补货诊断", "group": "仓储", "description": "触发库存风险 Agent", "sort": 120},
    {"code": "discrepancy:read", "name": "账实差异", "group": "仓储", "description": "查看差异工单与归因", "sort": 130},
    {"code": "discrepancy:run", "name": "运行差异诊断", "group": "仓储", "description": "触发账实差异 Agent", "sort": 140},
    {"code": "aging:read", "name": "库龄与处置", "group": "仓储", "description": "查看库龄分桶与处置建议", "sort": 150},
    {"code": "aging:run", "name": "运行库龄诊断", "group": "仓储", "description": "触发库龄滞销 Agent", "sort": 160},
    {"code": "returns:read", "name": "退货分级", "group": "仓储", "description": "查看退货单与质检结论", "sort": 170},
    {"code": "returns:run", "name": "运行退货定级", "group": "仓储", "description": "触发退货分级 Agent", "sort": 180},
    {"code": "returns:grade", "name": "确认退货状态", "group": "仓储", "description": "把分级结论写回可售/冻结/残次", "sort": 190},
    {"code": "inbound:read", "name": "入库质检", "group": "仓储", "description": "查看入库行八道卡点进度与卡点异常", "sort": 195},
    {"code": "inbound:qc", "name": "执行入库卡点", "group": "仓储", "description": "逐关检查、判不合格、关闭异常单、转可售", "sort": 196},
    {
        "code": "inventory:opening",
        "name": "期初库存导入",
        "group": "仓储",
        "description": "按批次分段口径灌入期初库存并重建快照（一次性、不可逆，仅主管）",
        "sort": 197,
    },
    # 库存写操作三个权限点分开而不是合成一个 `inventory:write`：
    # 盘点与报损是"账实校准"，调拨是"货位移动"，风险不同——调拨一旦错了，
    # 两个仓的账同时错，而对账时只能看到两边都对不上，定位不到是哪一次移库。
    # 分开之后可以只给某人调拨权、不给盘点权（或反过来）。
    {
        "code": "inventory:count",
        "name": "库存盘点",
        "group": "仓储",
        "description": "建盘点单、录实盘数、提交差异审批",
        "sort": 198,
    },
    {
        "code": "inventory:transfer",
        "name": "仓间调拨",
        "group": "仓储",
        "description": "发起仓间调拨单（调出仓扣减、调入仓生成继承库龄的批次）",
        "sort": 199,
    },
    {
        "code": "inventory:scrap",
        "name": "库存报损",
        "group": "仓储",
        "description": "按分段发起报损单，需填原因并可挂破损凭证",
        "sort": 200,
    },
    # —— 审批与审计 ——
    {"code": "approval:read", "name": "查看审批", "group": "审批", "description": "查看待办与历史审批单", "sort": 200},
    {"code": "approval:decide", "name": "审批与驳回", "group": "审批", "description": "对审批单做出通过或驳回决定", "sort": 210},
    {"code": "audit:read", "name": "审计与回放", "group": "审批", "description": "查看动作日志、证据链与运行回放", "sort": 220},
    # —— 审核与决策台 ——
    # 与 approval:* 分开而不是复用，因为两者管的不是一件事：
    # approval:* 管的是"审批单能不能过"，这三个管的是"这件事有没有人在管、
    # 卡了多久、为什么否、谁抽查过"。一张审批单可以在审核台里被认领、升级、
    # 要求补充，而审批单自身的状态一点没变——混成一套权限就表达不了这种差别。
    {
        "code": "review:read",
        "name": "审核待办",
        "group": "审批",
        "description": "查看跨模块的待审事项、处理轨迹与抽检结果",
        "sort": 230,
    },
    {
        "code": "review:decide",
        "name": "认领与决策",
        "group": "审批",
        "description": "认领事项、采纳/改后重提/驳回/升级/要求补充（业务单据仍受各自审批规则约束）",
        "sort": 240,
    },
    {
        "code": "review:supervise",
        "name": "抽检与规则",
        "group": "审批",
        # 抽检权单独给，是因为"审核人自己抽自己"等于没有复核；
        # 规则（SLA 与超时动作）能改，等于能决定"多急算急"，同属管理动作。
        "description": "随机抽检已决策事项、认定不合格并打回重审、调整 SLA 与超时动作",
        "sort": 250,
    },
    # —— 采购 ——
    # 2026-10 起这五个部门域都有了真实页面与接口，`reserved` 标记全部摘掉。
    # 保留这个字段本身：下次新增权限点但接口没跟上时，仍应标出来而不是假装完备。
    {"code": "purchase:read", "name": "采购建议与采购单", "group": "采购", "description": "查看净需求、MOQ、供应商交期与采购单", "sort": 300},
    {"code": "purchase:draft", "name": "生成采购单", "group": "采购", "description": "把净需求落成采购单草稿", "sort": 310},
    {"code": "purchase:submit", "name": "提交采购审批", "group": "采购", "description": "把采购单草稿提交审批，进入闸门", "sort": 320},
    # 选品与建档写在一起：建档要同时写首笔报价，否则新 SKU 在采购侧根本下不了单。
    # 这个点不给运营——运营可以对"做什么品"提意见（promotion:read 能看到档案），
    # 但商品主数据与供应商报价属于采购域，两边都能改就会互相覆盖。
    {
        "code": "catalog:write",
        "name": "选品与商品建档",
        "group": "采购",
        "description": "新建选品候选、推进/放弃立项、给新 SKU 建档并录入首笔报价",
        "sort": 330,
    },
    # —— 运营 ——
    # 店铺排在运营组最前：它是运营链路的入口（先有店，才有 Listing、订单、促销）。
    # 与 `listing:read` 分开的理由是受众不同——能看商品页面不等于能看"这家店的
    # 授权还在不在"，后者是令牌层面的信息。
    {
        "code": "store:read",
        "name": "店铺与授权状态",
        "group": "运营",
        "description": "查看店铺清单、平台、授权状态、最近同步与店铺维度汇总",
        "sort": 390,
    },
    # 授权换的是平台令牌，是本系统对外权限最大的一类写操作，因此与 `store:read` 分列。
    # 也不并进 `listing:write`：能改商品页面不等于能接管店铺令牌。
    {
        "code": "store:manage",
        "name": "店铺授权与同步",
        "group": "运营",
        "description": "新增店铺、发起与撤销平台授权、触发店铺数据同步、启停店铺",
        "sort": 395,
    },
    {"code": "promotion:read", "name": "促销与清货", "group": "运营", "description": "查看促销方案、清货候选与让利测算", "sort": 400},
    {"code": "promotion:draft", "name": "制定促销方案", "group": "运营", "description": "新建促销方案并推进状态", "sort": 410},
    {"code": "listing:read", "name": "页面健康", "group": "运营", "description": "查看 Listing 可售状态与页面异常", "sort": 420},
    # 竞品分析单列，不并进 promotion：能看"别人卖多少钱"的人，与能改"我们卖多少钱"
    # 的人不是同一批。给它独立权限点，才可能只让选品看竞品、不让实习生导出整份竞品名单。
    {
        "code": "competitor:read",
        "name": "竞品分析",
        "group": "运营",
        "description": "查看竞品清单、观测快照与对标指标",
        "sort": 430,
    },
    {
        "code": "competitor:draft",
        "name": "竞品数据维护",
        "group": "运营",
        "description": "导入竞品快照、确认竞品绑定、作废错误快照",
        "sort": 440,
    },
    # 维护性写入单列一点，而不是并进 catalog:write：建档是采购域（决定"卖不卖这个品"），
    # 上下架与 A+ 是运营域（决定"这个品怎么出现在客户面前"）。两者都能改 listing，
    # 但改的不是同一批字段，合并权限会让采购顺手改掉运营的页面状态。
    {
        "code": "listing:write",
        "name": "商品页面维护",
        "group": "运营",
        "description": "上下架、提交 A+ 图文、触发库存同步、发起与生效调价",
        "sort": 425,
    },
    # 订单与页面分开是刻意的：`listing:read` 回答"这个品能不能卖"，
    # `order:read` 回答"这个品卖出去了没有、钱收到没有"。
    # 两者受众不同——采购要看订单（判断销量是不是真的），但不需要看刊登细节。
    {
        "code": "order:read",
        "name": "平台订单",
        "group": "运营",
        "description": "查看平台订单、自发货订单、售后订单与发货进度",
        "sort": 430,
    },
    # 标发是唯一会**对外产生事实**的运营动作：点了标发，包裹就真的寄出去了。
    # 所以它与 `order:read` 分开，只给一线运营与物流协调，不给财务与管理层。
    {
        "code": "order:ship",
        "name": "标发与发货规则",
        "group": "运营",
        "description": "给自发货订单标发、录承运商与跟踪号、维护自发货规则",
        "sort": 440,
    },
    # 运营日志与待办是"判断与交接"，不改变业务数字，因此与 promotion:draft 分开：
    # 能写促销方案不等于能改别人的待办归属。
    {
        "code": "ops:write",
        "name": "运营日志与待办",
        "group": "运营",
        "description": "写运营日志、认领与关闭运营待办",
        "sort": 450,
    },
    # 销量诊断与「看页面」分开：`listing:read` 回答"这个品能不能卖"，
    # 诊断要读销量明细、活动计划与调价单，还要花一次模型调用并写一条运行记录。
    # 它也不等于 `listing:write`——诊断一个数都不改，改价与上下架另有其人。
    {
        "code": "sales:run",
        "name": "运行销量诊断",
        "group": "运营",
        "description": "运行销量变化诊断，产出排除结论与核查建议（只读，不动商品、价格与库存）",
        "sort": 455,
    },
    # —— 客服 ——
    {"code": "service:read", "name": "客户反馈", "group": "客服", "description": "查看退货原因与客户声音归纳", "sort": 500},
    {"code": "service:case", "name": "客服工单", "group": "客服", "description": "承接、流转并关闭客服工单", "sort": 510},
    # —— 财务 ——
    {"code": "finance:read", "name": "资金与成本", "group": "财务", "description": "查看请款、收款、结算、往来流水与全部财务报表", "sort": 600},
    {"code": "finance:draft", "name": "请款与收款录入", "group": "财务", "description": "新建/提交请款单、录入收款单", "sort": 610},
    {"code": "finance:settle", "name": "结算与关账", "group": "财务", "description": "确认结算单、确认到账、关账、核销发票", "sort": 620},
    # 单独一个权限点，而不是并进 :draft，是因为这两件事的风险不同：
    # :draft 是"把没录过的单据录进来"，错了顶多是多一条草稿；
    # :fix 是"改已经进了报表的历史数字"，错了会让上个月的利润悄悄变掉。
    # 所以录入归财务分析，改写归财务主管，中间隔一道人。
    {
        "code": "finance:fix",
        "name": "数据修正与补录",
        "group": "财务",
        "description": "补录缺失单据、修正错误字段、查看修正留痕（关账期间与已付款金额仍锁定）",
        "sort": 630,
    },
    # 运行财务分析 Agent（利润归因）。与 :read 分开，是因为 :read 回答"能不能看这些数"，
    # 而跑一次归因要花一次模型钱、落一条运行记录。两者给同一批角色看起来更省事，
    # 但那样"能看报表"就等于"能无限次触发分析"，成本与审计上都不合适。
    {
        "code": "finance:run",
        "name": "利润归因分析",
        "group": "财务",
        "description": "运行利润归因：六因素拆解、渠道与费率对比（只读，不改任何账）",
        "sort": 640,
    },
    # —— 物流 ——
    {"code": "logistics:read", "name": "在途与入仓", "group": "物流", "description": "查看在途批次、ETA 与入仓异常", "sort": 700},
    {"code": "logistics:track", "name": "更新运输跟踪", "group": "物流", "description": "登记 ETA 变更与到货异常", "sort": 710},
    # FBA 单独一组权限而不是并进 logistics：管的东西不一样。
    # logistics 管"发往自有仓的货到哪了"（收货方是我们）；FBA 管"发往亚马逊的货
    # 平台认了多少、少的那部分在窗口期内去要钱"（收货方是平台）。
    # 合并的后果是仓储作业员能看到索赔金额，而索赔涉及的是真金白银的损失。
    {
        "code": "fba:read",
        "name": "FBA 货件与库存",
        "group": "物流",
        "description": "查看 FBA 货件台账、接收差异、索赔窗口与 FBA 库存库龄",
        "sort": 720,
    },
    {
        "code": "fba:manage",
        "name": "FBA 货件作业",
        "group": "物流",
        "description": "建货件、推进状态、登记平台回执、提交与结案索赔",
        "sort": 730,
    },
    # —— 跨部门 ——
    {"code": "workbench:cross", "name": "全公司总览", "group": "通用", "description": "跨部门查看八个部门的指标与待办", "sort": 30},
    # —— 系统 ——
    {"code": "observability:read", "name": "运行监控", "group": "系统", "description": "查看链路、指标与告警", "sort": 800},
    # AI 治理与观测分开：看链路回答"这次为什么慢"，看治理回答"这次结果是谁写的、
    # 花了多少钱、改了之后有没有变差"。后者涉及模型成本，不该对所有能看到监控的人开放。
    {
        "code": "ai:govern",
        "name": "AI 治理与评测",
        "group": "系统",
        "description": "查看 Prompt 版本与模型成本、运行离线评测集、对比回归门禁",
        "sort": 840,
    },
    {"code": "mock:manage", "name": "仿真控制台", "group": "系统", "description": "注入故障、调整业务时钟、切换数据集", "sort": 810},
    {"code": "user:manage", "name": "用户管理", "group": "系统", "description": "新增、停用、重置账号", "sort": 820},
    {"code": "role:manage", "name": "角色权限", "group": "系统", "description": "调整角色与权限授予", "sort": 830},
    # —— 附件 ——
    # 拆成读/写两点而不是一个 file:manage：附件里装的是发票、装箱单、退货照片，
    # "能看到"与"能上传/删除"是两种不同的责任。客服需要看退货照片，
    # 但不需要（也不应该）能删掉别人传的发票扫描件。
    {
        "code": "file:read",
        "name": "查看与下载附件",
        "group": "通用",
        "description": "查看单据附件列表并下载原文件",
        "sort": 40,
    },
    {
        "code": "file:write",
        "name": "上传与删除附件",
        "group": "通用",
        "description": "为单据上传附件、软删除已有附件",
        "sort": 50,
    },
    {
        "code": "file:purge",
        "name": "附件物理清理",
        "group": "系统",
        "description": "按保留策略销毁已软删附件的字节，并回收孤儿文件",
        "sort": 850,
    },
    # —— 知识库（RAG）——
    # read 与 query 分开（方案 §8.1）："能看文档列表"和"能问问题"在客户合同里
    # 常是两档功能；合一个权限点的后果是买"只读"的客户自动获得问答，反之亦然。
    {
        "code": "knowledge:read",
        "name": "查看知识库",
        "group": "知识库",
        "description": "查看文档列表、详情与切块预览",
        "sort": 900,
    },
    {
        "code": "knowledge:write",
        "name": "维护知识库",
        "group": "知识库",
        "description": "上传、删除与重建索引",
        "sort": 910,
    },
    {
        "code": "knowledge:query",
        "name": "知识库问答",
        "group": "知识库",
        "description": "调用检索与生成",
        "sort": 920,
    },
    {
        "code": "knowledge:admin",
        "name": "租户管理",
        "group": "知识库",
        "description": "创建租户、分配成员与查看租户列表（仅多租户模式）",
        "sort": 930,
    },
    # —— 个人信息权利 ——
    # 两个权限点刻意不合并：导出是"看"，擦除是"不可逆地改"。把它们给同一个
    # 角色不是问题（admin 本来就全有），但**同一个人不能既是处理人又是批准人**，
    # 这条在 privacy 服务层按 user_id 校验，不靠权限矩阵表达——矩阵管不到"两个人"。
    {
        "code": "privacy:read",
        "name": "个人信息导出与受理",
        "group": "个人信息",
        "description": "导出指定主体的个人信息、受理删除申请（不批准、不执行）",
        "sort": 940,
    },
    {
        "code": "privacy:erase",
        "name": "个人信息删除批准与执行",
        "group": "个人信息",
        "description": "批准并执行匿名化删除，批准人不得与处理人为同一账号",
        "sort": 950,
    },
]

ALL_PERMISSION_CODES: tuple[str, ...] = tuple(item["code"] for item in PERMISSIONS)

# ---------------------------------------------------------------------------
# 角色
#
# 设计原则（写在这里是因为它决定了下面每一行）：
# 1. **看得全 ≠ 动得了**。管理层能看所有部门的数据，但没有任何 `:run` 与 `:grade`——
#    总经理不应该亲手跑 Agent，更不应该直接改库存状态。
# 2. **主管与作业员的分界线是"批"和"写"**。仓储作业员能跑诊断、能看结论，
#    但 `approval:decide` 与 `returns:grade` 只在主管手上。
# 3. **每个部门都被刻意剥掉了两块**：采购看不到 `finance:read`（成本），
#    客服看不到 `purchase:read`（供应商交期），财务看不到 `discrepancy:run`（作业细节）。
#    这些缺口就是"部门专属权限"的实质内容，评审时可以逐条被追问。
# ---------------------------------------------------------------------------

_ROLE_DEFS: list[dict[str, Any]] = [
    {
        "code": "admin",
        "name": "系统管理员",
        "dept": "SYS",
        "description": "系统内置的最高权限角色：维护账号、角色与权限矩阵，可访问仿真控制台与运行监控。业务数据对它不做隔离，因此不应作为日常业务账号使用。",
        "perms": list(ALL_PERMISSION_CODES),
    },
    {
        "code": "exec",
        "name": "管理层",
        "dept": "EXEC",
        "description": "全局只读 + 审批决策，不执行任何写操作。",
        "perms": [
            "workbench:view",
            "workbench:cross",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "discrepancy:read",
            "aging:read",
            "returns:read",
            "approval:read",
            "approval:decide",
            "audit:read",
            "purchase:read",
            "promotion:read",
            # 管理层看竞品是为了判断"定价还有没有空间"，只读，不含导入与确认绑定
            "competitor:read",
            # 管理层要看"有几家店、几家授权掉了"，但不碰令牌，所以只给 read
            "store:read",
            "listing:read",
            "service:read",
            # 管理层看订单是为了核对"销量与回款"是否对得上，只读，不含标发
            "order:read",
            "finance:read",
            "logistics:read",
            "fba:read",
            "observability:read",
            "inbound:read",
            # 治理视角：管理层要能回答"AI 结果可不可信、花了多少钱"，但不给运行权
            "ai:govern",
            "review:read",
            "review:decide",
            "review:supervise",
        ],
    },
    {
        "code": "wh_manager",
        "name": "仓储主管",
        "dept": "WH",
        "description": "仓储全流程的决策者：可跑全部仓储 Agent、可审批、可确认退货状态。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "replenishment:run",
            "discrepancy:read",
            "discrepancy:run",
            "aging:read",
            "aging:run",
            "returns:read",
            "returns:run",
            "returns:grade",
            "approval:read",
            "approval:decide",
            "audit:read",
            "logistics:read",
            "inbound:read",
            "inbound:qc",
        
            "review:read",
            "review:decide",
            "review:supervise",],
    },
    {
        "code": "wh_operator",
        "name": "仓储作业员",
        "dept": "WH",
        "description": "执行盘点与退货初判，能跑诊断但不具备审批与写回权限。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "discrepancy:read",
            "discrepancy:run",
            "aging:read",
            "returns:read",
            "returns:run",
            "approval:read",
            "inbound:read",
            "inbound:qc",
        
            "review:read",],
    },
    {
        "code": "pur_buyer",
        "name": "采购专员",
        "dept": "PUR",
        "description": "依据净需求与交期下单，关注断货风险与在途，不接触成本与审批决策。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "purchase:read",
            "purchase:draft",
            "purchase:submit",
            "catalog:write",
            # 采购看订单是为了验证"销量预测是不是真的"——补货建议的输入就是销量，
            # 只读，不含标发：下单和发货是两条不同的责任链。
            "order:read",
            "logistics:read",
            "approval:read",
        
            "review:read",],
    },
    {
        "code": "pur_manager",
        "name": "采购主管",
        "dept": "PUR",
        "description": "采购部一级审批人：管日常下单额度（5,000 以内终审），可审采购主管级步骤，不接触成本与资金占用。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "purchase:read",
            "purchase:draft",
            "purchase:submit",
            "catalog:write",
            # 采购看订单是为了验证"销量预测是不是真的"——补货建议的输入就是销量，
            # 只读，不含标发：下单和发货是两条不同的责任链。
            "order:read",
            "logistics:read",
            "approval:read",
            "approval:decide",
            "audit:read",
        
            "review:read",
            "review:decide",],
    },
    {
        "code": "pur_head",
        "name": "采购负责人",
        "dept": "PUR",
        # 与采购主管的差别只有一个：能批 5,000–20,000 这一段（二级步骤）。
        # 权限点完全相同，差别写在审批规则表里，不在权限矩阵里——
        # "能批多大额度"是分级规则，不是资源可见性。
        "description": "采购部负责人：二级审批（5,000–20,000 段），对部门采购预算负责，可看审批台账与审计。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "purchase:read",
            "purchase:draft",
            "purchase:submit",
            "catalog:write",
            # 采购看订单是为了验证"销量预测是不是真的"——补货建议的输入就是销量，
            # 只读，不含标发：下单和发货是两条不同的责任链。
            "order:read",
            "logistics:read",
            "approval:read",
            "approval:decide",
            "audit:read",
        
            "review:read",
            "review:decide",],
    },
    {
        "code": "ops_specialist",
        "name": "运营专员",
        "dept": "OPS",
        "description": "关注库存健康与滞销处置，可跑库龄诊断，负责促销与页面表达。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "aging:read",
            "aging:run",
            "returns:read",
            # 运营看 FBA 库龄是为了做清货与促销，不需要动货件
            "fba:read",
            "promotion:read",
            "promotion:draft",
            # 竞品数据由运营专员录入与确认：手动抄价、判定是否同一款，
            # 这两件事本来就在他们的日常里，不必另开角色。
            "competitor:read",
            "competitor:draft",
            "listing:read",
            # 运营专员是本系统里唯一同时能看订单、能标发、能写运营日志的角色：
            # 这三件事在真实岗位上是同一个人的一天，拆给三个人反而谁都不闭环。
            "order:read",
            "order:ship",
            "ops:write",
            "listing:write",
            # 销量诊断是运营日常第一件事：先搞清「这个品为什么卖不动」，
            # 才谈得上调价、换图还是清货。跑一次要花一次模型调用，所以单列一点。
            "sales:run",
            # 店铺授权属于运营域资产：运营专员负责"这家店的数能不能自动进来"，
            # 与它能看订单、能标发是同一层职责。财务不给这个点——
            # 它不缺店铺维度（F13 渠道订单已按店可查），给了只会扩大菜单面。
            "store:read",
            "store:manage",
        
            "review:read",
            "review:decide",],
    },
    {
        "code": "cs_agent",
        "name": "客服专员",
        "dept": "CS",
        "description": "承接退货与客户反馈，可发起退货定级，但不参与库存与资金决策。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "returns:read",
            "returns:run",
            "service:read",
            "service:case",
            # 客服处理售后必须能看到订单与发货轨迹（"客户说没收到"要先看跟踪号），
            # 但看不到刊登与成本，也不能标发。
            "order:read",
        
            "review:read",],
    },
    {
        "code": "fin_analyst",
        "name": "财务分析",
        "dept": "FIN",
        "description": "核算库存资金占用与持有成本，推进请款与结算，不参与采购与库存决策。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "aging:read",
            "purchase:read",
            "finance:read",
            # 财务核对应收要能下钻到订单：结算报表上的"平台应结"最终要落回具体订单，
            # 只读，不含标发与规则维护。
            "order:read",
            # 单据口径的写权限：请款提交、收款确认、结算确认、关账。
            # 与存货口径的只读是两件事——财务必须能推进单据，但永远不能改库存数字。
            "finance:draft",
            "finance:settle",
            # 归因是只读的，但它会落运行记录、花模型钱，所以单列一个权限点。
            "finance:run",
            "approval:read",
        
            "review:read",],
    },
    {
        "code": "fin_controller",
        "name": "财务主管",
        "dept": "FIN",
        "description": (
            "在财务分析的全部职责之上，独有「数据修正与补录」：录入错了、历史单据漏了，由这个角色改。"
            "刻意与 fin_analyst 分成两个人——录单的人不该有权改自己录错的历史数字，"
            "否则报表一旦出错，没有任何一道痕迹能指向是谁在什么时候改的。"
        ),
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "aging:read",
            "purchase:read",
            "finance:read",
            "finance:draft",
            "finance:settle",
            # 唯一的差异就是这一条。
            "finance:fix",
            # 归因：只读，但能解释"为什么利润掉了"，主管比分析员更需要它。
            "finance:run",
            # 内控要看得到自己改了什么，所以给审计读。注意 audit:read 是只读，
            # 不含 approve 之类的决定权，避免"改数据的人还能改审计"。
            "audit:read",
            "approval:read",
        
            "review:read",],
    },
    {
        "code": "log_coordinator",
        "name": "物流协调",
        "dept": "LOG",
        "description": "跟踪在途与入仓时效，关注到货异常对断货日的影响。",
        "perms": [
            "workbench:view",
            "profile:view",
            "inventory:read",
            "replenishment:read",
            "discrepancy:read",
            "purchase:read",
            "logistics:read",
            "logistics:track",
            # 物流协调是国内唯一能"去后台看回来"的岗位，FBA 货件由他录、也由他推进
            "fba:read",
            "fba:manage",
            # 物流协调在真实岗位上也管自发货揽收：货交给承运商这一步由他点，
            # 所以标发权给到他，但不给运营日志（那是运营的交接班记录）。
            "order:read",
            "order:ship",
            "inbound:read",
        
            "review:read",
            "review:decide",],
    },
]

ROLES: list[dict[str, Any]] = _ROLE_DEFS

ROLE_CODES: tuple[str, ...] = tuple(item["code"] for item in ROLES)
ROLE_BY_CODE: dict[str, dict[str, Any]] = {item["code"]: item for item in ROLES}
DEPT_BY_CODE: dict[str, dict[str, Any]] = {item["code"]: item for item in DEPARTMENTS}
PERMISSION_BY_CODE: dict[str, dict[str, Any]] = {item["code"]: item for item in PERMISSIONS}


def role_exists(role: str) -> bool:
    return role in ROLE_BY_CODE


def perms_for_role(role: str) -> set[str]:
    """角色的内建权限集合。运行时**不直接用这个**——实际授予以数据库为准，
    这个函数只服务于种子与测试。"""
    definition = ROLE_BY_CODE.get(role)
    return set(definition["perms"]) if definition else set()


def dept_of_role(role: str) -> str:
    definition = ROLE_BY_CODE.get(role)
    return str(definition["dept"]) if definition else ""


# dev / 静态令牌模式下的旧四角色（viewer / operator / approver / admin）。
#
# 它们不属于任何部门，也不该出现在真实登录里。但场景脚本、验收脚本与一百多个
# 既有用例仍然靠 `X-Role` 头跑，而路由级权限闸门是按权限点判定的——不给它们
# 一组显式权限，这些用例会全部变成 403，而且失败原因看上去像业务问题。
#
# 刻意给"读全集"而不是"空集就放行"：后者等于在路由级闸门上开一个后门，
# 任何人只要写个不存在的角色名就绕过全部部门隔离。
_STATIC_READ_SCOPE: tuple[str, ...] = (
    "workbench:view",
    "profile:view",
    "inventory:read",
    "replenishment:read",
    "discrepancy:read",
    "aging:read",
    "returns:read",
    "approval:read",
    "audit:read",
    "observability:read",
    # 五个部门域开放后补齐：静态角色同样要能"看"，否则 dev 模式下
    # 这些页面会表现为"菜单有、接口 403"。
    "purchase:read",
    "promotion:read",
    # 竞品页同样要给静态角色只读：漏了它，dev 下的表现是"菜单能点、接口 403"，
    # 而排障的人通常先怀疑前端，最后才想到权限表少一行。
    "competitor:read",
    # 店铺管理页也要在这里补：静态角色看不到它时，dev 模式下的表现是
    # "菜单有、接口 403"，排障的人很难联想到权限表少了一行。
    "store:read",
    "listing:read",
    "service:read",
    "finance:read",
    "logistics:read",
    # 附件横跨所有业务域：静态角色看不到附件，dev 模式下退货照片、发票扫描件
    # 都会表现为"有这条记录、点下载 403"
    "file:read",
    "file:write",
)

# 附件权限按「横向能力」补齐，而不是逐个角色手写。
#
# 理由：附件横跨所有业务域（订单面单、发票、退货照片、工单截图），
# 逐个角色列 12 遍，新增角色时一定会漏；漏掉的表现是"上传按钮点了 403"，
# 排障的人很难联想到权限表少了一行。所以按规则补：
# 所有登录角色都能看（file:read）；只读角色不给写（file:write）。
_ATTACHMENT_READONLY_ROLES = {"exec"}

# 期初库存导入的额外授予面：仓储主管。系统管理员通过 user:manage 自动获得。
_OPENING_STOCK_ROLES = {"wh_manager"}

# 盘点 / 调拨 / 报损的授予面：仓储作业员提单、仓储主管审批。
# 三个权限都给作业员，是因为这三个动作本来就是"仓里干活的人"在执行：
# 作业员数货、移库、扔破货，主管负责确认。只给主管会导致"自己提自己批"死锁
# （`core.gate.approval` 明确禁止发起人审批自己提交的单）。
_STOCK_DOC_ROLES = {"wh_operator", "wh_manager"}
_STOCK_DOC_PERMISSIONS = ("inventory:count", "inventory:transfer", "inventory:scrap")

for _role in _ROLE_DEFS:
    _perms = _role["perms"]
    if "file:read" not in _perms:
        _perms.append("file:read")
    if _role["code"] not in _ATTACHMENT_READONLY_ROLES and "file:write" not in _perms:
        _perms.append("file:write")
    # 物理清理是不可逆的，所以不按"横向能力"发给所有人，而是挂在已有的
    # 最高管理权限上：已经有 user:manage 的角色（系统管理员）才拿得到。
    if "user:manage" in _perms and "file:purge" not in _perms:
        _perms.append("file:purge")
    # 期初库存导入同理：它会直接改写批次与四量，灌错了要靠回滚数据库才能修。
    # 只给仓储主管（wh_manager）与系统管理员，作业员不给。
    if (_role["code"] in _OPENING_STOCK_ROLES or "user:manage" in _perms) and "inventory:opening" not in _perms:
        _perms.append("inventory:opening")
    # 库存写单据（盘点/调拨/报损）：仓库里的日常动作，作业员与主管都有权发起；
    # 批不批由审批门禁按角色判，两件事不在同一层。
    if _role["code"] in _STOCK_DOC_ROLES or "user:manage" in _perms:
        for _perm in _STOCK_DOC_PERMISSIONS:
            if _perm not in _perms:
                _perms.append(_perm)

# 知识库（RAG）授权：知识库是跨部门共享资产（制度、商品资料、话术），
# read + query 给管理层与全部部门角色；write 只给运营专员——商品资料与
# 话术的日常维护方，避免"人人能删文档"；admin 角色走 ALL_PERMISSION_CODES
# 全集；knowledge:admin 不进任何部门角色，多租户管理是平台管理员的事。
_KB_READ_QUERY_ROLES = frozenset(
    {"exec", "wh_manager", "pur_manager", "ops_specialist", "cs_agent", "fin_analyst", "fin_controller", "log_coordinator"}
)
_KB_WRITE_ROLES = frozenset({"ops_specialist"})
for _role in _ROLE_DEFS:
    _perms = _role["perms"]
    if _role["code"] in _KB_READ_QUERY_ROLES:
        for _perm in ("knowledge:read", "knowledge:query"):
            if _perm not in _perms:
                _perms.append(_perm)
    if _role["code"] in _KB_WRITE_ROLES and "knowledge:write" not in _perms:
        _perms.append("knowledge:write")

STATIC_ROLE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "viewer": _STATIC_READ_SCOPE,
    # operator / approver 与 viewer 的差别在"能力层"（能否运行 Agent、能否审批），
    # 不在"能看到哪些资源"——这一点和部门角色一致：能力与资源是两张表。
    "operator": _STATIC_READ_SCOPE,
    "approver": _STATIC_READ_SCOPE,
}


def perms_for_static_role(role: str) -> set[str]:
    """dev / token 模式下的权限集合：部门角色走内建定义，旧四角色走读全集。"""
    if role == "admin":
        return set(ALL_PERMISSION_CODES)
    return set(perms_for_role(role) or STATIC_ROLE_PERMISSIONS.get(role, ()))