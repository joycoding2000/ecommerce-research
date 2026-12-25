# 战术服装竞品研究 · 真机采集台（Android 淘宝 App）

面向中国大陆 Android 淘宝 App 的店铺逐件巡查与价格校准工具：用户在页面填写店铺名和 HTTPS 店铺地址，程序自动打开店铺、进入“全部宝贝”、逐屏登记商品、逐件进入详情页采集字段、返回列表继续，直到可靠末页；支持断点续采、单店恢复、刷新批次、详情页/SKU 校准、HTML 报告、Excel 明细与 OpenCode Go 汇总分析。

> **仓库内容说明**：本仓库仅跟踪源码、测试与文档；`artifacts/`、`reports/`、`data/`、本地数据库（`samples.sqlite*`）以及导出的 CSV/XLSX/ZIP/日志等运行产物包含真实采集数据，已在 `.gitignore` 中排除，不随仓库分发，需在本机运行后生成。阶段报告与采集数据摘要（如 `DATA_SUMMARY.md`、`VALIDATION.md`、`M0.*` 结果/计划等）仅保存在本地，不进入公开仓库。
>
> **脱敏说明**：公开仓库中的店铺名、店铺 URL、shopId/sellerId、商品 ID、商品标题与统计数字均为合成占位数据，不代表真实采集结果。

## 1. 环境与快速检查

- Python 3.10+。核心逻辑仅使用标准库；真机 SKU 面板高亮判定与区域截图裁剪需要 Pillow（`pip install -r requirements.txt`）；Excel 由内置 `xlsx.py` 写出，测试校验 `.xlsx` 时可选使用 openpyxl（`pip install -r requirements-dev.txt`）。
- Android SDK Platform-Tools（`adb`）。程序按 `ADB_PATH` → `PATH` → `ANDROID_HOME/ANDROID_SDK_ROOT` → 常见安装目录自动查找。
- 本机 OCR：Windows 10/11 自带 `Windows.Media.Ocr`（需安装简体中文语言包 `zh-Hans-CN`），由 `ocr.py` 调 `tools/ocr_worker.ps1` 常驻 PowerShell 进程；不联网、不调用第三方云 OCR。
- OpenCode CLI ≥ 1.19.0，已登录 OpenCode Go 订阅凭据。

```powershell
python manage.py env
```

输出仅显示版本、设备状态与凭据条目数，不输出任何密钥内容。

## 2. 启动与 Owner 最小操作

1. **手机**：Android 真机开启开发者选项 → 打开“USB 调试”（及厂商的“USB 调试（安全设置）”）→ 连接电脑并在手机弹窗中授权本机；保持淘宝 App 处于已登录状态、屏幕常亮（程序会执行 `svc power stayon true` 与 `screen_off_timeout=1800000`）。
   - 程序只做：打开店铺链接、点击“宝贝/全部宝贝”、点击商品卡标题、滑动列表、返回、读取页面节点/Intent 文本；打开 SKU 面板优先用明确“选择规格/已选…”，无此类入口时可用详情页“加入购物车”兜底（未选规格时只弹面板）；**面板内绝不点确认加购/领券购买/立即购买/结算/下单/支付**；规格区缺货/灰显项可点选以确认库存但绝不点底部按钮，选中颜色+尺码后若底部出现“找相似”即记无货状态；滚动详情页定位“评价”锚点读取公开评价卡片。
   - **不打开结算/提交订单、不下单/支付/领券、不点收藏/关注/客服、不自动绕过登录或验证码**；遇到验证/访问限制立即停止并保存断点。
   - **结算页校准需 Owner 本人操作**：单件结算页（确认订单页）的标价/券后/预估/应付/运费只能由本人在手机上核对后经 web 控制台或样本接口录入，程序不代点加购确认、领券或结算。
2. **OpenCode Go**：本人登录 OpenCode Console → Go subscription，确认 **Use balance 已关闭**（关闭后额度耗尽只阻止请求，不会从余额按量扣费）。
3. **店铺**：本机启动 `start.cmd`（或 `python app.py`），访问 `http://127.0.0.1:18880`，填写页面上的真实店名与 HTTPS 店铺地址（也可用 `manage.py add-shop`）：
   - 槽位 0–3 可按需配置目标品牌旗舰店、授权店或其他店铺；品牌归属与授权状态一律按“用户指定，待核实”记录，不会自动认作官方。
