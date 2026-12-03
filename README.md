# 食材价格核查

Windows 桌面工具，从送货单、销售单、出库单照片提取商品明细，按南通市发改委公示均价和园方规定核价，生成含“学生”和“教职工”两张分表的 Excel 统计表。

## 安装和使用

下载并运行 Windows x64 安装包 `InvoiceSetup.exe`，其中已包含本机中文 OCR 模型。安装后可从桌面或开始菜单打开“食材价格核查”。勾选主窗口右下角的“夜间模式”即可切换外观，取消勾选回到白天模式。程序会记住上次的选择。[下载最新版](https://github.com/ywyz/Invoice-recognition-and-conversion/releases/latest)

1. 在“票据核价”点击“本机识别照片”或“DeepSeek 识别照片”，也可以将一张或多张照片从资源管理器拖入窗口。首次拖入时选择默认识别方式，以后可在“规则与更新”中更改。程序会去除商品名里的半角和全角星号，保留规格中的乘号和星号。双击明细可以查看原图、修改识别值。
2. 点“获取本批公示”。程序按每个送货日查询前一个自然日发布的价格，在官方目录可核实中间日期没有发布记录时，继续查找此前最近一期。可在“发改委价格表”查看整期品种、规格、单位、平均价和原文链接。
3. 双击明细，选择规则和对应的公示品种。如需改选，点“手工选择其他公示品种”，按品名、规格或单位搜索当期公示，选中后点“采用所选品种”。面包、饼干等没有约定价的食品可选固定规则“票面金额100%”。通过“试算”查看结果，再点“确认这一行”。
4. 多行核对时，可按 Ctrl 或 Shift 选择部分明细，也可点“全选”。点“批量核对”，选择沿用各行规则或统一指定规则，预览后点“确认可核对行”。字段缺失、金额矛盾或公示品种有歧义的行会显示原因，可双击逐行处理。“批量删除”会显示所选行数，确认后从本批次移除。
5. 核对完所有票面明细后，点“导出统计表”，选择保存位置即可生成新的 `.xlsx` 文件。程序使用内置表头和格式，按用餐对象分表。依据不足且已人工确认的行显示“待核”。备注只显示手工填写的内容，点击已采用的公示均价可查看该期南通市发改委原文。

## 使用 DeepSeek 识别或复核

在“规则与更新”中点“设置 DeepSeek API Key”，或在首次使用时输入密钥。程序用 Windows 当前账户的数据保护功能（DPAPI）加密保存，重新打开后会自动读取。在设置框留空并确认可清除已保存的密钥。如设置了 `DEEPSEEK_API_KEY`，程序可在没有已保存密钥时读取该环境变量。云端识别使用 `deepseek-flash`，按 DeepSeek 账户的 API 用量计费。[官方图像理解接口](https://api-docs.deepseek.com/zh-cn/guides/vision/)

- **直接识别新照片。** 点击“DeepSeek 识别照片”，在文件对话框多选。确认张数后，程序将所选图片逐张发送到 DeepSeek，结果作为待核对草稿。识别过程中可停止后续照片。
- **对照已有明细。** 在明细列表中按 Ctrl 或 Shift 选中多行，点击“DeepSeek 复核所选照片”。选中同一张票的多行只发一次。软件并列显示票面字段的当前值和 AI 建议，您可以选择要采用的差异、新增遗漏的商品，或保留原有记录。已修改的行需重新核对。
- **处理失败。** 可根据提示单独重试失败的照片。遇到无效密钥、余额不足等账户错误时，软件停止后续请求，已成功识别的照片仍可继续核对。

## 从无影云电脑导入官方价格表

本机直连受限时，程序会尝试本机已安装的 Edge 或 Chrome。若仍提示 HTTP 403，可使用已能访问官网的无影云电脑。

1. 在云电脑打开[南通市发改委主副食品价格栏目](https://fgw.nantong.gov.cn/ntsfgw/zfspjg/zfspjg.html)，进入所需日期的《南通市区部分市场主副食品价格》文章，确认页面上能看到均价表。
2. 在文章页按 **Ctrl+S**，将保存类型选为“网页，仅 HTML”或“网页，全部”。用无影的文件传输功能将 `.html` 文件取回本机。保留文章的网址，部分浏览器另存的文件中没有原文地址。
3. 在应用的“发改委价格表”点“导入公示网页”，选择该文件。若提示缺少来源，粘贴该期文章的官方地址。输入送货日期，再点“用于该送货日”。遇周末或节假日，先在官网核对中间日期确实没有更新。

每期原始网页、来源网址与已核实的日期对应关系缓存在本机。网络错误会显示原因并保留待核状态。应用只读取公示表的“平均价”列。

## 核价口径

- 重量单价和数量统一折算为元/斤和斤，例如 64.60 元/公斤等于 32.30 元/斤。袋装牛奶按每 100 毫升上限折算单袋限价。
- 比例类的单价上限为“公示平均价 × 结算系数”。例如系数 0.63 表示按公示价的 63% 结算，即下浮 37%。单价上限保留计算精度，再与实际送货价比较。
- 每一行的超出金额按 `ROUND(MAX(送货价 − 单价上限, 0) × 供货量, 2)` 计算，最后汇总。低于上限的行贡献零元。依据不全的行保留空白超额和“待核”标记。
- 有约定价的商品选择“约定价”，录入该计价单位的约定价和依据。无约定价且按票面全额结算的商品选择“票面金额100%”，填写票面金额后，即使单价因取整与行金额有差异，也按人工核实的行金额结算。

## 更新与构建

应用启动时可检查 GitHub 稳定版，在“规则与更新”也可手动检查。新版安装包通过 [GitHub 加速器](https://github.ywyz.tech) 最多四路并行下载。安装前核对 GitHub 给出的文件大小、SHA-256、安装包产品版本和当前程序的 Windows 发布证书。用户确认后启动安装。

源代码运行和测试使用 Python 3.12 x64。在项目目录的 PowerShell 中运行：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m unittest discover -s tests -v
.\.venv\Scripts\python app.py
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
git push --atomic origin main $tag
gh release create $tag dist/InvoiceSetup.exe --verify-tag --draft --title $tag --notes-file release-notes.md
gh release view $tag --json assets
Get-FileHash dist/InvoiceSetup.exe -Algorithm SHA256
# 确认远端安装包摘要与本地一致后发布
gh release edit $tag --draft=false --latest
```
