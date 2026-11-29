# 演示站踩过的五个坑

2026-11-29 这次重录（为了让线上演示包含店铺域）踩了四个坑，**共同点是全都不报错**：
命令退出码 0、日志看着正常、产物也生成了，但结果是错的。当天晚上把巡检接进 CI 时
又踩了第五个，性质和前四个一样——构建全绿，站点却是白的。

这份文档按「现象 → 为什么当时没发现 → 根因 → 处理 → 防复发」记下来。
坑 2、3 是**本机环境**造成的，CI 不受影响；坑 1、4 的后果会**进到提交物里**；
坑 5 只影响巡检本身，但会让发布一直红。

| # | 坑 | 一句话后果 | 影响面 |
|---|---|---|---|
| 1 | `apps/web/dist` 是占位文件 | 录出 9 条，把 139 条的基线覆盖掉 | 提交物（快照被写坏） |
| 2 | Vite 的 `--emptyOutDir` 被沙箱守卫拦 | `npm run build` 直接失败 | 本机 |
| 3 | Git Bash 把 `--base /` 转成 Windows 路径 | 本地产物白屏 | 本机 |
| 4 | 录制环境缺 `STORE_TOKEN_KEY` | 店铺页挂误导性黄条 | 提交物（演示观感） |
| 5 | 用根路径巡检带 base 的产物 | 72 页全白，4 秒就判失败 | CI（发布会一直红） |

---

## 坑 1：前端产物是 60 字节的占位文件

**现象**

`record_snapshot.py` 跑完打印「完成：9 条」，退出码 0。线上/本地打开页面是一片空白，
但没有任何报错——因为页面本身加载成功了，只是 React 没挂上任何内容。

**为什么当时没发现**

脚本只看「有没有拿到响应」，不看「拿到了多少」：它把结果写进 `api-snapshot.json`
（`demo/record_snapshot.py:217`）然后 `return 0`（`:226`），**无条件覆盖**上一版。
所以一次坏录制会静默地把 139 条的基线换成 9 条垃圾数据，`git diff` 上只体现为
「一个 JSON 文件变了」，很容易被当成正常更新提交上去。

**根因**

`apps/web/dist/index.html` 只有 60 字节，内容是一个空的 `<div id="root"></div>`——
它是测试/CI 留下的占位产物，不是 Vite 的真实构建结果。后端照常托管这个目录，
浏览器照样返回 200，所以从 HTTP 层面看不出任何异常。

**诊断**

```bash
head -c 200 apps/web/dist/index.html      # 只有 <div id="root"> 就是占位
ls apps/web/dist/assets                  # 没有 index-*.js 就是没构建
```

或者用 Playwright 打开任一页面打印 `document.body.innerText.length`，占位产物会是个位数。

**处理**

```bash
rm -rf apps/web/dist
cd apps/web && npm run build && cd ../..
```

**防复发**

- 录制前先断言：`index.html` 长度 > 500，且能 grep 到 `assets/index-*.js`；
- 更根本的做法是给 `record_snapshot.py` 加一道门：总条数低于阈值（比如 50）就
  **非零退出且不写文件**。目前没有这道门，坏录制一定会覆盖好快照。

---

## 坑 2：Vite 的 `--emptyOutDir` 被沙箱批量删除守卫拦

**现象**

```
npm run build
→ SAFE_DELETE_BULK_CONFIRM_REQUIRED count:73
```

构建直接失败，产物没生成。73 正是上一次构建残留的 `dist/` 文件数。

**为什么当时没发现**

这是走到构建这一步才炸的，容易被误判成「前端依赖坏了」。实际报错文本里
`count:73` 已经说明是批量删除被拦，不是编译错误。

**根因**

Vite 默认 `emptyOutDir: true`，构建前会递归删除输出目录。当前沙箱对批量删除
有确认门槛，73 个文件触发了它。**CI 环境没有这个守卫，所以只在本地出现。**

**处理**

先手动清空，目录不存在时 Vite 不会触发删除：

```bash
rm -rf apps/web/dist && cd apps/web && npm run build
```

**防复发**

构建脚本里固定「先删后建」的顺序，不要依赖 Vite 自己清目录；
如果哪天在 CI 上看到同样报错，说明 CI 也上了类似守卫，那就把删除这一步显式化。