4. 先点“逐店逐件采集 / 继续”。若遇登录/验证/访问限制/列表停滞/连续详情打不开，程序立即停止并保存断点；在手机上人工核实后再点“仅巡查/恢复：店铺名”。

### 真机页面结构与采集方法（实测）

- **店铺页**（`ShopActivity`）：用配置的 HTTPS 店铺地址打开；Intent `query=sellerId=...&shopId=...` 提供店铺 ID/卖家 ID，程序核对店名并回写 `shops.shop_id/seller_id` 作为归属证据。点“宝贝”标签进入“全部宝贝”，排序栏（综合/销量/上新/价格/尺码）+ 底部导航（首页/宝贝/直播/新品/会员/导购/客服）用于定位列表区域。
- **列表**：两列商品卡为自绘视图，节点无文字，用本机 Windows OCR 读取并按双列聚类：标题在价格上方（取最靠上的候选行，徽标/服务/榜单行过滤），价格行含 `已售/优惠后/补贴后`。商品卡临时键 `fp:<hash(标题|价格|销量|榜单|首条优惠)>`（**不含列位置，换列不生成新品**），同屏重复加 `#n`；真实 item_id 落地后写 `aliases`。**v2 已移除按标题前缀/模糊相似度自动合并**：无 ID 卡保留独立临时键及弱关联候选，同标题多 ID 不合并。列表末尾识别“没有更多内容啦/没有更多了”等标记。
- **详情页**（`TTDetailActivity`）：标题、价格（`店铺优惠后￥xxx优惠前￥yyy`、`限时补贴后￥xxx优惠前￥yyy`、多 SKU 价格带“起”、配件独立价）、销量（`已售/全网热销`）、评论入口（`评价·N`）、优惠条件来自 uiautomator XML；商品 ID/标题/价格/默认 SKU/SKU ID/卖家 ID 来自 Activity Intent（`dat=item.htm?...&id=&title=&price=&pic_path=.../<sellerId>/...` 或 `!!<sellerId>-`），`pic_path` 卖家 ID 与店铺 `seller_id` 比对作为归属证据。视频自动播放会让 `uiautomator dump` 等 idle 超时，程序用 OCR 找“图集”切静态后读取。
- **SKU 采价（v2）**：优先“选择规格/已选…”，无则用详情页“加入购物车”兜底开面板（面板内绝不点底部确认加购）；列表模式下滚动扫描颜色/尺码，多路 OCR（普通 3x + 对比度 2x + 高分辨率行 5x）读取灰显/正常选项，本地截图像素判定橙色高亮选中与灰显缺货（截图只在内存中，不落盘不写库）；按先选颜色再选尺码的规则，缺货/灰显选项仍可点选，选中组合后若底部按钮变为“加入购物车/找相似”则记 `无货` 状态、不写价格；每个可售组合需完整选中回显、数量 1、稳定主价区优惠价，排除旧价/推荐位/分期/运费/优惠前/起价/区间/冲突；组合若显示无货/到货提醒则记 `无货` 状态、不记价格；每组合立即事务落库+幂等，无 SKU ID 用本地键并标注 `local_key`。切换同级选项前先恢复深层选中回显避免灰显误判；最后维度逆序点选减少滚动。
- **评价（v2 队列）**：`review_queue` 按店铺/可比评价量与品类/价带优先（可配、非硬配额；未知与 0 区分，万+ 仅作下限；记录入选/跳过/去重/位置/来源/不足原因）；`parse_reviews_ui` 保留短评及元数据，不按字数丢弃；丢弃昵称并脱敏（手机号/邮箱/URL/@昵称/长数字等）。
- **返回列表**：详情/面板返回后确认回到 `ShopActivity` 且出现列表排序栏，列表 OCR 签名不变则沿用当前卡片与已点位置（`visited_taps` 防回跳/OCR 抖动重复进入同一卡），否则重新提取。

真机首次停留在新页面/改版后，可只读检查当前页面节点（脱敏输出，不写库）：

