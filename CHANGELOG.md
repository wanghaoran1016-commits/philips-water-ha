## 0.2.0b10

- 按官方 Android 2.2.0 客户端可验证的会话协议，保存 refreshToken、userID 和登录 registrationId，明确 401 后自动续期。
- 同一失效会话的并发请求共用一次刷新；新 access/refresh 凭证一起交给 HA 保存，不删除原设备或重载 MQTT。
- 刷新临时失败退避 60 秒，明确刷新鉴权失败只触发一次重新认证；不保存密码/短信验证码，不自动重发设备命令。
- 区分 401 与 403；可选用水统计需经设备列表确认失效，错误退避 15 分钟，避免拖累正常 MQTT 状态。
- 重新认证保留已有设置，替换全部会话字段；修正版本诊断并增加无敏感信息的续期状态。
- 旧版已丢弃的刷新凭证无法恢复：升级后需在 HA 短信登录一次。用户于 2026-12-07 反馈实测已解决反复登录；该反馈不代表所有账号或永久免登录保证。

## 0.2.0b9

- 登录和重新认证支持重新发送短信（60秒间隔）、返回修改手机号/登录方式、取消登录。
- 无需填写验证码即可返回或重发，取消不会删除原设备。
- 服务端接受发送请求并不保证短信送达；失败时保留重试入口。

> 历史联调记录；当前功能和验证状态以 README.md 与 VALIDATION.md 为准。

## 0.2.0b8
- 整理三个主控件名称，保留稳定unique_id。
- 蜂鸣声归为HA配置项，默认桥接不包含。
- 净水TDS改名饮用水TDS，与官方App一致。
- 附只选三个控制实体的HomeKit桥接说明。

## 0.2.0b7
- 按实机反馈纠正75/85/100℃档位映射（205/203/204）。
- 对具有i2 Pro特征且缺少对应字段的设备禁用自来水TDS、AQP旧实体。
- 水量实机验证通过，累计用水和水质等级仍待适配。

## 0.2.0b6
- 基于用户确认点击顺序加入8个水温、7个水量档位。
- 限定档位编码，不发送出水或任意自定义数值。
- 沿用实际状态确认和超时处理。

## 0.2.0b5
- 新增有对照证据的制冷模式和蜂鸣声试验控制。
- 制冷组合原子发送、变化字段确认、整体状态检查、禁止并发和自动重发。
- 温度/水量映射未确认，保持原控制范围。

## 0.2.0b4
- 增加限时、限量、白名单控制变化采集按钮。
- 记录现有订阅中的 desired 快照和 reported 变化，不把快照当成原始指令。
- 拒绝异常 state 格式，保留现有控制范围。

## 0.2.0b3
- 补齐实机 PC5in1FilterLife 字段及相关诊断数值。
- 对制冰设备停用尚未验证的旧接口用水量显示。

## 0.2.0b2
- 增加四种实测制冷模式的只读显示，未知组合保持未知。
- 修复带数字的诊断字段被遗漏，扩展明确设备参数数值白名单。
- 保持制冷写入禁用。

# 0.2.0b1

- Correct custom component layout and per-device configuration.
- Password and SMS setup with explicit selection, reauthentication, v1 migration.
- Remove fixed model fallback control mappings; resolve 55°C from metadata.
- Preserve zero readings; missing state is unknown, stale/disconnected state unavailable.
- TLS WebSocket MQTT handshake/subscription/keepalive/ACKs/reconnection/cleanup.
- Wait for reported device state after settings commands, rather than treating socket send as success.
- Allowlisted diagnostics for protocol investigation; no arbitrary write service.
- Drop raw payload/credential logging and personal-looking upstream sample strings.
- MIT attribution, installation, rollback, i2 Pro investigation and publishing documentation.
- No ice-control or auto-dispense implementation. Pending real device and live cloud testing.

