# 演示站重录手册

演示站的数据是 `demo/api-snapshot.json`——一次**录制物**，不是运行时抓取。
页面改了、接口加了、店铺种子变了，都要重录一次，否则线上点开新页面会提示
「这个接口没有录入演示快照」。

以下命令都在仓库根目录执行，Windows 用 Git Bash + 仓库内 `.venv`。

## 1. 前置：前端产物必须是真实构建

录制脚本用浏览器访问**后端托管的前端**，所以 `apps/web/dist` 必须先构建好。

```bash
rm -rf apps/web/dist          # 先手动清空，见下方坑 2
cd apps/web && npm run build && cd ../..
```

`dist/index.html` 应该是几百字节以上、带 `/assets/index-*.js` 的入口。
如果只有 60 字节的 `<div id="root">`，说明它是测试/CI 留下的占位文件，
录制会静默产出「0 条快照」而**不报错**（坑 1）。

## 2. 起一个干净的录制后端

新库会走完整的 create_all → migrate → 自动种子，得到稳定的初始数据
（5 家店铺：Amazon ×2、TikTok、Shopify、Walmart）。

```bash
rm -f data/record.db data/record.db-wal data/record.db-shm
KEY=$(.venv/Scripts/python.exe -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())")
DATABASE_URL="sqlite:///./data/record.db" STORE_TOKEN_KEY="$KEY" \
  .venv/Scripts/python.exe -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8010
```

`STORE_TOKEN_KEY` 必须配：不配的话店铺页会挂一条
「母钥未配置，凭证无法保存」的黄条——那是**录制环境的缺省，不是产品限制**，
录进去会让人误以为系统跑不通。配好后可验证：

```bash
curl -s -X POST http://127.0.0.1:8010/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"Demo@2026"}' | head -c 200
```

## 3. 录制与巡检

```bash
.venv/Scripts/python.exe demo/record_snapshot.py --base http://127.0.0.1:8010
```

写盘前有守卫：条数低于 100、或比上一版缩水超过 20%，**不写文件**并退出 2
（原快照保持不动）。真删了页面才加 `--allow-shrink`，条数下限仍然生效。

完成后看快照条数（当前基线 **139 条响应 / 122 个接口路径**，含 4 个 `/stores*`）：

```bash
.venv/Scripts/python.exe -c "import json;d=json.load(open('demo/api-snapshot.json',encoding='utf-8'))['routes'];print(len(d));print([k for k in d if '/stores' in k])"
```

然后本地构建演示站并巡检（务必用 `MSYS_NO_PATHCONV`，见坑 3）：

```bash
rm -rf dist-demo
MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL="*" .venv/Scripts/python.exe demo/build_demo.py --base /
cd dist-demo && ../.venv/Scripts/python.exe -m http.server 8020 --bind 127.0.0.1 &
cd .. && .venv/Scripts/python.exe demo/verify_demo.py --base http://127.0.0.1:8020
```

`verify_demo.py` 会逐页打开，检查白屏、卡在加载、JS 异常、快照未命中。
**收工标准：72 页异常 0。** 提交前再过一遍 [`PITFALLS.md`](PITFALLS.md) 末尾的
「录完的自检清单」——有条数阈值、店铺域在册、母钥状态、路径泄露四项。

## 4. 四个已经踩过的坑

| # | 坑 | 一句话后果 |
|---|---|---|
| 1 | `apps/web/dist` 是占位文件 | 录出 9 条，把 139 条的基线覆盖掉 |
| 2 | Vite 的 `--emptyOutDir` 被沙箱守卫拦 | `npm run build` 直接失败 |
| 3 | Git Bash 把 `--base /` 转成 Windows 路径 | 本地产物白屏 |
| 4 | 录制环境缺 `STORE_TOKEN_KEY` | 店铺页挂误导性黄条 |

四个坑都**不报错**，所以别只看退出码。现象、根因、诊断命令与防复发写在
[`PITFALLS.md`](PITFALLS.md)，动手前建议先扫一眼第 1 和第 4 个——
它们的后果会进到提交物里。（那份文档还有一个「坑 5」，是上线巡检时踩的，
与录制无关，但你若改巡检步骤值得先看。）

## 5. 发布

`dist-demo/` 不入库（`.gitignore`），CI 里的 `pages` 工作流会用
`npx vite build --base=/${{ github.event.repository.name }}/` 重建，再跑
`demo/build_demo.py --skip-build` 注入演示层，最后上传并发布到 GitHub Pages。
所以**只需要提交快照**，不要提交 `dist-demo/`。

`--base` 取自 `github.event.repository.name`，所以**仓库改名不用改代码**：重新跑一次
`pages` 工作流，产物里的资源路径就会跟着换成新名字。反过来，改名后不重建的话，
旧产物仍指向旧路径，旧地址靠 GitHub 的重定向还能打开，但会和新地址不一致。

录制脚本依赖 `playwright`（不在 `pyproject` 里），首次用：

```bash
.venv/Scripts/python.exe -m pip install "playwright>=1.44"
```

浏览器直接用本机 Edge（脚本里 `channel="msedge"`），不需要下载内核。
