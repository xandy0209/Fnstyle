# verify/archive —— 已归档的回归探针

这里的脚本**不再参与 `run_all_verify.py` 的全量回归**（它只扫 `verify/` 下的 `verify_*.py`）。
保留它们是因为它们记录的是**真实踩坑的定案证据**，删掉等于丢掉历史。

---

## 一、同源网关形态相关（v1.2.3 归档）

### 归档原因

v1.2.3 **删除了「同源网关」发布形态**，桌面入口改为**直连容器端口**（零代理、零改写）。

删除的理由（实机取证，2026-12-04）：

1. **fnOS 桌面顶层永远是 HTTPS**
   NAS `/usr/trim/nginx/conf/nginx.conf`：`listen 5443 ssl http2` / `443 ssl` / `80` / `580`，
   且 80/443/580 **全部 302 跳到 `https://$host:5443`**
   ⇒ 桌面窗口顶层恒为 HTTPS
   ⇒ iframe 内嵌明文 HTTP 容器端口**必被浏览器按混合内容拦截**
   （Chrome 无头实测：HTTPS 顶层 → HTTP iframe = `NO_CONTENT_DOCUMENT`；
   连 `127.0.0.1` 都不豁免）

2. **网关会改写上游内容 → 污染 SPA 路由基准**
   部分 SPA 应用的 `base_path` 字段**兼作路由基准** ⇒ 网关给它加前缀后
   路由守卫跳空、页面白屏、地址栏丢前缀（规则 77）

3. **fnOS 没有「容器端口 HTTPS 化」的原生机制**
   扫全部 `conf.d/*.conf` 的 `proxy_pass`：`/app/` → `trim_http_cgi.socket`（fnOS 自有协议）、
   `/docker/*` → `trim_docker_sm.sock`，**无任何针对 docker 容器端口的 HTTP→HTTPS 反代**

4. **fnOS 原生 entry 机制本来就能直连**
   `app entry list` 实机证据：`type=url` + `protocol=http` + `port=5244`
   + `fnDomain=fnstyle-dk-openlist-main`（三级子域 = FN Connect 外网中继域名）
   ⇒ 内网直连本机、外网经 FN Connect 到同一端口，**无需自己判网络**
   （这正是 QLink2Desktop `routeDirect` 的同款机制）

### 归档的脚本

| 脚本 | 测什么 | 为什么值得留 |
|---|---|---|
| `verify_gw_asset_version.py` | 网关资产版本号机制（`?v=` 让浏览器强制回源） | 证明了「改响应头救不了已缓存的 immutable 条目，必须让 URL 变」—— 这条结论**已迁移**到 `compute_shell_asset_version()`（壳内容指纹） |
| `verify_gw_base_path_api.py` | 网关的 `base_path` / `api` 字段分工 | 规则 77 的定案级证据：真网关 + 真上游 + 无头 Chrome + 正交 A/B；「后端正常 ≠ 前端能渲染」 |
| `verify_gw_cache_control.py` | 网关缓存头作废 | 证明 `no-cache` 只对「下一次真正回源」生效，已缓存的 `immutable` 条目不会失效 |
| `verify_gw_probe_roots.py` | 网关运行时路径根探测（`_ASSET_ROOTS` 白名单） | 说明硬编码白名单不可靠，必须运行时探测 |
| `verify_gw_slash_join.py` | 网关的 `/` 拼接修复（`return"/"+a` → 带前缀） | 根因是 Rolldown 打包产物 `mb=function(a){return"/"+a}` ⇒ 到不了网关 socket ⇒ 404。**这条结论对「带前缀的代理路径」仍然成立**，但直连形态下不存在该问题 |
| `verify_gw_access_log.py` | 网关访问日志 + BrokenPipe 静默 | 说明「没日志」不等于「没请求」—— 当时 NAS 上根本拿不到证据 |
| `verify_nas_old_vs_new.py` | NAS 新旧同名重装 A/B 实验 | 测的是 gateway 版 `cmd/main`（`wait_upstream` 同步阻塞 31 秒 ⇒ 堵死 appcenter start） |
| `verify_startup_block_hypothesis.py` | 「服务行不出现」的归因实验 | 同上，测的是 gateway 版 `cmd/main` 的阻塞行为 |

### ⚠️ 结论仍然有效的部分

- 「服务行不出现 = `cmd/main` 同步阻塞把 appcenter start 堵死」⇒ **归因结论仍成立**（规则 74）
  但**被测对象已不存在**：v1.2.3 直连形态的 `cmd/main` 是空转脚本
- 「`?v=` 必须是内容指纹」⇒ **已迁移**，现在叫 `compute_shell_asset_version()`
- 「混合内容必被拦截」⇒ **仍成立**，且是本次架构定案的**决定性约束**

### 若要复活

这些脚本测的是**已删除的形态**。若未来重新引入网关形态（例如给不支持 FN Connect 的环境兜底），
需要**改写**为 NAS 实机实验脚本，而不是直接跑 —— 它们大量依赖 `app/ui/gw_proxy.py`
（该文件已从仓库删除，基线快照在 `.workbuddy/baseline/gw_proxy.py.bak-1.2.3`）。

---

## 二、归档规范

新增归档脚本时，请在本文件里补一段说明，包含：

1. **归档原因**（代码/形态变了？还是环境依赖不可复现？）
2. **结论是否仍然有效**（哪些结论迁移到了新实现？）
3. **复活条件**（要改写成什么样才能再跑？）
