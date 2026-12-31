# LibreTV Android 更新源

本仓库仅用于 LibreTV 安卓独立版的应用内更新，不包含任何账号、本机隐私或统计数据。

- 更新清单：`https://github.com/YDisease/libretv-updates/releases/latest/download/update.json`
- 安装包：`https://github.com/YDisease/libretv-updates/releases/latest/download/LibreTV.apk`
- 云端片源：`https://github.com/YDisease/libretv-updates/releases/latest/download/sources.json`

`update.json` 字段：`versionCode`、`versionName`、`apkUrl`、`sha256`、`notes`、`size`。

`sources.json` 是 LibreTV 1.4.3 读取的云端片源清单，格式为 JSON 数组，每项包含 `name`、`url`、`isAdult`。App 启动或手动同步时会从上面的固定地址拉取整份清单，无需重新安装 APK。

## 自动更新片源

工作流：`.github/workflows/update-sources.yml`；脚本：`update_sources.py`

- 定时：每天北京时间 **08:00、14:00、20:00** 自动执行（对应 UTC `00:00、06:00、12:00`）；也可在 Actions 页面手动触发。
- 候选来源：当前 `sources.json`、两个公开候选订阅（`libretv-source-list` 和 `Shupian0510/libretv-33-sources`，可用 `config/candidate-feeds.json` 覆盖）、可选 `config/extra-sources.json` 手工添加的源。
- 网络位置校正：GitHub Actions 运行在海外，会误选“海外能访问、中国大陆打不开/503”的源；因此默认只在**已在中国大陆网络实测可用**的主流域名白名单内优选（白名单在同目录脚本的 `DEFAULT_ALLOWED_HOST_SUFFIXES`，包含光速/红牛/豪华/虎牙/金鹰/U酷/暴风/魔都/百度等及同目录镜像）。本地发现新源时可设环境变量 `ALLOW_ALL_CANDIDATES=1` 临时放开，验证后再把域名加入白名单。
- 搜索真实性校验：使用「爱、哪吒、庆余年、流浪地球」4 个关键词逐个调用搜索接口，要求至少 3 个关键词返回名称相关的结果；如果搜索接口忽略关键词、原样返回默认列表，直接淘汰。
- 稳定性校验：列表接口响应超过 **8 秒**、或平均搜索响应超过 **6 秒**的源淘汰；列表少于 5 条或搜索接口报错（如 403）也淘汰。
- 评分：综合搜索可用性与相关性（40 分）、近两年内容占比（20 分）、可播放地址比例（15 分）、画质标识（10 分）、目录规模（5 分）、响应速度（8 分）、HTTPS（2 分），最多保留 **12 条**。
- 去重：同一内容指纹、同一站点不同接口路径、前 20 条片名重合度达到 60% 的近似镜像都只保留本次分数最高的一条；不再优先保留旧清单里的低质量源。
- 安全过滤：跳过标记为成人源或名称命中成人关键词的候选；拒绝内网/保留地址、非 80/443 端口、带账号密码或带查询参数的 URL。
- 安全兜底：少于 **4 条**源通过验证时，工作流会失败并保留旧 `sources.json`，不会把可用清单覆盖坏。
- 发布方式：有变化时先覆盖最新 Release 的 `sources.json` 资产，再把文件提交回本仓库；没有变化则只留下检查报告。

### 手工调整

- 临时加一条候选源：在本仓库新建 `config/extra-sources.json`，格式为 `[{"name":"名称","url":"https://...","isAdult":false}]`。
- 覆盖候选订阅：在本仓库新建 `config/candidate-feeds.json`，格式为 `{"candidate_feeds":["https://..."],"manual_sources":[]}`。
- 修改定时：修改 `.github/workflows/update-sources.yml` 里的 `cron`（注意 GitHub Actions 用 UTC）。
- 查看每次结果：在 Actions 的运行记录里下载 `source-report` 工件。

> 第三方片源由公开站点提供，评分只代表接口可用性和更新程度，不代表内容合法性或长期稳定；如发现异常，可直接修改 `config/extra-sources.json` 或调整候选订阅。