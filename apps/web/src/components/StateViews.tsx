import { Alert, Button, Empty, Skeleton, Space, Typography } from "antd";
import { ApiError } from "../api/client";

const { Text } = Typography;

/**
 * 加载 / 空 / 错 三种状态的统一外观。
 *
 * 之前每个页面各写各的：加载只转表头小圈、出错只弹一个 3 秒 toast 就没了。
 * 后果是接口 500 时页面显示一排「—」和空表格，用户以为「今天没数据」——
 * 这是数据产品里最容易造成错误决策的一种假象。
 */

export function LoadingState({ rows = 3, tip }: { rows?: number; tip?: string }) {
  return (
    <div className="state-block" role="status" aria-live="polite" aria-busy="true">
      <Skeleton active paragraph={{ rows }} title={false} />
      <Text type="secondary" style={{ fontSize: 12 }}>
        {tip || "加载中…"}
      </Text>
    </div>
  );
}

export function EmptyState({
  title = "暂无数据",
  hint,
  action,
}: {
  title?: string;
  hint?: React.ReactNode;
  action?: React.ReactNode;
}) {
  return (
    <div className="state-block">
      <Empty
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        description={
          <Space direction="vertical" size={4}>
            <Text>{title}</Text>
            {hint ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {hint}
              </Text>
            ) : null}
          </Space>
        }
      >
        {action}
      </Empty>
    </div>
  );
}

/** 把后端封套里的 error（code / message / details）翻成人话，并给出可执行的下一步。 */
function explain(error: unknown): { title: string; hint: string; code: string; detail?: string } {
  if (error instanceof ApiError) {
    const retryAfter = error.details?.retry_after;
    if (error.status === 401 || error.status === 403) {
      return {
        title: "没有权限执行这个操作",
        hint: `当前角色 ${localStorage.getItem("wh.role") || "admin"} 不够。用右上角角色切换器换成 operator / approver 再试。`,
        code: error.code,
        detail: error.message,
      };
    }
    if (error.status === 429) {
      return {
        title: "请求过于频繁，被限流了",
        hint: retryAfter ? `后端建议 ${retryAfter} 秒后重试（批量操作请放慢节奏）。` : "稍等几秒再试；批量操作请放慢节奏。",
        code: error.code,
        detail: error.message,
      };
    }
    if (error.status === 0) {
      return {
        title: "连不上后端",
        hint: "确认 FastAPI 已启动（默认 :8000），以及 vite 代理指向正确。",
        code: error.code,
        detail: error.message,
      };
    }
    if (error.status >= 500) {
      return {
        title: "后端处理失败",
        hint: "这是服务端异常，请带上下方 trace_id 找开发排查；重复出现说明该路径没有兜底。",
        code: error.code,
        detail: error.message,
      };
    }
    if (error.status === 404) {
      return { title: "数据不存在或已过期", hint: "可能快照已被重放覆盖，刷新列表后重选。", code: error.code, detail: error.message };
    }
    return {
      title: "请求被拒绝",
      hint: "按提示修正后重试。若提示涉及业务校验，说明闸门按设计生效了。",
      code: error.code,
      detail: error.message,
    };
  }
  return {
    title: "未知错误",
    hint: "请打开浏览器控制台查看详情。",
    code: "WH-CLIENT-UNKNOWN",
    detail: error instanceof Error ? error.message : String(error),
  };
}

export function ErrorState({
  error,
  onRetry,
  compact,
  traceId,
}: {
  error: unknown;
  onRetry?: () => void;
  /** 嵌在卡片里的小号版本，用于局部失败（例如只挂了趋势图） */
  compact?: boolean;
  traceId?: string | null;
}) {
  const info = explain(error);
  const shownTrace = traceId ?? (error instanceof ApiError ? error.traceId : null);
  return (
    <Alert
      type="error"
      showIcon
      style={{ margin: compact ? 8 : "0 0 12px" }}
      message={info.title}
      description={
        <Space direction="vertical" size={4} style={{ width: "100%" }}>
          <Text style={{ fontSize: 12 }}>{info.hint}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            <Text code>{info.code}</Text>
            {info.detail ? ` · ${info.detail}` : ""}
            {shownTrace ? (
              <>
                {" · trace "}
                <Text code>{shownTrace}</Text>
              </>
            ) : null}
          </Text>
          {onRetry ? (
            <Button size="small" onClick={onRetry}>
              重试
            </Button>
          ) : null}
        </Space>
      }
    />
  );
}
