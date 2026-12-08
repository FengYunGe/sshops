# ADR-004：原生前端而非前端框架

## 状态
已采纳（2026-12-04）

## 背景
SSHops 是一个运维类 Web 平台，需要登录页、主布局、资产管理、终端工作区（xterm.js）、批量作业、定时任务、审计等页面。需要决定前端技术方案。

## 决策
使用 **原生 HTML + CSS + JavaScript ES2022**，仅允许引入 **xterm.js 三件套**（xterm、xterm-addon-fit、xterm-addon-web-links）作为 WebSocket 终端组件。

## 理由

### 原生前端的优势
1. **零构建**：不需要 Node.js、Webpack/Vite、Babel 等构建链。开发环境极简。
2. **零运行时框架依赖**：没有 React/Vue 的虚拟 DOM、响应式系统等运行时开销，页面加载更快。
3. **安全边界清晰**：前端代码直接可读，便于审计敏感逻辑（如权限控制、凭证处理）。
4. **与"运行时依赖 ≤ 10"的约束一致**：不需要引入 npm 生态的大量依赖。
5. **简单够用**：运维平台的交互模式相对固定（列表、表单、终端、日志），不复杂到必须用框架管理状态。

### 为什么不允许 xterm.js 通过 CDN
主控提示词明确要求 xterm.js 文件必须本地 vendor（放在 `app/static/js/vendor/`），禁止运行时 CDN。原因：
- 避免外部服务不可用时终端功能失效
- 供应链安全：控制加载的 JS 来源
- 离线部署支持

### 放弃前端框架的原因
1. **违反项目约束**：主控提示词明确禁止 React/Vue/Angular/jQuery/Bootstrap/Tailwind/Node.js 构建工具。
2. **过度工程**：对于运维控制台场景，框架的状态管理、组件体系等特性属于过度设计。
3. **构建复杂度**：引入 npm/pnpm + 构建链会显著增加项目复杂度，与"极简依赖"理念冲突。

## 后果
- 前端使用 **ES Modules**（`<script type="module">`）实现模块化。
- 样式使用原生 CSS，可使用 CSS 变量和现代选择器，禁止 CSS 框架。
- 页面通过 `fetch` API 调用后端 REST API。
- WebSocket 终端直接使用浏览器原生 `WebSocket` API，配合 xterm.js 渲染。
- 前端代码按功能模块组织（auth、assets、terminal、scheduler、audit 等），每个模块一个 JS 文件。
- 敏感操作（删除、批量执行、凭证修改）在前端有二次确认，但**后端必须独立校验权限**（前端隐藏按钮不等于授权）。

## xterm.js vendor 清单
| 文件 | 版本 | 来源 | 许可证 |
|------|------|------|--------|
| xterm.js | 5.3.0 | https://cdn.jsdelivr.net/npm/xterm@5.3.0/ | MIT |
| xterm-addon-fit.js | 0.8.0 | https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/ | MIT |
| xterm-addon-web-links.js | 0.9.0 | https://cdn.jsdelivr.net/npm/xterm-addon-web-links@0.9.0/ | MIT |

文件放在 `sshops/app/static/js/vendor/`，同时存放对应的 `.d.ts` 类型定义文件（如需要）。

## 不考虑的替代方案
- React / Vue / Angular / Svelte
- jQuery + Bootstrap
- Tailwind CSS
- Vite / Webpack / Rollup 构建链
- CDN 动态加载 xterm.js
