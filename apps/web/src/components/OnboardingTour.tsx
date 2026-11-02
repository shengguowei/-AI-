import { useCallback, useEffect, useState } from "react";
import { Button, Space, Typography } from "antd";

const { Text, Title } = Typography;

type Step = {
  target: string;
  title: string;
  desc: string;
  /** 气泡放哪一侧。目标在底部时放上面，否则会被视口裁掉 */
  placement?: "bottom" | "top" | "right" | "left";
};

const STEPS: Step[] = [
  {
    target: '[data-tour="module-nav"]',
    title: "① 顶部一级模块",
    desc: "七个业务模块横排：工作台、仓储作业、采购与物流、运营与客服、财务与成本、决策与审计、组织与系统。只显示你有权限的模块。",
    placement: "bottom",
  },
  {
    target: '[data-tour="side-menu"]',
    title: "② 左侧二级菜单",
    desc: "当前模块下的页面。切换顶部模块时这里跟着换，不会再出现「一屏几十个菜单项」。",
    placement: "right",
  },
  {
    target: '[data-tour="tabs"]',
    title: "③ 多页签工作区",
    desc: "点开的页面会留在这里，来回跳不会丢筛选条件。右键可关闭其他页签，中键直接关掉。",
    placement: "bottom",
  },
  {
    target: '[data-tour="todo"]',
    title: "④ 待办中心",
    desc: "跨模块的「今天该处理什么」：待审批、在检未放行、库存风险、差异、退货、工单。只统计你有权限的模块。",
    placement: "bottom",
  },
  {
    target: '[data-tour="assistant"]',
    title: "⑤ AI 助手（Ctrl + J）",
    desc: "直接用一句话问数字或流程。数字来自系统确定性计算，每条答案都带依据表；没有权限的问题会直接告诉你缺什么。",
    placement: "bottom",
  },
  {
    target: '[data-tour="page-help"]',
    title: "⑥ 本页使用说明",
    desc: "任意页面点这里（或按 ?）就能看到这页解决什么问题、字段怎么算、步骤和会卡住的地方。按 Ctrl+K 还能全局搜。",
    placement: "bottom",
  },
];

const SEEN_KEY = "wh.tour.done.v1";

export function tourDone(): boolean {
  try {
    return localStorage.getItem(SEEN_KEY) === "1";
  } catch {
    return true; // 隐私模式下存不了，就当已看过，不要每次刷新都弹
  }
}

export function markTourDone(): void {
  try {
    localStorage.setItem(SEEN_KEY, "1");
  } catch {
    // 忽略
  }
}

export function resetTour(): void {
  try {
    localStorage.removeItem(SEEN_KEY);
  } catch {
    // 忽略
  }
}

/**
 * 新手引导。
 *
 * 六个步骤对应六件"不看就不知道"的事：模块在哪、菜单怎么变、页签会不会留、
 * 待办算谁的、AI 能问什么、说明在哪。都是**界面结构**层面的，不讲业务——
 * 业务口径在帮助文档里，讲一屏也记不住。
 *
 * 三个实现上的保守选择：
 * 1. 目标不存在就跳过那一步，而不是硬指一个空位置（页面改版后引导不能卡死）；
 * 2. 遮罩只拦点击、不拦滚动，滚到底能看见被高亮的元素；
 * 3. 状态存 localStorage，且"存不进去"当成已看过——宁可少弹，不可每次登录都弹。
 */
export default function OnboardingTour({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [index, setIndex] = useState(0);
  const [rect, setRect] = useState<DOMRect | null>(null);

  const step = STEPS[index];

  const measure = useCallback(() => {
    if (!open || !step) return;
    const element = document.querySelector(step.target);
    setRect(element ? element.getBoundingClientRect() : null);
  }, [open, step]);

  useEffect(() => {
    setIndex(0);
  }, [open]);

  useEffect(() => {
    measure();
    if (!open) return;
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", measure, true);
    return () => {
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
  }, [measure, open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        markTourDone();
        onClose();
      } else if (event.key === "ArrowRight") {
        setIndex((prev) => Math.min(prev + 1, STEPS.length - 1));
      } else if (event.key === "ArrowLeft") {
        setIndex((prev) => Math.max(prev - 1, 0));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const finish = () => {
    markTourDone();
    onClose();
  };

  const next = () => {
    if (index >= STEPS.length - 1) finish();
    else setIndex(index + 1);
  };

  const pad = 6;
  const box = rect
    ? {
        top: Math.max(rect.top - pad, 0),
        left: Math.max(rect.left - pad, 0),
        width: rect.width + pad * 2,
        height: rect.height + pad * 2,
      }
    : null;

  // 气泡位置：优先放目标下方；下方空间不足则翻到上方
  const bubbleWidth = 340;
  const bubbleStyle: React.CSSProperties = (() => {
    if (!box) {
      return { top: "50%", left: "50%", transform: "translate(-50%, -50%)", width: bubbleWidth };
    }
    const below = box.top + box.height + 14;
    const flip = below + 200 > window.innerHeight;
    const top = flip ? Math.max(box.top - 14 - 190, 12) : below;
    const left = Math.min(Math.max(box.left + box.width / 2 - bubbleWidth / 2, 12), window.innerWidth - bubbleWidth - 12);
    return { top, left, width: bubbleWidth };
  })();

  return (
    <div className={`tour-root${box ? "" : " is-bare"}`} role="dialog" aria-label="新手引导">
      <div className="tour-blocker" />
      {box ? <div className="tour-hole" style={box} /> : null}
      <div className="tour-bubble" style={bubbleStyle}>
        <Text type="secondary" style={{ fontSize: 11 }}>
          {index + 1} / {STEPS.length}
        </Text>
        <Title level={5} style={{ margin: "4px 0 6px" }}>
          {step.title}
        </Title>
        <Text style={{ fontSize: 13, lineHeight: 1.8 }}>{step.desc}</Text>
        <div className="tour-actions">
          <Button size="small" type="text" onClick={finish}>
            跳过
          </Button>
          <Space size={8}>
            <Button size="small" disabled={index === 0} onClick={() => setIndex(index - 1)}>
              上一步
            </Button>
            <Button size="small" type="primary" onClick={next}>
              {index === STEPS.length - 1 ? "开始使用" : "下一步"}
            </Button>
          </Space>
        </div>
        <Text type="secondary" style={{ fontSize: 10, marginTop: 6, display: "block" }}>
          ← → 切换 · Esc 跳过 · 之后可在「帮助」里重看
        </Text>
      </div>
    </div>
  );
}