```powershell
python manage.py inspect --slot 0
```

## 3. 命令行（固定 Python 流程）

```powershell
python manage.py env                                            # 环境与设备/CLI 检查
python manage.py add-shop --slot 0 --name "示例旗舰店" --url "https://shop900000001.taobao.com/"
python manage.py add-shop --slot 1 --name "示例授权店" --url "https://…tmall.com/…"
python manage.py inspect --slot 0                               # 只读查看当前页面脱敏节点摘要
python manage.py walk --slot 0 --limit 100                      # 真机逐件巡查/续采（正式默认全量 SKU+详情；需已迁移 v2 调查批次）
python manage.py walk --slot 0 --limit 100 --no-sku --diagnostic-only   # 仅诊断：跳过 SKU，不得静默降级或计入正式完成
python manage.py walk --slot 0 --limit 100 --no-reviews         # 仅详情/SKU，不采评价
python manage.py walk --slot 0 --limit 100 --no-resume          # 忽略断点，从店铺顶部重新开始
python manage.py walk --slot 0 --limit 100 --refresh            # 刷新批次（重访已访问商品并保留历史观察）
python manage.py scan --slot 1 --max-screens 200 --out reports/scan_slot1.json  # L1 列表基础调查（诊断；不进详情，逐屏事务/锚点续扫）
python manage.py --db artifacts/sku-v2/samples-work.sqlite sku-v2-migrate --baseline-sha <sha>  # 仅在隔离副本初始化/迁移 v2（生产库默认拒绝）
python manage.py --db artifacts/sku-v2/samples-work.sqlite sku-v2-report --baseline-sha <sha>   # 生成 reports/sku-v2（HTML/Excel/CSV/JSON）
python -X utf8 manage.py --db artifacts/longya-full/samples.sqlite sku-v2-report --out reports/longya-full --manifest artifacts/sku-v2/baseline_manifest.json  # 仅生成新采集报告，不覆盖旧报告
python -X utf8 tools/run_longya_collection.py --max-rounds 1 --limit 1  # 隔离库专用调度（遇异常/验证立即停；日志 artifacts/longya-full/run.log）
python manage.py report --out reports                           # 旧报告（历史基线）：HTML + Excel + sources.json
python manage.py go-probe --model opencode-go/deepseek-v4.1-flash --confirm-no-balance   # 需先确认 Use balance 关闭
python manage.py go-analyze --model opencode-go/deepseek-v4.1-flash --confirm-no-balance
```

未加 `--confirm-no-balance` 时 `go-probe`/`go-analyze` 直接拒绝，不发任何模型请求；非 `opencode-go/*` 模型一律拒绝。

## 4. 文件说明

