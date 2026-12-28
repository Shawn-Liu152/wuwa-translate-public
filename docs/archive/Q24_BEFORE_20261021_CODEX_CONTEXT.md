# 翻译工作台当前事实与交接

更新：2026-10-20。

## q23 下载修复与原任务保护

- 延续用户在真实任务报告后要求“开始修复/继续”。实现和验证位于project_files/q23；正式/镜像安装状态只以installation-receipt.json及post-install-verification.json为准。不是新翻译模型评测，不恢复付费调用或Whisper。
- 修复fast Range遇CDN302失败：最多2次HTTPS googlevideo.com跳转，拒绝其他主机、用户信息、异常端口及无效地址；跨跳转只留公共请求头和闭合Range，不转发Cookie/Authorization，不接受Set-Cookie。最终206、Content-Range、长度、请求预算和取消仍严格检查。HTTPX远端仍使用显式代理。
- 本地relay的FFprobe/FFmpeg仅在自身子进程环境移除代理并设置回环NO_PROXY，不改主进程、模型或yt-dlp代理。原生媒体下载增加90秒无真实进展期限和FFmpeg输入30秒读取等待上限；重复日志/百分比不续期，支持的媒体文件增长续期，第二音轨及合并输出可正常推进。该期限不是视频总时长上限，原本地备用合并仍沿用既有总限。
- Windows下载入口仍以-I隔离并使用显式受信依赖；导入yt-dlp前加入匿名Job Object，非继承句柄到下载进程退出自动关闭，终止所拥有后代，修复父先退出而FFmpeg仍占着stdout的残留。建立保护失败则不启动无保护下载，中文错误以UTF-8输出避免GBK子进程乱码。真实合成父/子生命周期测试与模块隔离/venv测试验证，无真实用户视频编码。未宣称其他平台获得相同Windows生命周期保证。
- RED证据原样保留：302、代理隔离、停滞、FFmpeg输入参数、无关日志增长；另8项失败为2个真实合成后代清理和6种合法媒体格式误杀。修复后的相关/完整隔离回归与源码封存以最终release收据为准，默认权限真实relay探针失败和一次错误测试路径记录不算通过。全部pytest仅在带独立.git的q23/c运行。
- 下载错误后从原任务单独重试视频，已完成字幕/检查点保留；FAQ与test_web_api同步。只发布web层、对应测试和当前交接，pipeline目录Python文件集合/字节保持，因此此次安装不额外改变源准备缓存代码指纹；不代表所有历史任务本来就可透明续跑。44保护项、Oct19真实输入/风险/冻结runtime安装前后只读核验，不复制测试数据回正式。
- 只读审计确认：Len的3次额外补译来自english_residual而非q21术语策略；普通Title Case词误判疑似实体有根因，但pipeline更改会使付费缓存指纹失效，需单独版本化兼容。此轮未修改残留策略、实体检测、提示、TM、词库或旧任务风险。UI的humanDone实际显示“已确认或保存”，不读取AI字幕侧车，不能认定17条AI改文已被算作人审。风险记录缺少来源是独立协议缺口，不能用字幕ID反推主体。
- 仍未通过：源ASR/未知专名的内容验收、首译质量提升比例、无人审校及链接到硬字幕成片五倍提速。下一步先设计新任务的残留重试策略与旧付费缓存兼容，再做有来源依据的普通词误报修复；不可批量清除Oct19的18项必审风险或猜Len为已确认角色。

## 10月19日真实任务验证：仅诊断样片，质量未通过

