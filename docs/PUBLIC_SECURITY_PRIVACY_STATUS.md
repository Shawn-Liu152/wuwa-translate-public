# 公开版安全与隐私状态

> 0.3.0 发布时的范围说明，不是完整安全审计报告，也不保证不存在未知漏洞。当前源码版本为 `0.3.0`（对应内部维护版本 `q87`）；公开可下载资产应以 GitHub Releases 中已核实的标签、资产和校验文件为准。

## 公开与私有边界

| 项目 | 当前边界 |
|---|---|
| 仓库 | `wuwa-translate-public` 是单独创建、无原私有 Git 历史的公开仓库；原私有开发仓库继续保持 Private，不推送旧历史。 |
| 许可 | 项目原创源码和文档采用 MIT（`LICENSE`）；CPython、Deno、Python wheels、UI 图片/桌宠素材、游戏内容和商标须按各自权利与声明处理（见 `THIRD-PARTY-NOTICES.md` 与 `ASSET-RIGHTS.json`）。 |
| 数据 | 公开快照不含真实任务、个人翻译记忆、内部报告、测试截图和私有 benchmark 语料；`data/translation_memory.json` 为空结构（0 条记录），`data/glossary.db` 为经 `VACUUM` 清理未使用页且通过隐私扫描的脱敏术语副本。 |
| 运行范围 | 本工具仅限本机 `127.0.0.1` 单用户运行，使用进程内随机临时会话令牌与显式 Origin/Host/CSRF 边界；严禁改绑 `0.0.0.0` 暴露至公网或不受信任局域网。 |
| API Key | 新输入的 Key 可选仅本次会话或绑定完整 Base URL 后安全保存至 Windows Credential Manager；页面不回显 Key 原文，错误日志与任务文件统一脱敏。 |
| 第三方组件 | 仓库与便携基础包均不捆绑商业字体、FFmpeg、Whisper、CUDA、模型权重、用户任务、Cookie 或 Key。 |

## 版本核验

静态检查、前端契约与公开回归结果以对应提交的 GitHub Actions 记录为准。旧版测试数不适用于此版本。构建前仍需核实图片再分发权利。
