# 食材价格核查

Windows 桌面工具，从送货单、销售单、出库单照片提取商品明细，按南通市发改委公示均价和园方规定核价，再写入现有 Excel 统计表的学生、教职工分表。

## 安装和使用

从 [GitHub Releases](https://github.com/ywyz/Invoice-recognition-and-conversion/releases/latest) 下载并运行 `InvoiceSetup.exe`。安装包适用于 Windows x64，已包含本地中文 OCR 模型。安装后从开始菜单打开“食材价格核查”。

1. 在“票据核价”点击“本机识别照片”或“DeepSeek 识别照片”，可一次选择多张。软件逐张提取送货日期、供应商、用餐对象、品名、规格、数量、单价和金额。双击明细可以查看原图、修改识别值。
2. 点“获取本批公示”。程序按每个送货日查询前一个自然日发布的价格，在官方目录可核实中间日期没有发布记录时，继续查找此前最近一期。可在“发改委价格表”查看整期品种、规格、单位、平均价和原文链接。
3. 在“规则与更新”核对园方采用的系数或固定上限。双击票据明细，选择规则和对应的公示品种，点“试算”或“确认这一行”。袋装奶按规格折算，约定价商品须录入适用于该计价单位的约定价和依据。票面参考价只用于推荐候选品种。
4. 所有票面明细核对完成后，点“导出统计表副本”，选择现有 `.xlsx` 和输出文件名。程序按“学生”“教职工”分表写入，对照旧记录查重。每项差异可单独勾选是否更正，原表保留。缺少公示或依据的行在副本中显示“待核”。

## 使用 DeepSeek 识别或复核

在“规则与更新”中选择“设置 DeepSeek API Key”，输入自己的 DeepSeek 开放平台密钥，也可在首次使用时输入。手动输入的密钥只保存在本次运行的内存中。需要每次启动自动读取时，可在 Windows 设置用户环境变量 `DEEPSEEK_API_KEY` 并重新打开应用。云端识别使用 `deepseek-flash`，按 DeepSeek 账户的 API 用量计费。[官方图像理解接口](https://api-docs.deepseek.com/zh-cn/guides/vision/)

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
- 本机识别无需云端密钥。也可选择“百度重识别当前照片”，所需凭据可在当次输入，或从环境变量 `BAIDU_OCR_API_KEY`、`BAIDU_OCR_SECRET_KEY` 读取。服务费按所用账户计。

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