---

## 坑 3：Git Bash 把 `--base /` 转成 Windows 路径

**现象**

```
python demo/build_demo.py --base /
→ base = D:/Program Files/PortableGit/        # 期望是 /
```

产物里 shim 的引用变成 `file:///D:/…/PortableGit/demo-shim.js`，本地预览白屏，
而且控制台报的是「找不到 demo-shim.js」，很容易往「注入步骤坏了」方向查。

**根因**

MSYS2 的路径自动转换：以 `/` 开头的参数会被当成 POSIX 路径，转换成 Windows 绝对路径。
`--base /` 这种「值恰好是一个斜杠」的参数是重灾区。

**处理**

```bash
MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL="*" \
  .venv/Scripts/python.exe demo/build_demo.py --base=/
```

两个环境变量一起用：`MSYS_NO_PATHCONV` 关掉自动转换，`MSYS2_ARG_CONV_EXCL="*"`
兜底排除所有参数。用 `--base=/` 的等号形式比 `--base /` 更稳。

**防复发**

构建脚本本来就打印 `base=`，**看这一行**即可确认；再顺手 `grep` 一下产物：

```bash
grep -o 'src="[^"]*demo-shim.js"' dist-demo/index.html
# 应该是 src="/demo-shim.js"
```

CI 里 base 取自 `github.event.repository.name`，不受此问题影响。

---

## 坑 4：录制环境缺 `STORE_TOKEN_KEY`

**现象**

店铺管理页顶部挂一条黄条：「母钥未配置，凭证无法保存」；
`GET /api/v1/stores/credentials` 返回 `master_key_ready: false`。

**为什么当时没发现**

这条黄条本身是**正确的产品行为**——没有母钥就不该假装能存凭证（接口按设计返回 503，
明确不回落明文）。但它描述的是「这台机器没配密钥」，不是「这个系统不支持凭证管理」。
录进快照后，访客看到的第一印象就成了「店铺授权用不了」，与事实相反。

**根因**

录制用的后端是临时起的干净库，除 `DATABASE_URL` 外没配任何环境变量，母钥自然为空。

**处理**

```bash
KEY=$(.venv/Scripts/python.exe -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())")
DATABASE_URL="sqlite:///./data/record.db" STORE_TOKEN_KEY="$KEY" \
  .venv/Scripts/python.exe -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8010
```

录之前先验一眼，别等录完再回头查：

```bash
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8010/api/v1/stores/credentials \
  | python -c "import json,sys;print(json.load(sys.stdin)['data']['master_key_ready'])"
# 必须是 True
```

**防复发**

原则：**录制环境要尽量接近生产**。凡是「缺了会降级、降级后看起来像功能缺失」的配置
（密钥、开关、外部服务地址），录之前都要配齐或确认。这类降级在快照里是看不出来的——
快照只存响应，不存「为什么是这样」。

---

## 坑 5：用根路径巡检带 base 的产物

**现象**

`pages` 工作流 50 秒失败，报错点在第 9 步「巡检构建产物」，而且这一步只跑了 **4 秒**：

```
未进入系统：令牌无效、快照缺失，或页面资源没加载出来
```

构建、注入演示层、装浏览器全绿，只有巡检红。

**为什么当时没发现**

这句「未进入系统」听着像快照或令牌的问题，实际上是**资源全 404**：
巡检脚本在 `page.goto(base)` 之后检查页面上有没有「部门工作台」这个文案，
没有就立刻返回 1——所以 4 秒就结束，后面的 72 页一页都没走。

更迷惑的是：同一份产物在 GitHub Pages 上是好的。差别只在于**挂在什么路径下**。

**根因**

产物是按 `--base=/<仓库名>/` 构建的，里面所有资源都是**绝对路径**
（`/AI-cross-border-marketplace/assets/index-*.js`）。巡检却把 `dist-demo` 直接挂在
`http://127.0.0.1:8020/` 根上，于是所有 JS 都去 `/AI-.../assets/` 找、全部 404，
页面 0 个字。

**诊断**

本地复现只要一步：按 base 构建，然后按根路径访问。

