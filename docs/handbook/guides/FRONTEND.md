# 前端实施与验收约定

启动工作台见[前端使用说明](../../../apps/web/README.md)。Web 检查和离线容器演示见[CI 工作流](../../../.github/workflows/check.yml)。接口设计见[系统架构](../design/02-architecture.md)，第一阶段需求可追溯到[M1.8 规格](../../../archive/phase1/docs/tasks/M1.md)。

- /articles列表与详情提供历史快照来源及明确规划引用；/工作台完成条件、聊天、报价、差异与确认；/plans只读已确认版本。
- 攻略引用只填消息，不自动发送；正式页复用卡片/身份恢复，首读失败后按持久plan_id重读。导航卸载撤销迟到请求写回。
- 复用现有组件、接口契约和请求处理；后端负责价格/证据/比较/保存校验，前端显示结果与操作。
- 每条消息生成client_message_id，网络重试保留原ID；用户新消息才生成新ID。
- SSE按已保存事件的序号展示，重连只补读；失败/取消/未知结果不能显示为成功。
- 金额从后端Decimal字符串格式化，不用浮点数重新计算报价或预算结论。
- 清楚显示模拟价格、快照版本、估算与未知；不把历史价格包装成当前可预订价格。
- 取消执行、确认保存、确认预订具有不同入口与状态；等待时防重复点击，同时由后端保证幂等。
- 表单验证、空数据、失效报价、版本冲突、网络失败都给出可执行的下一步。
- 用户文本/攻略/模型输出按文本渲染，不执行原始HTML；浏览器不接触供应商密钥。
- 使用语义控件、键盘可操作、可见焦点、明确字段标签；桌面与窄屏可使用。
- 验收包含类型/构建及真实浏览器完整操作，并覆盖至少一条失败恢复路径；静态截图不等于流程通过。

新增前端依赖先写[ADR](../adr/)，必要契约只定义一次；类型检查/构建命令实现后接入开发入口及CI。
验收证据统一放evidence，结果更新[质量记录](QUALITY_SCORE.md)，不新增逐页面人工批准。

视觉实现按 [design/07](../design/07-frontend-style.md) 与 [ADR-018](../adr/018-frontend-tailwind-shadcn.md)：

- `apps/web/src/app/tokens.css` 是颜色和四档字号唯一来源；Tailwind用于组件组成，globals.css保留共享布局。
- `components/ui` 只含按需Button、Popover和Loading；Radix负责弹层定位/关闭/焦点，原生select保留模型可用性。
- 前端改动运行 `typecheck`、`lint`、`test` 和 `build`，涉及布局时用 Chrome 核对宽、窄屏。容器构建将静态文件放入 standalone 输出，见[Web Dockerfile](../../../docker/web.Dockerfile)。
