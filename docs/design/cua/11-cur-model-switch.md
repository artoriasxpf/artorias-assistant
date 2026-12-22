# CUR 模型配置

CUR 读取一套模型连接配置。切换模型时将地址、模型 ID 和对应密钥一起替换，随后重启本地 Agent。

| 配置项 | Qwen 示例 | DeepSeek 示例 |
|---|---|---|
| `ARTORIAS_CUR_BASE_URL` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `https://api.deepseek.com` |
| `ARTORIAS_CUR_MODEL` | `qwen3.8-flash` | `deepseek-flash` |
| `ARTORIAS_CUR_API_KEY` | Qwen 端点的 API Key | DeepSeek 端点的 API Key |

三项均必填。CUR 使用 OpenAI 兼容的 Chat Completions 接口。直连 DeepSeek 官方端点且选用 `deepseek-flash` 时，CUR 会发送该端点的思考模式参数。其他端点使用通用请求格式。主 Agent 的模型仍由会话设置决定。启用媒体后，授权的截图发往当前 CUR 端点。
