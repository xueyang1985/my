# 摸鱼接口（y456y）自建仓库 · 聚合版 v3

把自己的 GitHub 仓库变成 TVBox / 空壳接口的**自动镜像 + 多源聚合 + 备用分发点**：每周一自动抓一次上游，校验、去重合并、把 spider jar 一起镜像进来并重算 md5，然后 commit。壳子里填你自己仓库的直链即可。

当前产物：**349 个站点**（摸鱼原生 101 + 聚合补充 248）。

---

## 一、先说结论（2026-12-21 实测）

摸鱼这套接口是标准 CatVod / TVBox JSON，**没有加密、没有 token 签名**，只做了一层 UA 嗅探，所以完全可以自持。

| 测试项 | 结果 |
|---|---|
| 浏览器 UA 请求 `www.y456y.com` | 返回 19KB 网页 HTML（导航站首页） |
| `okhttp/3.12.0` UA 请求 | 返回 34071B `application/json`，标准配置 |
| 5 个主用/备用入口 | **同一份配置，字节级一致**：101 站点、spider md5 `322eb74e…` |
| 单入口单次成功率 | 约 40%~60%，失败几乎全是 `503 upstream connect error`（上游回源抖） |
| spider jar | 2.86MB，`assets/` 里有 FishGuard 加固 → **只能镜像，不能改** |
| 站点类型 | 主源 101 个全是 `type:3` + `csp_*`（逻辑全在 jar 里） |

关键含义：

1. **只镜像 JSON 没用**，101 个站点全靠 jar 里的 `csp_*` 实现，所以脚本连 jar 一起镜像并同步改 md5（壳子对 md5 严格校验）。
2. **UA 必须伪装**，否则拿到的是网页 HTML。
3. **上游抖动严重**，所以 5 个入口做故障池 + 每源重试 + http/https 反协议兜底。

---

## 二、聚合版是怎么加站点的（重要）

`my.json` 里有两类源：

- `role: "primary"` —— 摸鱼 5 个入口，内容相同，`first_ok_only` 抓到一个成功就停（2~6 秒跑完）
- `role: "aggregate"` —— 公开补充源，站点合并进来

目前接的补充源：

| 源 | 站点数 | 实际并入 |
|---|---|---|
| `gaotianliuyun/gao` → `js.json`（drpy / 路飞 JS 源） | 298 | **+228** |
| `gaotianliuyun/gao` → `0821.json`（采集站） | 86 | **+20** |

合计 101 → **349**。合并过程有三道过滤，这是聚合能不能用的关键：

**① 相对路径必须重写。** 别人的配置里写的是 `./lib/drpy2.min.js`、`./js/荐片.js`，这些路径是相对**他们仓库**的；原样搬到你的配置里就是 404、点了黑屏。脚本按源的 `base` 把它们改写成绝对地址：

```
./lib/drpy2.min.js  →  https://cdn.jsdelivr.net/gh/gaotianliuyun/gao@master/lib/drpy2.min.js
```

实测目标文件可访问（drpy2.min.js 66881B、lf_search3_min.js 363687B 均 200）。

**② 陌生的 `csp_*` 站点一律丢弃。** 一个配置只能挂一个 spider jar。外来源里凡是 `api: csp_YGP` 这种、而你的 jar 里没有对应实现的，保留下来就是死站点（点击报「数据加载失败」或黑屏）。脚本以**主源里出现过的 csp 名单（76 个）为白名单**，不在名单里的直接丢弃——这一轮就丢掉了 97 个。

**③ 按 key + 站点名双重去重。** 摸鱼自己带的「豆瓣/哔哩」类站点不会被外来源的同名站点覆盖，顺序永远主源优先。

> 结果就是：349 个站点里，101 个是摸鱼原生（图标、分组都好看），248 个是补充（采集站 239 个走 `http(s)://.../api.php/provide/vod`，不依赖任何 jar，最稳）。**单源挂了不影响整体**：主源全挂时脚本保留旧版不覆盖；某个补充源挂了只是少那几十个站点。

---

## 三、目录结构

```
.
├── .github/workflows/update.yml   # 每周一自动跑 / 手动可跑（含「全量体检」开关）
├── scripts/fetch.py               # 抓取 + 校验 + 聚合 + 镜像 jar + 变更检测 + 心跳
├── my.json                        # ← 配置文件（源列表 + 参数），改名自 sources.json
└── dist/                          # 自动生成的产物，壳子只读这里
    ├── interface.json             # ← 最终接口（spider 已指向你自己的仓库）
    ├── spider.jar                 # 镜像的壳子 jar（2.86MB）
    ├── last-good.json             # 最近一次成功版本
    ├── meta.json                  # 版本号、sha256、合并明细、源状态
    ├── sources.txt                # 每个源的成功/失败 + 合并统计
    ├── heartbeat.json             # 保活文件（每周更新，防 GitHub 停用定时任务）
    └── history/                   # 最近 8 个历史版本，可回滚
```

---

## 四、部署（5 步）

```bash
# 1. 建 public 仓库（必须 public：jsDelivr 不服务私有库）
gh repo create moyuer-api --public --clone
cd moyuer-api

# 2. 拷入本项目
cp -r /path/to/moyuer-api-repo/. .

# 3. 首次提交
git add -A && git commit -m "init: 摸鱼接口聚合镜像" && git push -u origin HEAD

# 4. 跑一次（网页 Actions 里点 Run workflow 也行）
gh workflow run update-interface.yml
gh run watch

# 5. 验收
cat dist/meta.json      # sites_total 应该是 349 左右
cat dist/sources.txt    # 看每个源的状态和合并明细
```

