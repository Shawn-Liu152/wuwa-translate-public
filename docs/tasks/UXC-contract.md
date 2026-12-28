# Task Contract: UX-C — Task Detail Tabs (Overview / Pipeline / Log / Files / Risk)

## Goal
把当前 `renderDetail()` 单一长详情（状态/进度/Technical Log/下载/过程文件/风险全堆在一个面板）重构为 **Selected Task Detail 的 Tabs 结构**：Overview / Pipeline / Log / Files / Risk。用户点击任务右侧立即更新；Log 独立可滚动区域；不改变任何 API 与数据来源。

## Scope
1. **Tab 结构**（HTML + JS）：
   - `#detail` 内增加 tab bar（role="tablist"）：Overview / Pipeline / Log / Files / Risk
   - 每个 tab 对应 panel（role="tabpanel"），切换时只显示当前 panel（DOM 保留或重新渲染均可，需保持 aria 契约）
   - 默认打开 Overview
2. **内容分区**（把现有 renderDetail 输出拆到各 tab）：
   - **Overview**：任务状态、workflow 进度条、下一步操作（新任务直接使用 ready_for_translation；旧 waiting_capcut 仅作兼容）、主下载按钮（final-download）、job-actions（暂停/取消/删除/重试）、Phoebe 状态
   - **Pipeline**：进度明细（renderProgressView / renderLiveStatus）、stage 列表、metrics
   - **Log**：Technical Log 完整可滚动区域（logs 列表；`overflow:auto` 独立滚动；支持 auto-scroll toggle + copy（如已有能力则保留，没有则本 Task 不加新后端能力，仅布局）
   - **Files**：产物列表（artifacts 全部：交付物 + 过程文件 technicalArtifacts）
   - **Risk**：风险队列（现有 renderDetail 中的风险/round2 交互区——需确认当前风险区是否在 renderDetail 内还是单独 loadRisks 渲染；按真实代码接线）
3. **交互保持**：现有所有按钮（pause/cancel/delete/retry/resume/capcut 上传/start-translation/round2 等）的事件委托绑定方式不变（若它们依赖 #detail 内 DOM 结构，需确保 data-job/data-* 属性与委托目标保留）
4. **滚动**：Log tab 面板独立滚动；切换 tab 不重置 detail 容器滚动位置到顶部（或按用户期望：切 tab 时重置该 tab 内容顶部——选择合理行为并测试）
5. **实时**：SSE/轮询更新时，当前打开的 tab 保持（UX-F 更完整处理，本 Task 至少不重置 tab）

## Non-Goals
- 不做批处理/多选（UX-D/E）
- 不改任何 API
- 不重绘品牌
- 不新增后端能力（copy/download log 若已有则保留，没有则不做）

## Files Likely Involved
- `web/index.html`（#detail 内 tab bar 容器结构，若放在 HTML 静态则加；若 JS 渲染则只加容器）
- `web/static/app.css`（tab bar/panel 样式、Log 滚动容器、品牌一致）
- `web/static/app.js`（renderDetail 拆分：tab 状态、各 tab 渲染函数、tab 切换逻辑、事件委托保持、SSE 更新时不重置 tab）
- `tests/test_web_ui_structure.py`（tab 结构断言 + aria 契约）
- **`docs/HANDOFF_NEXT_WINDOW.md`（AGENTS.md 要求，授权）**

## Constraints
- **保留全部现有按钮/交互/数据**（逐项对比 renderDetail 输出清单：workflow/next-action/job-actions/final-download/artifacts/risks/logs 一个不能少）
- 保留 aria：tablist/tab/tabpanel、aria-selected、aria-controls、键盘方向键切换（如合理）
- 事件委托：现有 document-level 委托（data-job 等）必须继续工作——**不能因拆 tab 丢失按钮**
- Log 滚动独立于页面与 detail 容器

## Acceptance Criteria (verifiable)
- [ ] AC-1: #detail 有 tablist（5 个 tab：Overview/Pipeline/Log/Files/Risk）+ 对应 tabpanel（DOM 结构断言）
- [ ] AC-2: 默认 Overview 选中且可见
- [ ] AC-3: 切换 tab 显示对应内容（Log 显示日志、Files 显示产物、Risk 显示风险）
- [ ] AC-4: 现有全部按钮/交互保留（测试断言关键 data-* 委托目标存在：pause-job/cancel-job/delete-job/retry-job/resume-job/start-translation/capcut-form/round2 等）
- [ ] AC-5: Log 面板独立滚动（CSS 断言 overflow:auto + 高度受限于容器）
- [ ] AC-6: SSE/轮询更新不重置当前 tab（源码钩子断言：更新逻辑不修改 tab 状态；或测试模拟）
- [ ] AC-7: 全量 pytest 通过（500+）；JS syntax OK；无 JS 错误

## Required Tests
- `python -m pytest tests/test_web_ui_structure.py tests/test_web_api.py -q` 全过
- 全量 `python -m pytest -q` 不回归（500+）
- `node --check web/static/app.js`

## Forbidden Changes
- 不修改 API
- 不删除任何现有按钮/字段/数据呈现
- 不修改 rail 导航与其他视图
- 不做视觉品牌重设计

> 后续流程简化补充：正常新任务不再生成 waiting_capcut，直接使用 ready_for_translation。2026-10-09 源预检冲突例外：原始事件与选中字幕存在实际内容或严格时间冲突时，复用 waiting_capcut 补充已确认主字幕；此时自动来源快捷按钮不能绕过冲突。历史待剪映任务仍可上传补充字幕或直接使用自动来源继续。