| 文件 | 作用 |
|---|---|
| `ui.py` | 解析 uiautomator XML（仅内存）、节点树/边界/可点击、登录/验证限制检测（`AccessBlocked`） |
| `core.py` | 价格标签解析、ADB 定位与设备状态、样本库 `samples`、汇总、OpenCode Go 受控调用 |
| `walk.py` | 店铺配置、回放/测试路径的导航与解析、列表启发式、详情解析、SKU/销量/评论入口/脱敏、断点续采、刷新、批次、`walk()` 真机分发；别名迁移前归档、基础证据先落库 |
| `realwalk.py` | **真机实现**：Activity/Intent 单次解码、`uiautomator dump`、OCR 列表聚类、店铺打开/全部宝贝、详情页解析与白名单原始证据、视频切图集、评价读取、无写入规格入口/OcrSkuPanelAdapter、SKU 全组合采价接入、批次内滚动/返回/恢复、计时钩子、原地断点续采（`walk_state`） |
| `sku_capture.py` | **SKU v2 全组合引擎**：逐层枚举/稳定复读/完整回显+数量 1+主价区核验/价格分类/无规格与面板失败/本地键/DBRecorder 每组合事务幂等 |
| `skuv2.py` | **SKU v2 数据域**：schema/迁移、原始证据、基础观察、SKU 观测与状态、评论队列/样本、对账、分布、计时、缺口/Go 代号化摘要 |
| `reports_v2.py` | 生成 `reports/sku-v2/`：HTML 商业报告（布局/同条件同规格比价/公开销售标识/重点评论/目标场景/经营建议）、Excel（原明细+复核）、CSV 逐件对照、JSON 摘要、manifest |
| `human.py` | 拟人节奏与随机微抖动：随机停顿、点击坐标抖动、滑动端点/时长抖动、微休息（`ECOM_HUMAN_SCALE` 可调倍率，测试设 0） |
| `listscan.py` | **L1 列表基础调查**：只扫全部宝贝列表不进详情；字段覆盖率、每 100 件耗时、`list_items`/`list_snapshots` 历史快照、增量对比、逐屏事务+锚点续扫；诊断用途 |
| `ocr.py` + `tools/ocr_worker.ps1` | Windows 本机 OCR（`Windows.Media.Ocr`）常驻 worker；截图临时 PNG 识别后立即删除 |
| `report.py` | 旧报告流程（历史基线）：HTML（覆盖度、逐件采集明细、价格标签统计、货号归并、样本、评论、批次、Go 分析、缺口）、Excel 明细、来源与缺口 JSON；标签用“已读规格选项条目数” |
| `xlsx.py` | 仅标准库的 `.xlsx` 写出器 |
| `app.py` | 本地 Web 控制台（127.0.0.1:18880，Host/Origin/Token/CSP 校验）；v2 状态块、遇验证/异常停止全部店铺调度 |
| `manage.py` | 命令行入口（环境、店铺、巡查、scan、inspect、sku-v2-migrate/sku-v2-report、旧 report、Go 探针/分析） |
| `fakes.py` | 测试用模拟设备（回放状态机），只在测试临时库使用，不写正式库 |
| `test_*.py`、`tests/` | **离线回归测试**（`test_sku_v2.py` 覆盖全组合枚举、原始证据、对账、评论队列、续扫、计时、报告一致性；`test_real.py`、`test_listscan.py`、`test_walk.py`、`test_report.py`、`test_m0.py`、`test_go.py` 等覆盖页面解析/OCR/Intent/脱敏/调度；`tests/` 覆盖 L1/L2 核心流程与真实适配器） |

## 5. 数据模型与覆盖度口径