跑完后 `dist/interface.json` 的 `spider` 会自动变成：

```
https://cdn.jsdelivr.net/gh/<你的用户名>/moyuer-api@main/dist/spider.jar;md5;<实际md5>
```

用户名/仓库名不用改，workflow 从 `github.*` 上下文注入。

---

## 五、壳子里填哪个地址

首选 jsDelivr：

```
https://cdn.jsdelivr.net/gh/<用户>/<仓库>@main/dist/interface.json
```

备用（GitHub 加速前缀）：

```
https://ghfast.top/https://raw.githubusercontent.com/<用户>/<仓库>/main/dist/interface.json
https://gh-proxy.com/https://raw.githubusercontent.com/<用户>/<仓库>/main/dist/interface.json
```

注意：

- jsDelivr 对 `.json` 有缓存（几分钟~12 小时）。急看新版加参数 `?v=2026122111`，或用 commit 固定 `@<sha>/dist/interface.json`。
- 备用前缀只影响 `interface.json` 的取用，`spider` 那条仍走 jsDelivr，主备互不牵连。
- 该配置的 `lives` / `danmaku` 走 `127.0.0.1:5266`，是 **WebHomeTV / 蜂蜜影视（FongMi）系壳**的内置服务；换老旧白壳点播能用、直播和弹幕会缺。

---

## 六、更新频率与「保活」

- **自动更新：每周一次**，`cron: 0 3 * * 1`（UTC）= 北京时间**每周一 11:00**。想改就改 workflow 里的 cron。
- **不只是"不变就不提交"**：GitHub 有个坑——仓库连续 **60 天没有提交**，scheduled workflow 会被自动禁用。所以脚本每次运行都会写 `dist/heartbeat.json`（日期变了就变），保证仓库每周至少一个提交，永远不会进入"长期不动"状态。
- 如果哪天还是被停用了：仓库 → **Actions** → 左侧选 `update-interface` → 点 **Enable workflow**，一次点击即可恢复。
- 只在"接口内容有变化 或 心跳日期变化"时才 commit，所以不会一天刷一堆空提交。

---

## 七、要改的地方

| 位置 | 改什么 |
|---|---|
| `my.json` → `sources[]` | 加源；`role: "primary"` 主源 / `"aggregate"` 聚合源；`enabled:false` 停用 |
| `my.json` → `sources[].base` | 聚合源解析相对路径的基址；不填按 url 自动推导 |
| `options.mirror_spider` | `false` 则不镜像 jar（省 2.9MB，但上游 jar 挂了你就跟着挂） |
| `options.first_ok_only` | 默认 `true`：抓到一个成功主源就停；全量体检用 CHECK_ALL=1 |
| `options.keep_history` | 历史版本数，默认 8 |
| `options.heartbeat` | 保活文件开关，默认 true（建议别关） |
| 环境变量 `UPSTREAM_UA` | 上游换 UA 白名单时改这里，不用动代码 |
| 环境变量 `SPIDER_BASE` | jar 想走自己的域名/Worker 时改这里 |

### 加一个自己的聚合源

```json
{
  "id": "mysrc",
  "name": "某某接口",
  "role": "aggregate",
  "url": "https://example.com/tv.json",
  "base": "https://example.com/",
  "enabled": true
}
```

加完提交，Actions 会自动触发一次（`push` 里监听了 `my.json`）。

---

## 八、已知坑

1. **上游随机 503**（`upstream connect error`）：不是墙，是它自己回源抖。脚本每源重试 2 次 + http/https 反协议兜底，5 个入口互为备份。
2. **只有 https 稳**。`http://www.y456y.com` 时通时不通，别在壳里填 http。
3. **md5 必须同步**。改 jar 不重算 md5 = 所有 `csp_*` 站点变灰。脚本用实际文件哈希写回。
4. **聚合不是越多越好**。跨源合并的 `csp_*` 站点如果不在你的 jar 里，就是死站点——这是脚本要白名单过滤的原因，别手动把它们塞回去。
5. **合规**：镜像+聚合是二次分发别人的接口。上游可能加 UA 白名单/签名，届时你的定时任务会开始 100% 失败（脚本会保留旧版、给 warning，不会毁掉仓库）。所以多源 + `last-good.json` 才是长期可用的关键。
6. **仓库体积**：jar 2.86MB 没问题（仓库建议 <100MB、jsDelivr 单文件上限 20MB）。上游哪天涨到几十兆，改成传 Release 再从 Release 取直链。

---

运行记录（2026-12-21 本机实测）：

```
主源 www.y456y.com  → 第1次 503 → 重试成功，101 站点
首源成功，其余 4 个入口转入故障池
补充 js.json 298 站点 → 新增 228（丢 csp 不匹配 65，重复 5）
补充 0821.json 86 站点 → 新增 20（丢 csp 不匹配 32，重复 34）
聚合结果：101 → 349 站点
spider md5 322eb74e…（缓存命中，跳过重复下载）
写入 dist/interface.json（v2），heartbeat 同步刷新
```