- 用户在q22后要求新真实任务，RIJ7-QId05M原片00:30–06:30、qwen3.8-flash、1080p60；控制/证据在project_files/real_validation_20261019，重媒体D:/photos/SubtitleValidation/20261019_RIJ7-QId05M。原40分钟收据wall_deadline保持失败。累计10请求，之后恢复/AI审校/烧录零新增翻译API；不因24上限仍有余量而继续付费。
- 57语义单元全部AI对照，q22实际collect/prepare后17最小补丁由独立AI批准、经既有bulk写任务内AI侧车，未写TM/Gold。16个源疑点（含片段边界/ASR/未知专名）仍保留。自动二审本例0语义模型调用、0改文，不能宣称二审已提升准确率。
- risk-review-final拒绝18项风险整体变verified：其中8项缺来源，10项仅窄风险可排除（8项实体误报及19/20两项有意残留）；verified实际清门禁，不能用预览声明掩盖。UI统计标签为“已确认或保存”，不是真人Gold；17条AI改文有独立侧车，不改风险状态。全部风险/手工文本原样保留，正式burn_review_ready=false；finish_preview.py/verify_delivery.py是未执行拒绝草稿，严禁当成功脚本复用。
- 独立diagnostic-preview/AI验证样片_原字幕待核验_1080p.mp4（417489342字节）由现有烧录器生成，全程警告水印，不登记正式交付artifact。diagnostic-verification.json25项结构检查通过：360秒/1080p60、完整音视频解码、112显示cue文本/顺序/逐单元时间覆盖、3帧实际水印/字幕可读、44保护文件及原source/R1/R2不变。未听辨原声；quality_pass/正式交付/5倍验收全部false。
- 时间：原字幕26.453秒可用，恢复后翻译队列185.343秒；成功媒体恢复107.922秒，样片烧录42.750秒；原提交至诊断样片5691.102秒包含失败恢复、AI审查、执行者额度中断及等待，不当常规速度或跨视频提速比。usage不全，cost0不当免费。
- 实证：CDN302在fast Range直接失败；native外部FFmpeg无进展/输入超时缺口；继承代理影响本地relay探针。只在一次任务恢复进程内有限解析googlevideo跳转并清子进程代理（HTTPX仍显式7890）后成功，未改该真实任务冻结runtime源码。此处是当时的实测发现和运行恢复，后续正式下载修复见q23安装收据。
- 后续未知名无新证据补译与普通词误报须处理旧付费兼容，AI/人审来源需可靠协议。保持no Whisper、无证据不猜名；官方自动字幕也写Len，并未确认Lynae。详见本次交接.md和真实任务验证报告.html。本视频已见，不能作为下一次新留出。

## q22 已批准AI批修入口的离线审校工具