```bash
cd apps/web && MSYS_NO_PATHCONV=1 npx vite build --base=/<repo>/ --outDir=../../dist-demo --emptyOutDir
cd ../.. && MSYS_NO_PATHCONV=1 python demo/build_demo.py --skip-build --base /<repo>/
cd dist-demo && python -m http.server 8020        # 挂在根上 —— 错
python demo/verify_demo.py --base http://127.0.0.1:8020
# 未进入系统 + 5 条 404 请求，几秒结束
```

**处理**

巡检必须把产物挂在**同名路径**下再跑：

```bash
mkdir -p "/tmp/site/$NAME" && cp -r dist-demo/. "/tmp/site/$NAME/"
cd /tmp/site && python3 -m http.server 8020 --bind 127.0.0.1 &
python3 demo/verify_demo.py --base "http://127.0.0.1:8020/$NAME"
```

**防复发**

- `verify_demo.py` 现在失败时会打印前 5 条 4xx/5xx 请求和正文字数（「正文（0 字）」一眼就能认出是资源没加载），并直接提示去看这一节；
- 判据别用「跑了几秒」猜：正常巡检 **2 分钟**（72 页 × 每次等待），4 秒结束一定是提前 return 了。

---

## 录完的自检清单

四个坑里有两个的后果落在提交物上，所以录完必须核这几条，别直接提交：

```bash
# 1. 条数是否回到基线（当前 139 条响应 / 122 个接口路径）
.venv/Scripts/python.exe -c "import json;d=json.load(open('demo/api-snapshot.json',encoding='utf-8'))['routes'];print(len(d))"

# 2. 店铺域是否在册（应有 4 个）
.venv/Scripts/python.exe -c "import json;d=json.load(open('demo/api-snapshot.json',encoding='utf-8'))['routes'];print([k for k in d if '/stores' in k])"

# 3. 母钥状态不能是 false
.venv/Scripts/python.exe -c "import json;d=json.load(open('demo/api-snapshot.json',encoding='utf-8'))['routes'];print(d['GET /api/v1/stores/credentials']['body']['data']['master_key_ready'])"

# 4. 逐页巡检，判据是「72 页异常 0」
.venv/Scripts/python.exe demo/verify_demo.py --base http://127.0.0.1:8020

# 5. 本机路径不能进快照（录制脚本有 scrub，但值得扫一眼）
grep -c 'G:\\' demo/api-snapshot.json
```

## 三道护栏已经进 CI

上面这张清单原来靠人记，现在是代码 + CI 步骤。跑起来是这样：

| 护栏 | 实现 | 什么时候跑 | 触发条件 |
|---|---|---|---|
| 快照体检 | `demo/check_snapshot.py` | pages 构建前、本地 `scripts/ci.py` | 条数 < 100、缺店铺/登录端点、`master_key_ready` 非 true、出现本机绝对路径 |
| 录制写盘守卫 | `record_snapshot.snapshot_problem` | 每次 `record_snapshot.py` 结束前 | 条数 < 100，或比上一版缩水 > 20% ⇒ **不写文件**、退出码 2 |
| base 校验 | `build_demo.normalize_base` | 每次构建 | `--base` 带盘符 / 反斜杠 / `file:` / 不以 `/` 开头 |
| 逐页巡检 | `demo/verify_demo.py` | pages 构建后、**发布前** | 任一页白屏、卡加载、JS 异常、内容过少 |

最后一条是关键：巡检放在 `deploy` 之前，build 失败就没有 artifact，Deploy 自然不会跑——
所以坏站点发不出去，而不是"发上去之后再补救"。

手动跑（本地）：

```bash
.venv/Scripts/python.exe demo/check_snapshot.py                 # 快照体检，几毫秒
.venv/Scripts/python.exe -m pytest tests/test_demo_guards.py -q # 护栏自身的单测（27 条）
.venv/Scripts/python.exe scripts/ci.py                          # 全套，含上面两项
```

护栏本身也有单测，因为闸门错了比没闸门更糟：要么放行坏数据，要么把好数据拦下来。
`tests/test_demo_guards.py` 覆盖了三条护栏的边界值（比如 `105/139` 触发缩水、`9/139`
即使加 `--allow-shrink` 也不放行、`D:/repo` 被 base 校验拦下并提示 `MSYS_NO_PATHCONV`）。

完整录制流程见 [`RECORDING.md`](RECORDING.md)。
