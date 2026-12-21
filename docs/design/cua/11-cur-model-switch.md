# CUR 视觉模型切换

保留原有 Qwen 的 ARTORIAS_CUR_BASE_URL、ARTORIAS_CUR_MODEL、ARTORIAS_CUR_API_KEY 三项。新增以下 .env 配置，重启本地 CUR 服务后创建新任务。

```dotenv
ARTORIAS_CUR_ENABLED=1
ARTORIAS_CUR_MEDIA_ENABLED=1
ARTORIAS_CUR_PROVIDER=deepseek
ARTORIAS_CUR_DEEPSEEK_API_KEY=替换为自己的密钥
```

DeepSeek 使用 https://api.deepseek.com 的 deepseek-flash，关闭思考模式。优先使用专用密钥，其次读取 DEEPSEEK_API_KEY。缺少两者时启动报错。不会自动跨服务商重试。启用媒体后，获授权的截图会发往当前服务商。

改为 ARTORIAS_CUR_PROVIDER=qwen 或移除该项即可恢复原配置。custom 同样读取原有三项。切换影响 CUR 整轮决策（图片、文本和动作），不改变主 Agent，也不改变纯视觉与混合模式的选择。切换前先结束正在执行的任务，切换后重新授权。
