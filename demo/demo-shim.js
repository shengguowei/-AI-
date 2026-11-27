/*!
 * WH-CORE 只读演示层。
 *
 * 这个文件不属于业务代码，只在「演示站」构建里注入：它把 window.fetch 包一层，
 * 命中 demo/api-snapshot.json 里录好的响应就直接返回，一个请求都不真发出去。
 *
 * 为什么用快照而不是真后端：
 *  - 单副本 SQLite + 演示数据撑不住公开访问，冷启动还要几十秒；
 *  - 访客点开就该立刻看到东西，不该先等容器醒；
 *  - 静态托管零成本、零运维，也不存在被人拿演示账号写坏数据的问题。
 *
 * 代价是写操作不落库。这一点不藏着——所有写请求都会返回一个明确的
 * WH-DEMO-READONLY 错误，页面按自己的错误分支提示，badge 也会闪一下。
 *
 * 匹配顺序（先严后宽，宁可复用形状对的旧数据，也不返回空壳让页面崩）：
 *   1. 方法 + 路径 + 排序后的查询串，精确命中
 *   2. source=live 落到 4xx 的，换 source=demo 再试（中台监测页）
 *   3. 方法 + 路径（忽略查询串）
 *   4. 同路径下任意一条（分页/筛选参数变了，复用第一条，形状至少是对的）
 *   5. 最长路径前缀（详情接口 /x/123 落在列表 /x 上）
 *   6. 都不中 → 读请求给空列表，写请求给只读错误
 */
