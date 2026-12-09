# 食材价格核查

Windows 桌面工具，从送货单、销售单、出库单照片提取商品明细，按南通市发改委公示均价和园方规定核价，生成含“学生”和“教职工”两张分表的 Excel 统计表。

## 安装和使用

下载并运行 Windows x64 安装包 `InvoiceSetup.exe`，其中已包含本机中文 OCR 模型。安装后可从桌面或开始菜单打开“食材价格核查”。勾选主窗口右下角的“夜间模式”即可切换外观，取消勾选回到白天模式。程序会记住上次的选择。[下载最新版](https://github.com/ywyz/Invoice-recognition-and-conversion/releases/latest)

1. 在“票据核价”点击“本机识别照片”或“DeepSeek 识别照片”，也可以将一张或多张照片从资源管理器拖入窗口。首次拖入时选择默认识别方式，以后可在“规则与更新”中更改。识别会去除商品名里的半角和全角星号，保留规格中的乘号和星号。
2. **在列表直接改明细。** 双击品名、数量、单位、送货单价、票面金额、核价规则或备注等单元格，修改后按 Enter 或点“保存”，按 Esc 可取消。送货日期、供应商、分表和单号属于整张票，修改后会同步到同票各行。列表随即更新核价上限、超出金额和达标结果，缺少依据时显示待核原因。
3. **获取或填写市场价。** 选中一行点“获取当前行市价”，整批取价点“获取本批公示”。送货日优先采用前一自然日的发改委公示，遇已核实的停发日沿用此前最近一期。本机有缓存时可离线核价。红富士苹果等当期已公示的水果采用公示均价。有多个候选规格时，点右侧“核对”选择。冬枣等当期未公示的水果，可双击“市场价”录入大润发优鲜报价和单位。
4. **查看原图或人工核对。** 点该行右侧“核对”，可对照原图、修改票面字段，点“手工选择其他公示品种”搜索当期价格，最后点“确认这一行”。可用 Ctrl、Shift 或“全选”选中多行，再点“批量核对”，预览后点“确认可核对行”。“批量删除”会提示确认所选行数。
5. **按园方原表导出。** 点“导出统计表”，选择保存位置即可。程序内置空白的《食材价格下浮统计表》，保留“学生”和“教职工”两张分表的原有标题、计价说明和从“序号”到“备注”的 14 栏。每张分表按实际行数设置打印区域，一页宽可印全 14 栏。用餐对象缺失的明细进入“待分表”。
6. **查看导出明细。** 核对完成、仅自动核价和资料不足的行都可以导出。将鼠标停在品名单元格上，可在批注中查看核对状态、待核原因和票面金额。待核行的超出金额留空，“备注”保留手工填写的内容。点击有链接的市场价可查看当期发改委原文。

## 本机 OCR 显卡加速

点击“本机识别照片”时，程序会尝试用 DirectML 加载中文 OCR 模型。同一个 Windows x64 安装包可在支持 DirectX 12 的 Intel 核芯显卡、NVIDIA 和 AMD 显卡上使用，无需另装 CUDA。首次识别要加载模型，同一次打开程序时，后续照片会复用这些模型。显卡或驱动无法执行推理时，程序会自动切换到 CPU 继续识别。完成后，窗口底部的状态栏会显示“DirectML 加速”或“CPU”。[DirectML 硬件要求](https://onnxruntime.ai/docs/execution-providers/DirectML-ExecutionProvider.html#requirements)

## 使用 DeepSeek 识别或复核

在“规则与更新”中点“设置 DeepSeek API Key”，或在首次使用时输入密钥。程序用 Windows 当前账户的数据保护功能（DPAPI）加密保存，重新打开后会自动读取。在设置框留空并确认可清除已保存的密钥。如设置了 `DEEPSEEK_API_KEY`，程序可在没有已保存密钥时读取该环境变量。云端识别使用 `deepseek-flash`，按 DeepSeek 账户的 API 用量计费。[官方图像理解接口](https://api-docs.deepseek.com/zh-cn/guides/vision/)

- **直接识别新照片。** 点击“DeepSeek 识别照片”，在文件对话框多选。确认张数后，程序将所选图片逐张发送到 DeepSeek，结果作为待核对草稿。识别过程中可停止后续照片。
- **对照已有明细。** 在明细列表中按 Ctrl 或 Shift 选中多行，点击“DeepSeek 复核所选照片”。选中同一张票的多行只发一次。软件并列显示票面字段的当前值和 AI 建议，您可以选择要采用的差异、新增遗漏的商品，或保留原有记录。已修改的行需重新核对。
- **处理失败。** 可根据提示单独重试失败的照片。遇到无效密钥、余额不足等账户错误时，软件停止后续请求，已成功识别的照片仍可继续核对。

## 自动同步官方价格表

在“发改委价格表”选择送货日期，点击“获取官方价格”。在票据明细中点击“获取当前行市价”或“获取本批公示”也会自动同步。Windows 电脑只需能访问 `https://aliyun.ywyz.tech`，无需安装 Edge 或 Chrome，也无需导入缓存包。

服务器每天按北京时间 08:15、12:15、16:15 和 20:15 从南通市发改委官网读取栏目和原文。客户端核对公示日期、官方原文地址和 SHA-256，再读取“商品、规格/等级、计量单位、平均价”。点击价格表的原文链接可以回到官网核对。[发改委官方栏目](https://fgw.nantong.gov.cn/ntsfgw/zfspjg/zfspjg.html) · [同步记录示例](https://aliyun.ywyz.tech/invoice-prices/v1/days/2026-12-09.json)

取价使用送货日前一天的公示。比如 2026-12-07 送货，目标日期为 12-06，官网在 12-04 和 12-07 的公示之间没有新一期，因此采用 12-04 的均价。若服务尚未收录所需日期，程序会尝试直连发改委官网。仍无法核实的日期保留待核。

已同步的公示会保存在本机，断网时也可使用。距上次成功同步已满 24 小时，再次取价时会向服务器复核，以接收迟发或修订的公示。

### 服务器维护

采集程序 `price_collector.py` 和 `prices.py` 部署在 `/opt/invoice-prices/`，使用 Python 3 和 Beautiful Soup 4。systemd 定时器以专用账户运行采集服务，Caddy 通过 `/invoice-prices/v1/` 提供 `/var/lib/invoice-prices/v1/` 下的日期记录和按 SHA-256 保存的原文。服务只从公开官网取价。已归档的数据会保留，早于归档范围的日期取决于官网当时可读取的目录。[定时器](deploy/invoice-prices.timer) · [采集服务](deploy/invoice-prices.service) · [HTTPS 路由](deploy/invoice-prices.caddy)

```sh
systemctl list-timers invoice-prices.timer
journalctl -u invoice-prices.service -n 30 --no-pager
sudo systemctl start invoice-prices.service
```

## 离线备份和导入

### 一次缓存多个送货日

1. 在能访问同步服务的电脑上，打开“发改委价格表”中的“离线公示缓存”，填写送货起日和止日，点击“按日期预取”。程序逐日显示采用的公示日期和结果，已缓存的日期可直接离线核价。部分日期失败时，可单独重试失败日期。
2. 点“导出缓存包”保存 ZIP。包中含本机已缓存的全部官方原始网页、原文网址和已核实的日期对应关系。将 ZIP 传到测试电脑，在同一窗口点击“导入缓存包”。导入时会校验内容；同日官方数据冲突会提示核查。
3. 在测试电脑选择送货日即可核价。例如 2026-12-03 的送货优先采用 2026-12-02 的公示。若其他行有公示而某一行没有，先核对该行的完整年份。点“手工选择其他公示品种”可按原图纠正送货日期，再选择品种。改动在“确认这一行”后保存。

### 导入单期网页

需要补录一份未收录的历史公示时，可以导入已保存的官方网页。

1. 在云电脑打开[南通市发改委主副食品价格栏目](https://fgw.nantong.gov.cn/ntsfgw/zfspjg/zfspjg.html)，进入所需日期的《南通市区部分市场主副食品价格》文章，确认页面上能看到均价表。
2. 在文章页按 **Ctrl+S**，将保存类型选为“网页，仅 HTML”或“网页，全部”。用无影的文件传输功能将 `.html` 文件取回本机。保留文章的网址，部分浏览器另存的文件中没有原文地址。
3. 在应用的“发改委价格表”点“导入公示网页”，选择该文件。若提示缺少来源，粘贴该期文章的官方地址。输入送货日期，再点“用于该送货日”。遇周末或节假日，先在官网核对中间日期确实没有更新。

每期原始网页、来源网址与已核实的日期对应关系缓存在本机。网络错误会显示原因并保留待核状态。应用只读取公示表的“平均价”列。

## 核价口径

- 重量单价和数量统一折算为元/斤和斤，例如 64.60 元/公斤等于 32.30 元/斤。单件奶的容量可写在规格或品名中。例如“一鸣鲜牛奶200ml/瓶”使用月日源牛奶默认规则，每 100 毫升 1.09 元，单瓶上限 2.18 元。容量缺失或冲突时，请对照原图补全规格。
- 润思达、福汇供应的水果先查该送货日对应的南通市发改委公示，同时比对品名和规格。例如 2026-12-02 的送货采用 12 月 1 日公示，其中“苹果”的规格写作“红富士一级，直径75-80mm”，均价为 7.96 元/500 克。若当期没有同品种，再填写大润发优鲜同品种、同规格的报价。缺少整期公示或公示已列品种但未给出均价时，保留待核。两种来源都按供应商设置的系数核价，Excel 在市场价单元格保留官方原文链接或手工报价批注。
- 比例类的单价上限为“公示平均价 × 结算系数”。例如系数 0.63 表示按公示价的 63% 结算，即下浮 37%。单价上限保留计算精度，再与实际送货价比较。
- 每一行的超出金额按 `ROUND(MAX(送货价 − 单价上限, 0) × 供货量, 2)` 计算，最后汇总。低于上限的行贡献零元。依据不全的行保留空白超额和“待核”标记。
- 茭白默认按蔬菜规则，已识别的虾仁、巴沙鱼和牛奶等使用各自规则。面包、饼干等未匹配到专门规则的食品默认按“票面金额100%”结算，直接采用已录入的票面行金额。有另行约定的商品可选择“约定价”，填写约定单价和依据。

## 版权与使用说明

Copyright © 2026 ywyz。保留所有权利。

本声明适用于《食材价格核查》的原创程序和文档。随软件分发的第三方组件及 OCR 模型遵循各自的许可条款。

本软件用于辅助整理送货票据、核对食材价格和生成统计表。照片识别可能看错小数点或计量单位，自动匹配也可能选中不同规格的商品。办理验收、报销或结算前，请对照原始票据、对应日期的价格依据和供货合同，复核品名、规格、数量、单价及金额。

软件生成的核价结果仅供复核参考。因使用者录入错误、采用不适用的价格或规则而产生的结算差异，应按原始凭证及合同约定重新核算。各方依法承担相应责任。

在“规则与更新”中打开“关于食材价格核查”，可查看当前版本、发布者、版权说明和免责条款。右键单击主程序 `InvoiceAudit.exe` 或安装包 `InvoiceSetup.exe`，在“属性 → 详细信息”中可核对版权。两者的公司名称均为 `ywyz`。v1.6.0 沿用 v1.5.2 的代码签名证书，“数字签名”页显示证书持有人“岳炜”。

## 更新与构建

在“规则与更新”中点击“查看更新说明”，可按版本浏览发布记录。点击“检查更新”可手动检查 GitHub 稳定版，也可勾选“启动时检查更新”。发现新版时，点击“查看本版更新说明”可先了解改动，再选择“下载更新”或“取消”。[查看各版更新说明](https://github.com/ywyz/Invoice-recognition-and-conversion/releases)

从 v1.5.2 起，手动检查和启动时检查都会先连接 GitHub。连接失败、超时或遇到限流时，程序自动通过 `github.ywyz.tech` 再查一次。若两条线路均无法连接，点击“检查更新”可查看各自的失败原因。

如果 v1.5.1 或更早版本因无法连接 GitHub 而查不到新版，请先手动下载并运行 v1.6.0 安装包。升级后即可使用自动回退。[官方下载](https://github.com/ywyz/Invoice-recognition-and-conversion/releases/download/v1.6.0/InvoiceSetup.exe) · [加速下载](https://github.ywyz.tech/https://github.com/ywyz/Invoice-recognition-and-conversion/releases/download/v1.6.0/InvoiceSetup.exe)

新版安装包通过 [GitHub 加速器](https://github.ywyz.tech) 最多四路并行下载。安装前请先导出需要保留的票据结果。程序核对 GitHub 给出的文件大小、SHA-256、安装包产品版本和当前程序的 Windows 发布证书，用户确认后启动安装。

源代码运行和测试使用 Python 3.12 x64。在新的 Windows 虚拟环境中先安装 DirectML 及其他依赖，再单独安装 OCR 前端。前端默认会拉取另一个同名模块的 CPU 运行库，因此第二步需要 `--no-deps`。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m pip install --no-deps rapidocr-onnxruntime==1.4.4
.\.venv\Scripts\python -m unittest discover -s tests -v
.\.venv\Scripts\python app.py
```

从旧版开发环境升级时，可新建虚拟环境，或先在原虚拟环境执行 `python -m pip uninstall -y onnxruntime onnxruntime-gpu onnxruntime-directml`，再执行上述两步安装。RapidOCR 的依赖声明使用 CPU 软件包名，所以 `pip check` 可能报告缺少 `onnxruntime`。可用以下命令检查实际加载的运行库，结果应包含 `DmlExecutionProvider` 和 `CPUExecutionProvider`。

```powershell
.\.venv\Scripts\python -c "import onnxruntime as ort; print(ort.get_available_providers())"
```

发布机器还需安装 Windows SDK SignTool、Inno Setup 6，并能访问当前用户证书库中的代码签名私钥。设置 `INVOICE_SIGNER_THUMBPRINT` 后运行：

```powershell
.\.venv\Scripts\python -m pip install -r requirements-build.txt
.\packaging\build.ps1
```

构建脚本使用 SHA-256 Authenticode 和 RFC 3161 时间戳签署应用主程序。Inno Setup 在编译阶段签署安装包、安装向导使用的临时程序与卸载程序，脚本验签后输出 `dist\InvoiceSetup.exe`。GitHub 稳定版使用与 `version.py` 一致的 `vX.Y.Z` 标签，每版附带同名安装包。

后续发布可从该仓库的新克隆开始。版本修改和测试结果提交后，使用有发布权限的账户推送标签和已签名的安装包。以下示例从 `version.py` 读取版本号，发布说明保存为本机的 `release-notes.md`。

```powershell
$tag = "v" + (.\.venv\Scripts\python -c "from version import VERSION; print(VERSION)")
git tag -a $tag -m $tag
git push --atomic origin HEAD $tag
gh release create $tag dist/InvoiceSetup.exe --verify-tag --draft --title $tag --notes-file release-notes.md
gh release view $tag --json assets
Get-FileHash dist/InvoiceSetup.exe -Algorithm SHA256
# 确认远端安装包摘要与本地一致后发布
gh release edit $tag --draft=false --latest
```
