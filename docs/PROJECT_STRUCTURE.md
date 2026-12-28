# 项目与用户目录结构

> 当前事实：2026-10-07。路径改名不改变 `download/<job_id>`、resume、manifest 或 Web API 契约。历史 ZIP 内部名称仍以其发布时版本为准。

## 用户可见目录

```text
cc/
├─ start_workbench.bat
└─ project_files/
   ├─ stop_workbench.bat
   ├─ downloads/              # 指向现役 download/ 的目录联接
   └─ subtitle_pipeline/
```

日常启动只需根目录的 `start_workbench.bat`。`downloads` 与程序实际任务目录是同一批文件，不是复制副本。

## project_files

```text
project_files/
├─ subtitle_pipeline/        # 现役 Git 仓库和运行环境
├─ external_tools/
│  ├─ CapCutSRT/             # 独立 Git 仓库
│  └─ Y2A-Auto-audit-20260908/ # 独立 Git 仓库
├─ historical_archive/
│  ├─ existing_archives/
│  └─ test_snapshots/              # 旧隔离副本，含需保留的历史素材
└─ local_config/
   └─ .claude/
```

## 现役仓库职责

| 目录 | 职责 |
|---|---|
| `web/` | 工作台 UI、API、任务编排与用户配置 |
| `pipeline/` | 字幕解析、来源处理、翻译与审校核心 |
| `download/` | 真实任务材料和结果；父目录“downloads”直接指向这里 |
| `data/` | 术语、翻译记忆与 Prompt；禁止当缓存清理 |
| `tests/` | 自动化测试 |
| `docs/` | 当前规范、交接与历史说明 |
| `tools/` | 构建、诊断与验收工具 |
| `.venv/`、`.runtime_deps/` | 本机运行依赖，不提交 Git |

## 路径兼容

- 根目录启动脚本调用 `project_files\subtitle_pipeline\start_web.bat`；`project_files\stop_workbench.bat` 调用 `subtitle_pipeline\stop_web.bat`。
- 仓库自身的启动脚本仍以脚本所在目录为项目根，因此源码 checkout 和便携包行为不变。
- `downloads`使用 NTFS Junction，移动或删除它不会更改 Git 历史；重建时目标必须指向现役仓库的 `download/`。
- 历史 `.sp_*` 快照只作证据保留，不是现役启动入口。

## 修复用户入口

仓库已经位于 `cc\project_files\subtitle_pipeline` 时，可在 PowerShell 中运行：

```powershell
.\tools\setup_cc_layout.ps1 -CcRoot <cc目录> -ProjectRoot <现役仓库目录>
```

脚本创建或覆盖根目录启动脚本及 `project_files` 中的停止脚本，并在不存在时创建 `project_files/downloads` Junction；若已有同名路径指向其他位置会立即停止，不会移动或删除其中数据。

## 2026-10-07 清理与整理

旧真实任务、字幕/封面导出、下载大缓存、测试缓存已按用户要求删除。download 与 downloads Junction 保留用于新任务；旧任务不能再resume。13个以前的 workbench_*、security_*、startup_diagnostics、migration_to_d_20261003 目录位于 project_files/historical_archive/maintenance_runs/，保留代码/交接备份。当前质量改造隔离工程仍位于 qwen38_d27kEv7SwSI_20261003/engineering-oct04。完整移动对照为 project_files/cleanup_start_20261007/cleanup-progress.json；用户目录说明为 project_files/目录说明.md。
