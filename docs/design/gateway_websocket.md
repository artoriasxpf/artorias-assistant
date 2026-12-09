# Gateway WebSocket 传输

## 当前链路

Device Agent 通过 HTTP 领取命令、上报能力、提交回执。空闲时也每 500 ms 请求一次。Gateway 的同步 RPC 每 100 ms 查询一次回执。运行中的 Cloud Agent 通常走另一条持久路径。Runtime 写共享邮箱，挂起工作单元，收到回执后由可接管的调度器续跑。这条路径已经可以跨 Runtime 副本恢复。

## 传输设计

```mermaid
flowchart LR
    R[Runtime 及 Workspace 代理] -->|请求 WebSocket| G[Gateway]
    R -->|可恢复执行写入共享邮箱| M[(持久邮箱)]
    G <-->|提交、领取、确认| M
    G <-->|命令推送、回执确认、心跳| D[Device Agent]
    M -->|已持久化的回执| R
```

- Device Agent 主动拨号到 `/devices/{location}/ws`，连接时使用该位置的设备 Bearer token。客户端以 hello 上报现有能力和以 heartbeat 更新在线状态。Gateway 推送带请求 ID 和截止时间的命令。设备先持久化回执，再发送 receipt。Gateway 落库后返回 ack；重连时设备重发未确认的回执。
- Runtime 的非挂起 RPC 通过 `/routes/{location}/ws` 复用异步连接，使用请求 ID 匹配并发响应。同步文件入口可以使用短生命周期的同协议连接。网关收到命令后先写邮箱，再等待推送结果。读取能力的短 HTTP 请求继续可用。
- 挂起式调用继续使用共享数据库、确定性的请求 ID 和 checkpoint。WebSocket 的收发进程不能成为执行事实的唯一来源。Gateway 收到进程内入队会立即唤醒设备发送器；其他 Runtime 进程写入的邮箱命令由有界的数据库核对发现。调度器仍从共享回执恢复任务。浏览器的事件流和 API 到 Runtime 的 HTTP 接口属于独立链路。
- 命令领取保留原投递租期，Gateway 或设备重连后可重新投递。设备回执日志按请求 ID 去重。连接断开仅表示通信中断，操作结果应使用同一请求 ID 或 execution_id 查询。运行任务的等待可与取消并存。
- 先上线 Gateway，再升级 Device 与 Runtime。Gateway 保留原 HTTP 路由供旧设备及回滚使用。远端使用 WSS；反向代理需转发 Upgrade 并允许足够长的空闲时间。All-in-One 继续使用进程内装配。

## 运行约束与回滚

| 配置 | 默认行为 | 回滚值 |
| --- | --- | --- |
| Device 的 `gateway_url` 与 `transport` | 从现有 HTTPS URL 推导 WSS。回环地址允许 WS | 在设备 JSON 中设置 `"transport": "http"` |
| Runtime 的 Runner 路由 | URL 含 `/routes/` 的 Gateway 路由使用 WebSocket；直接 Runner URL 沿用原 HTTP 接口 | 在对应 Runner 条目中设置 `"transport": "http"` |
| 服务端反向代理 | 转发两条 WS 路径，保留 Authorization，打开协议升级 | 原 HTTP 路由在 Gateway 上继续提供 |

连接使用请求 ID 与持久邮箱关联。单个 Runtime Socket 最多同时处理 32 个 RPC。设备每 5 秒发送业务心跳并上报最近在线时间。部署入口允许 64 MiB WebSocket 消息，以覆盖现有二进制文件 Base64 编码后的体积。连接或响应超时不能证明命令没有产生副作用。上线仍需保证同一位置只有一个设备进程，多个 Runtime 通过共享邮箱和现有租约协调。

跨进程的邮箱核对仍按秒运行，调度器也继续核对已落库回执。这些是网关与调度器内部的数据库操作。升级后的设备空闲时只在常驻连接上发送心跳。运行期浏览器继续读取 SSE 事件流。
