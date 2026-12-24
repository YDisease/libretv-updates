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
- 候选来源：当前 `sources.json`、脚本内置公开候选订阅（可在 `config/candidate-feeds.json` 覆盖）、可选 `config/extra-sources.json` 手工添加的源。
- 验证内容：列表接口是否可用、关键词搜索是否真的能搜到影片、响应延迟、近两年内容占比、可播放地址占比、画质标识、目录规模。
- 去重规则：同一内容指纹的镜像源、同一站点的不同接口路径只保留一条；当前已可用且排名靠前的源优先保留。
- 安全兜底：少于 8 条源通过验证时，工作流会失败并保留旧 `sources.json`，不会把可用清单覆盖坏。
- 发布方式：有变化时先覆盖最新 Release 的 `sources.json` 资产，再把文件提交回本仓库；没有变化则只留下检查报告。

### 手工调整

- 临时加一条候选源：在本仓库新建 `config/extra-sources.json`，格式为 `[{"name":"名称","url":"https://...","isAdult":false}]`。
- 覆盖候选订阅：在本仓库新建 `config/candidate-feeds.json`，格式为 `{"candidate_feeds":["https://..."],"manual_sources":[]}`。
- 修改定时：修改 `.github/workflows/update-sources.yml` 里的 `cron`（注意 GitHub Actions 用 UTC）。
- 查看每次结果：在 Actions 的运行记录里下载 `source-report` 工件。

> 第三方片源由公开站点提供，评分只代表接口可用性和更新程度，不代表内容合法性或长期稳定；如发现异常，可直接修改 `config/extra-sources.json` 或调整候选订阅。