# EMS 配套 APP 静态原型

## 本地预览

直接在文件管理器中打开 `mobile/index.html`，或使用浏览器访问 `file:///.../mobile/index.html`。无需 Node.js、安装步骤、网络或构建过程。首页底部的「事件」「设备」「照护」链接分别进入 `events.html`、`devices.html`、`care.html`；各页面底栏可返回任一页面。

## 页面文件

- `index.html`：家属监护首页与状态概览
- `events.html`：事件记录列表
- `devices.html`：设备状态及只读设置摘要
- `care.html`：照护计划与协同预览
- `styles.css`：共享移动优先响应式样式

沿用仓库内 `../assets/ems-logo.png`。环境占位插画用本地 CSS 绘制，意在明确表示「非实时」视觉占位；之后可替换为正式、获准使用的本地视觉资源。

## 范围

纯 HTML/CSS 静态展示，无 JavaScript、业务交互、外部资源、真实数据、后端、账户、推送、摄像头流或设备控制。页面姓名、时间、状态和记录为虚构示例；照护计划、家属协同、自检只做界面预览。宿主当前没有标记为「生图」的模型，因此没有生成或冒充 AI 图片。