- `shops`：槽位/店名/URL/品牌/关系（用户指定待核实）/从 URL 解析的店铺 ID/`shop_id`/`seller_id`（真机店铺页 Intent 回写并与页面店名核对）。
- `visits`：每店每商品一行；商品键优先用数字商品 ID（来自详情页 Intent `id=` 或页面文字/分享链接）；读不到 ID 时用 `fp:<hash>` 作为**临时遍历键**并保留 `id_status='未识别'`，绝不猜测商品 ID。`list_title/list_price/list_sales` 保留列表卡 OCR 原文，`title` 在详情标题核对通过后为详情页标题；`prices` 为详情页候选价 JSON `[[标签, 分], ...]`（实测标签：`优惠后`、`优惠前`、`优惠后起`、`优惠前起`、`限时补贴后`、`详情价`（无优惠标签的配件独立价）等）；`sku_options` 为 `颜色：…`/`尺码：…`/`款式：…` 列表；`review_entry` 为 `评价·N` 原文；`discounts` 为详情页优惠文案列表。
- 商品状态：`待访问`、`已访问-待核价`、`已访问-未读到价格`、`已访问-待核实`（店铺名/标题/ID 不一致或混卖疑似）、`其他品牌`（混卖店排除并单列）、`失败`（详情页未打开）。
- 列表页：逐屏提取标题、列表价格、销量原文；混卖店列表标题命中其他品牌词时不进详情直接记“其他品牌”；标题无目标品牌词则进详情核实，仍无法确认标“待核实（疑似项）”。
- `batches`：每次巡查/刷新/单店恢复一条批次，记录 `mode`（`真机` 或测试回放）、状态、中断原因、步数、发现/访问数；每店每批默认上限 100 步。
- `observations`：每次成功访问的详情价格/销量/状态快照，刷新不覆盖历史。
- `list_meta`：列表总数原文/数值、末页标记、屏幕数、未识别卡片数、已见/已处理卡片数。
- `reviews`：仅保存脱敏后的公开评论文本与规格（`spec`）；不存昵称、手机号、邮箱、URL、订单号、截图、账号信息。
- `aliases`：列表指纹键与详情解析出的数字 ID / 原始临时键的历史映射；`realwalk._canonicalize_real_cards` 只应用已验证别名，**不得按标题前缀/模糊相似度自动合并**，无 ID 卡保留独立观测与弱关联候选。
- **SKU v2（独立调查域）**：`sku_surveys`（新 `survey_id`）、`legacy_price_refs`、`survey_tasks`（状态 成功/待补/缺货/禁选/枚举不明；同店同 ID 只建一次）、`item_observations_v2`（基础观察/标题历史，未请求字段不覆盖）、`raw_evidence`（白名单原始证据，旧数据 `legacy_export`）、`sku_enumerations`、`sku_observations`（完整属性、选中回显、价格原文/标签/分、优惠条件、数量/包规、账号批次/登录状态、时间/时区、本地键 `local_key`、幂等键）、`sku_combination_states`、`review_queue`、`sku_review_samples`、`price_reconciliation`（列表/详情价格对账：同值、异值、待核实）、`item_analysis`（可重算派生：标题/品类/品牌猜测/标签）、`timing_events`、`migration_log`、`history_archive`。旧 `visits/observations/reviews/...` 保留不改。
- `samples`：本人核对的价格样本，含时间、品牌、店铺、商品 ID、标题、品类、SKU、优惠及运费条件、价格标签/金额、销量原文、匿名账号批次、地区、来源，以及标价/券后/预估/应付/运费分项（元录入，库存分）。结算“实付款/应付金额/合计”仅在出现“确认订单/提交订单”的页面提取；缺失结算页样本时不称成交价，含运费合计不当作商品单价。
- 覆盖度报告：列表总数、发现数、已访问、待访问、失败、其他品牌、待核价、未读到价格、待核实、未识别 ID、列表未识别卡、末页标记、完整标记、最新批次状态与中断原因。只有见可靠末页且无待访问/失败/列表总数差时才标完整；列表未识别或无新卡片不能证明完整。

## 6. 报告

**SKU v2 报告（当前主口径）**：`python manage.py --db artifacts/sku-v2/samples-work.sqlite sku-v2-report` 生成 `reports/sku-v2/report.html`、`details-v2.xlsx`、`items-compare.csv`、`summary.json`、`manifest.json`：

- 样本边界与基线复现、迁移对账、列表/详情价格对账、品类复核/商品布局、目标场景/功能/面料标签。
- 同条件同规格比价口径、公开销售标识/高已售优先商品、评价研究队列与旧评论重点选摘、批次/计时对账、例外/缺口、下一轮清单、经营建议。
- 新 SKU 价格分布与明细只来自新测量；合格 SKU=0 时保持空白，不填旧价、不显示 100%。
- 旧 `python manage.py report` / 页面按钮仍生成历史基线报告 `reports/report.html`、`details.xlsx`、`sources.json`（旧报告保留未改）：
  - 覆盖度与逐店核对表、店铺归属核对清单（官方直营与授权店分列，授权待核实）。
  - 品牌层按“品牌 + 核实货号”归并；未知货号单列，不合并、不做跨店简单相加；单店数据不代表全品牌。
  - 价格样本明细与按标签汇总；评论脱敏样本；批次/断点记录；OpenCode Go 分析记录；来源与缺口。
  - 数据库没有真机采集批次时，报告顶部显示“⚠ 当前数据库没有真机采集数据”；模拟/回放批次单独标记，不冒充真实。

## 7. OpenCode Go 受控调用

对齐 `vibe-research` 的 OpenCode 订阅接入纪律，并适配本机 OpenCode 2.1.4 的 V2 配置与 CLI 变化：

