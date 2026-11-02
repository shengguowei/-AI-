import { CloseOutlined, ReloadOutlined } from "@ant-design/icons";
import { Dropdown, Tooltip } from "antd";

export type AppTab = {
  /** 页签唯一标识：page key，或 `page/dept`（管理员按部门视角打开工作台） */
  id: string;
  label: string;
  /** 固定页签不能关（工作台）。全关掉会让内容区空白，用户以为系统挂了 */
  closable: boolean;
  dirty?: boolean;
};

/**
 * 多页签工作区。
 *
 * ERP 类系统里这不是装饰：用户一天要在「补货 → 采购 → 审批」之间来回跳十几次，
 * 每次都从菜单点进去会丢掉上一页的筛选条件和滚动位置。页签把"我刚看到哪儿"
 * 这件事留在界面上，也是领星、聚水潭这类系统最被依赖的一个交互。
 *
 * 三个刻意的取舍：
 * 1. **不引入路由库**，页签只是 App 里的数组，hash 仍是唯一真值源——
 *    刷新、分享链接、浏览器后退的行为不变；
 * 2. **首页不可关闭**，避免出现"所有页签关掉后一片空白"的死状态；
 * 3. **右键菜单而不是每页签一个小叉**，叉号太多会让密集标签看着很吵。
 */
export default function AppTabs({
  tabs,
  active,
  onChange,
  onClose,
  onCloseOthers,
  onCloseAll,
  onReload,
}: {
  tabs: AppTab[];
  active: string;
  onChange: (id: string) => void;
  onClose: (id: string) => void;
  onCloseOthers: (id: string) => void;
  onCloseAll: () => void;
  onReload?: () => void;
}) {
  if (tabs.length === 0) return null;

  return (
    <div className="app-tabs" data-tour="tabs" role="tablist" aria-label="已打开的页面">
      <div className="app-tabs-scroll">
        {tabs.map((tab) => (
          <Dropdown
            key={tab.id}
            trigger={["contextMenu"]}
            menu={{
              items: [
                { key: "reload", icon: <ReloadOutlined />, label: "刷新本页", onClick: () => onReload?.() },
                { type: "divider" },
                { key: "close", label: "关闭", disabled: !tab.closable, onClick: () => onClose(tab.id) },
                { key: "others", label: "关闭其他", onClick: () => onCloseOthers(tab.id) },
                { key: "all", label: "关闭全部", onClick: () => onCloseAll() },
              ],
            }}
          >
            <div
              role="tab"
              aria-selected={tab.id === active}
              tabIndex={0}
              className={`app-tab${tab.id === active ? " is-active" : ""}`}
              onClick={() => onChange(tab.id)}
              onKeyDown={(event) => {
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  onChange(tab.id);
                }
              }}
              onAuxClick={(event) => {
                // 中键关闭是浏览器的通用习惯，页签不支持会显得"不像网页"
                if (event.button === 1 && tab.closable) {
                  event.preventDefault();
                  onClose(tab.id);
                }
              }}
            >
              <span className="app-tab-label">{tab.label}</span>
              {tab.closable ? (
                <Tooltip title="关闭">
                  <CloseOutlined
                    className="app-tab-close"
                    onClick={(event) => {
                      event.stopPropagation();
                      onClose(tab.id);
                    }}
                  />
                </Tooltip>
              ) : null}
            </div>
          </Dropdown>
        ))}
      </div>
    </div>
  );
}