- 延续用户确认的“只提供AI批量修正入口”。新增tools/ai_batch_review_core.py与tools/ai_batch_review.py，仅处理已保存全字幕JSON；分包、收集keep/replace/source_needed、独立补丁复核后由Codex显式批准导出既有bulk请求体。用法见docs/AI_BATCH_REVIEW.md；不增加页面、不调用模型或HTTP、不提交任务、不清风险、不写TM/Gold。
- 每个命令显式指定job_id；包绑定完整视图内容，包括全部ID/时间/原文/自动译文/当前有效译文/风险键。风险处理能改变有效译文而edit_version不变，因此不能只核对版本或修改行。原始API视图不含job_id，取文件的人仍必须核实实际任务身份；哈希不证明来源身份或语义正确。
- 全目标恰好一项决定，邻行只读；补丁复用原有逐字源片段、中文锚点、最小重建。每个候选绑定独立复核哈希；不同reviewer标签不证明实际独立，Codex必须真实检查。显式批准开关只导出，零修改payload=null；一次超过1000修改拒绝，提交后必须重读，禁止猜版本。prepare另核对既有bulk校验器实际保存内容与批准候选一致，首尾空白不静默trim。
- 独立首审发现候选批准字节和bulk的strip不一致，保存4项RED后修复；protocol-green37通过。最终相关/完整结果及封存文件以project_files/q22/*release*-receipt.json为准，独立审查、备份、正式/镜像/外层同步见q22/installation-receipt.json。只安装封存并审查通过的文件，测试只在独立q22/c（独立.git）执行。隔离副本包含本机测试依赖数据，不发布或写回它们。
- 保存的Oct17原始65条分3包重放，47 keep、2 replace、16 source_needed（含保守提示/跨行联动，不等于16处错译）。两条候选25/37经主Codex独立逐字复核，仅导出到q22/replay/replay-approved-not-for-submission.json，未提交已修正的真实任务；该旧视图不能用来更新当前任务。既有6处确认问题中2处给出补丁，其余4处标待来源证据。其余keep不作为准确率。原任务、付费检查点与成片保留。
- 这轮是已授权Codex审校的离线工具补齐，模型自动语义覆盖权限和首轮提示均未改变，没有新付费留出、下载、ASR或真实用户视频编码。不能认定首译质量提高比例、无人审校或五倍成片总提速；仍须新授权的同条件真实验证。
- 发布前发现pipeline目录全部Python文件进入源缓存指纹，因此离线核心移至tools/ai_batch_review_core.py，q22不增改pipeline目录代码，避免这次工具安装额外使旧付费缓存失效。增加同根缓存指纹不变回归，并核对全部pipeline文件集合/哈希与正式基线一致。首次默认权限相关测试600秒超时；允许环境相关248通过。首次完整回归因发现放置风险于143秒主动中止，均保留失败/中止收据。最终安装只使用related-release-installed与full-release-installed收据，前述记录不算通过。

## q21 真实实测源文与无效重试修复

- 用户在10月17日真实验证后指示继续，落实源真相、普通词义、旧付费输入保护的既有契约。设计在project_files/q21/设计.md。本轮无翻译API、下载、ASR或用户视频编码，不提交推送；Codex开发/审查仍使用平台额度。
- 实测K8vVKDlVG3g原片00:30–06:30，qwen3.8-flash，65单元（63对白+2音乐），9请求。自动译文109.969秒可用；包含验收脚本恢复、媒体重下、逐条AI检查和烧录，到成片945.503秒。确认6处内容问题，另2处保守消歧，1处原声疑点保留。所有原始结果和8条AI覆盖保存在project_files/real_validation_20261017及D:/photos/SubtitleValidation/20261017_K8vVKDlVG3g。报告为AI检查，不是人审Gold/独立留出成绩；已见材料不再当新留出。
- 源文误纠根因：无别名依据的编辑距离建议被升级为canonical；main one→Minion→小兵。现仅字母完全一致的分词拼写可以该路径规范化，非零编辑距离保留候选/拒绝审计。显式纠错、大小写、所有格仍保留；缺首字母和粘连启发式没有全部移除，不能宣称所有ASR/实体恢复都可靠。
- 无效重试根因：含空格/连字符的所有词条被硬锁，且硬集合只用中文值导致目标碰撞。新任务term_retry_policy=classified-pairs-v1，以源词/目标pair和既有类别判断；普通多词不因形状强制。官方类别、数字UI和同ID任务确认词仍检查；缺类别/无类别适配器保持保守。旧缺字段保留legacy-targets-v1，不变更v2提示；跨策略rebase拒绝。
- 旧源保护：prepare-cache代码指纹变化原会先覆盖源产物再rebase付费manifest。现付费/付款状态不明续跑在源写入或请求前核对缓存、输出和manifest；失效保留全部旧产物并明确停止，使用原快照或另建任务。guard后二次失效不得重建，有效冻结输入比对但不改序列化字节，付费日/韩不重复源重构。旧日/韩重构本身可能使旧cache失效，不能承诺所有旧任务透明兼容。
- 最小RED为q21/exact-defects-red-receipt.json，27失败/7通过中含新接口尚未实现的失败，不是27个独立生产缺陷。首次source-green6失败/101通过：5个旧启发式断言与源证据契约冲突，1个新增CRLF夹具造出了CRCRLF；正向别名/所有格和全部字节保留断言仍保留。后续独立审查发现孤立产物/残缺manifest的冻结缺口，单独保存RED并修复，不混报首次全绿。
- 首次完整回归为2338通过、3失败、5跳过（450.54秒）：两份交接漏三语说明且含本机个人目录；一个发布失败测试只有孤立旧建议，没有付费源检查点，被新守卫提前拒绝。现恢复三语/隐私契约，并为该测试补有效封存源与付费检查点，保留发布失败后错误证据、原输入/检查点字节不变等断言；不放宽生产守卫。
- 本轮最终发布门禁以q21/related-release-final-receipt.json及full-release-final-receipt.json为准，均要求exit0、源码封存0变动、44保护项0差异。独立审查、备份、正式/镜像/外层同步以q21/installation-receipt.json为准；安装只能复制这次封存且审查通过的文件。旧日志不替代最终门禁。
- 当前二审只做规则分流；本次实测0额外二审模型请求、0条自动改文。按需最小补丁和授权AI批修入口保留；不把结构正确/模型自信当自动覆盖授权。新的语义复核协议尚未实施，首轮带原文依据协议继续搁置；本轮没有恢复新付费对照。

## 使用与保护

- 支持 en → zh-CN、ja → zh-CN、ko → zh-CN。dry-run 编排验证与结构回归不能代替译文语义验收。
- 启动入口：<WORKSPACE>/start_workbench.bat。正式代码project_files/subtitle_pipeline；工程镜像project_files/workbench_speed_20261007/engineering。historical_copies不是运行入口。不要改用户未提交工作。
- 重媒体继续放D盘。上次验证运行目录D:/photos/SubtitleValidation/20261017_K8vVKDlVG3g。工作台状态、端点绑定凭据、Cookie等仅在原有安全存储处理，不复制进报告或日志。
- 任何pytest只在独立副本（含独立.git）执行，formal/镜像禁跑。44保护项基线见q21/before-state.json。词库、TM、Gold、真实任务、原视频/字幕/封面、历史备份与本轮原始证据不得覆盖或删除。
- 默认source-local-v2/balanced继续。source-local-v3合成对照有退步，不升默认。Whisper默认不跑。用户希望提高质量并将链接到可下载硬字幕视频总时间降至旧流程20%；缺同条件冷启动旧基线，五倍目标仍未验收。
- 已复现的共享TM子串/跨cue错匹配仍未修复：q20/probes的2个失败独立保留。旧manifest未版本化该记忆算法且未保存逐批提示，须单独设计显式兼容，不在本轮顺改prompt_builder或共享TM。

## 已发布历史与定位

- q20 数字倍率自动授权修复：已识别倍率不凭裸数字自动替换，权限v2；不是通用单位换算。完整2267通过/5跳过。q20/installation-receipt.json。
- q19 显示保留语气与显式网址：问号/感叹/省略号保留，URL有限词法保护，152旧句有限重放4条问号恢复；非新翻译成绩。q19/installation-receipt.json。
- q18 AI批修显示一致性修复：首发/批修共用render_final_subtitles，保留原子物化、版本和媒体末端门禁。q18/installation-receipt.json。
- q17 首次成片观测和有限对照：阶段计时不是关键路径证明；5分钟balanced/fast编码有限1.621倍，不是全流程五倍。q17/installation-receipt.json。
- q16 已发布的完整成片优先复用修复：先验证完整assembly，再查中间段，不跳全片SHA或审校。q16/installation-receipt.json。
- q15 已发布的分P参数提速修复：仅改体积上限复用完整视频、重分P，原门禁保留。q15/installation-receipt.json。
- q14 已发布的分P失败恢复修复：完整分P收据可恢复登记；旧无身份收据不猜迁移。q14/installation-receipt.json。
- 完整此前交接归档：docs/archive/Q21_BEFORE_20261018_CODEX_CONTEXT.md及HANDOFF_NEXT_WINDOW同名归档；更早授权/失败/留出边界保留，不靠重复旧材料计算质量百分比。