- 仅允许 `opencode-go/<模型ID>`；`opencode-go/deepseek-v4.1-flash` 为本机已验证可列出的模型之一；不传其他供应商模型，失败不自动切换供应商或按量付费接口。
- 每次调用前探测版本（≥1.19.0）与 `run --help` 参数；V2 使用 `run --standalone`（私有服务，确保内联配置生效）、`--format json`、`--agent ecom-analyst`、`--model`，提示词走 stdin，`--auto` 从不使用。
- `OPENCODE_CONFIG_CONTENT` 内联 V2 配置：顶层 `permissions` 与 agent 级 `permissions` 双重 `{"action":"*","resource":"*","effect":"deny"}`，`steps:1`，自定义 agent `system` 承载系统约束；环境变量白名单过滤所有 API key 与外壳 `OPENCODE_*` 覆盖项，`OPENCODE_DISABLE_PROJECT_CONFIG=1`，`XDG_CONFIG_HOME` 指向临时目录隔离全局 MCP/插件。
- 逐行消费 JSONL 事件流：`text/reasoning/step_start/step_finish/retry/background_wait/error` 之外（尤其是 `tool_use`）立即杀掉整棵进程树并拒绝结果；兼容 V2 最终回答后可能缺少 `step_finish` 的已知行为（仅当进程正常退出、无 error 事件且有正文时接受）。
- 失败分类：`quota`（额度/频率/余额/402/429）、`auth`（401/凭据）、`model`（403/404/地区/模型不可用）、`tool_denied`、`protocol`、`timeout`、`empty`、`error`；失败写入 `analyses` 表但不采用结果，不重试其他供应商。
- 只发送店铺代号化聚合汇总与覆盖度计数，不发送原始页面、账号或手机信息；无本人样本时 `go-analyze` 使用 `report.survey_summary`（计数/价格分位/品类/字段完整率，不含标题、商品ID、URL）调用 `core.analyze_survey`，有样本时仍用 `core.analyze`。
- 运行 `python manage.py go-probe --model opencode-go/deepseek-v4.1-flash --confirm-no-balance` 返回 `OK`（exit 0；使用隔离 V2 配置 + `--standalone`，仅 OpenCode Go 订阅，无按量/其他供应商回落）。本机只读验证 `opencode models --standalone` 在隔离配置下可列出 `opencode-go/deepseek-v4.1-flash`。

## 8. 测试与验证

```powershell
python -X utf8 -m unittest discover -p "test_*.py"
```

当前基线：**210 tests OK**。覆盖 SKU v2 全组合枚举（两色三尺码同价/异价、换色重置尺码、裤长/版型联动、动态缺货、默认预选、价格延迟/残留/不稳定、仅起价/区间/冲突/仅优惠前/推荐位、无规格与面板失败、不同包规、点击无回显、组合中途断电续采幂等、未知分母、旧价不入新统计、评论排序/短评、列表续扫/跨店拒绝/两次无进展停止/缺页不下架、验证退出无后续动作、v2 任务按本轮状态复访而非旧 `visits.state`、迁移重跑保留进展、安全入口拒绝图集媒体标签/裸尺码、计时与报告一致性），以及页面结构/OCR/Intent、回放/断点/刷新/混卖、L1 列表增量、旧报告/聚合摘要/脱敏、价格/样本/HTTP/Go、Go 配置/白名单/事件流/错误分类等。依赖本地真实数据库的迁移核对测试不在公开仓库内分发。

模拟测试使用 `fakes.py` 与 `tests/research_fakes.py` 的合成夹具，仅用于验证流程与回归；**不是真实淘宝页面节点，不能替代真机校准**。首次真机运行若节点结构不符，可用 `python manage.py inspect` 获取脱敏节点摘要后调整 `walk.py` 的选择规则，并把脱敏节点补入夹具。

## 9. 采集边界

- 只处理 `com.taobao.taobao` 包节点；密码页、登录页、验证码/安全验证/访问受限/账号异常立即抛出 `AccessBlocked` 并停止保存断点，不自动绕过。
- 截图仅通过 `adb exec-out screencap -p` 读入内存并写入系统临时 PNG 供本机 Windows OCR 识别，识别后立即删除，不保存到项目、不上传；不拦截网络、不读/存登录凭据、不复制账号信息。
- 不清除用户已有工作区数据；数据库 `samples.sqlite`、导出文件与临时报告不随代码分享。
- 参考：<https://developer.android.com/tools/adb>、<https://opencode.ai/docs/console/go/>。

## 10. 许可

本项目采用 [MIT License](LICENSE)。