(function () {
  "use strict";

  if (window.__WH_DEMO__) return;
  window.__WH_DEMO__ = true;

  var PREFIX = "/api/v1";
  var origFetch = window.fetch.bind(window);
  var routes = null;
  var loading = null;

  /* 快照地址按 demo-shim.js 自己的 src 推出来，这样部署在
     https://host/、https://host/repo/ 还是自定义域名都成立，不用写死 base。 */
  var SNAP_URL = (function () {
    var el = document.currentScript;
    var src = (el && el.src) || "";
    if (!src) return "api-snapshot.json";
    return src.replace(/[^/]*$/, "") + "api-snapshot.json";
  })();

  function load() {
    if (loading) return loading;
    loading = origFetch(SNAP_URL)
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (doc) {
        routes = doc.routes || {};
        return routes;
      })
      .catch(function (err) {
        // 快照挂了不能白屏：降级成"什么都查不到"，下面会走空数据兜底，
        // 页面至少还能渲染骨架。
        routes = {};
        if (window.console) console.error("[demo] 快照加载失败:", err);
        return routes;
      });
    return loading;
  }

  /** 排序查询串，和录制端（Python urlencode + sorted）保持同一口径。
   *  不重新编码，只调整顺序：反复 encode/decode 反而会让 %2F 这类值变形。 */
  function sortedQuery(search) {
    if (!search || search === "?") return "";
    var parts = search.slice(1).split("&").filter(function (p) {
      return p.length > 0;
    });
    parts.sort();
    return parts.join("&");
  }

  function own(obj, key) {
    return Object.prototype.hasOwnProperty.call(obj, key);
  }

  /** 只认 2xx/3xx。错误响应不进快照，但万一有历史残留，也不该拿它去渲染。 */
  function usable(snap) {
    return snap && snap.status < 400;
  }

  function lookup(method, path, query) {
    if (!routes) return null;

    var withQuery = method + " " + path + (query ? "?" + query : "");
    if (usable(routes[withQuery])) return routes[withQuery];

    // 中台监测默认读线上流水库，演示环境没有；它自带 demo 源，同一份数据换一个参数名
    if (query.indexOf("source=live") >= 0) {
      var swapped = withQuery.replace("source=live", "source=demo");
      if (usable(routes[swapped])) return routes[swapped];
    }

    var bare = method + " " + path;
    if (usable(routes[bare])) return routes[bare];

    var samePath = null;
    var prefix = bare + "?";
    for (var k in routes) {
      if (own(routes, k) && k.indexOf(prefix) === 0 && usable(routes[k])) {
        samePath = routes[k];
        break;
      }
    }
    if (samePath) return samePath;

    // 最长前缀：/inventory/batches/xxx 能落到 /inventory/batches 上
    var best = null;
    var bestLen = 0;
    for (var k2 in routes) {
      if (!own(routes, k2) || k2.indexOf(method + " ") !== 0 || !usable(routes[k2])) continue;
      var p = k2.split("?")[0];
      if (p === PREFIX) continue;
      if (bare.indexOf(p) === 0 && p.length > bestLen) {
        bestLen = p.length;
        best = routes[k2];
      }
    }
    return best;
  }

  var ARRAY_FIELDS = ["items", "list", "rows", "records", "data", "results", "entries", "traces", "buckets"];
  var COUNT_FIELDS = ["total", "count", "total_count"];

  /** 把一份录到的响应掏空成"有形状没内容"的版本。
   *  直接返回 [] 会让分页组件读 items.length 报错，掏空比清空安全。 */
  function blank(body) {
    var clone;
    try {
      clone = JSON.parse(JSON.stringify(body));
    } catch (e) {
      return null;
    }
    var d = clone && clone.data;
    if (Array.isArray(d)) {
      clone.data = [];
      return clone;
    }
    if (d && typeof d === "object") {
      ARRAY_FIELDS.forEach(function (k) {
        if (Array.isArray(d[k])) d[k] = [];
      });
      COUNT_FIELDS.forEach(function (k) {
        if (typeof d[k] === "number") d[k] = 0;
      });
    }
    return clone;
  }

  function meta() {
    return {
      trace_id: "demo-" + Math.random().toString(36).slice(2, 10),
      snapshot_version: "demo",
      as_of: null,
      degraded: true,
      elapsed_ms: 0,
    };
  }

  function reply(status, body) {
    return new Response(JSON.stringify(body), {
      status: status,
      statusText: status === 200 ? "OK" : "",
      headers: { "Content-Type": "application/json; charset=utf-8" },
    });
  }

  function readonlyReply() {
    flash("写操作已被拦截：演示站是只读快照。");
    return reply(200, {
      data: null,
      meta: meta(),
      error: {
        code: "WH-DEMO-READONLY",
        message:
          "这是只读演示站，数据是真实运行的静态快照，写操作不会落库。想看完整流程请在本地启动后端。",
        details: {},
        retryable: false,
      },
    });
  }

  function noSnapshotReply(path) {
    // 比返回空数组更安全：返回空数组会让 `response.data.accounts` 变成 undefined，
    // 页面在 `accounts[0]` 上直接白屏。走错误分支，页面的 catch 通常有兜底。
    if (window.console) console.warn("[demo] 快照缺少接口:", path);
    return reply(200, {
      data: null,
      meta: meta(),
      error: {
        code: "WH-DEMO-NO-SNAPSHOT",
        message: "这个接口没有录入演示快照（通常是筛选或分页组合）。",
        details: {},
        retryable: false,
      },
    });
  }

  function handle(method, path, query) {
    if (!routes) return null;

    var hit = lookup(method, path, query);
    if (hit) return reply(hit.status, hit.body);

    if (method === "GET" || method === "HEAD") {
      // 没录到的是筛选/翻页这类组合，拿同前缀的响应掏空，保住字段形状
      var near = lookup("GET", path, "");
      var shell = near ? blank(near.body) : null;
      if (shell) return reply(200, shell);
      return noSnapshotReply(path);
    }

    return readonlyReply();
  }

  window.fetch = function (input, init) {
    var url;
    var method;
    try {
      var isReq = typeof Request !== "undefined" && input instanceof Request;
      url = new URL(isReq ? input.url : String(input), window.location.href);
      method = ((init && init.method) || (isReq && input.method) || "GET").toUpperCase();
    } catch (e) {
      return origFetch(input, init);
    }

    // 静态资源、快照自身、以及任何非 /api/v1 的东西都原样放出去
    if (url.pathname.indexOf(PREFIX) !== 0) return origFetch(input, init);

    return load().then(function () {
      var res = handle(method, url.pathname, sortedQuery(url.search));
      return res || origFetch(input, init);
    });
  };

  /* ---------- 角标：说明这是什么，不遮内容 ---------- */

  var badge = null;
  var flashTimer = null;

  function flash(text) {
    if (!badge) return;
    var line = badge.querySelector(".wh-demo-flash");
    if (line) {
      line.textContent = text;
      line.style.display = "block";
      clearTimeout(flashTimer);
      flashTimer = setTimeout(function () {
        line.style.display = "none";
      }, 3200);
    }
  }

  function mountBadge() {
    if (badge || !document.body) return;
    badge = document.createElement("div");
    badge.style.cssText = [
      "position:fixed",
      "right:16px",
      "bottom:16px",
      "z-index:2147483000",
      "max-width:300px",
      "font:12px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif",
      "color:#fff",
      "background:rgba(17,24,39,.88)",
      "backdrop-filter:blur(8px)",
      "border-radius:10px",
      "padding:8px 12px",
      "box-shadow:0 6px 20px rgba(0,0,0,.22)",
      "cursor:default",
      "user-select:none",
    ].join(";");
    badge.innerHTML =
      '<div style="display:flex;align-items:center;gap:6px">' +
      '<span style="width:6px;height:6px;border-radius:50%;background:#22c55e;flex:none"></span>' +
      "<span><b>只读演示</b> · 真实运行的静态快照</span>" +
      "</div>" +
      '<div style="color:#9ca3af;margin-top:2px">写操作不会落库；本地启动可体验完整流程</div>' +
      '<div class="wh-demo-flash" style="display:none;margin-top:6px;color:#fca5a5"></div>';
    document.body.appendChild(badge);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountBadge);
  } else {
    mountBadge();
  }

  // 和主包并行下载，等页面发第一个请求时通常已经就绪
  load();
})();
