---
name: channel-communication
description: 向当前 Thread 已绑定的 QQ、飞书及其它聊天通道发送进展、阻塞问题、结论或主动通知。
---

首次配置或检查授权时，先确认目标 Gateway 和平台，在插件详情的「通道」入口查看账号状态。设置变更先预览，按当前权限和用户显式配置的审批策略提交。需要本人扫码、输入秘密或授予权限时，说明原因和授权入口，结束当前调用并继续独立工作，不等待或轮询。取消时保留未授权状态，再次进入时核实实际进度。账号保存、连接、绑定聊天分别核对回执，配置引导期间不发送测试消息。

需要向已绑定聊天发送消息时，使用产品唯一工具 `send_channel_message`，通过 `invoke_extension_tool` 执行。
`tool_bindings` 关联产品工具；以下 schema 由其参数模型生成，并由定向测试核对一致性。

- 通道输入开始处理、取得重要进展、遇到阻塞及完成时主动发送，让用户及时看到状态。
- 工作台输入或已有任务也可按任务意图主动通知已绑定聊天；不要无条件外发每次工作台回答。
- `text` 是本次消息；`target` 从当前通道上下文复制完整聊天身份和 binding_revision。
- 省略 target 默认本次来源；无来源时仅一个绑定可默认，多个绑定必须显式选择。来源失效不能自动换聊天。
- 一次只发一个聊天；有语义先后顺序的消息串行，无依赖工具可以并行。普通 final 不会自动发送。
- 只发送面向用户的进展、问题和结论，不发送内部推理、秘密或原始工具日志。
- sent 表示平台接受，不表示用户已读；failed 是明确拒绝；partial 仅部分发送；unknown 无法确定。
- 不盲重试 unknown，不整段重发 partial，不循环发送失败报告。失败时在工作台保留具体问题。
- 不为结论预留次数，不套用统一回复时间窗口，不承诺固定秒数，不创建定时唤醒。

## 工具参数 schema

```json
{
  "tool_name": "send_channel_message",
  "arguments_schema": {
    "$defs": {
      "ChannelChatIdentity": {
        "additionalProperties": false,
        "properties": {
          "provider": {
            "$ref": "#/$defs/ChannelProviderIdentity"
          },
          "account_id": {
            "minLength": 1,
            "title": "Account Id",
            "type": "string"
          },
          "tenant_id": {
            "anyOf": [
              {
                "minLength": 1,
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "default": null,
            "title": "Tenant Id"
          },
          "conversation_kind": {
            "enum": [
              "direct",
              "group"
            ],
            "title": "Conversation Kind",
            "type": "string"
          },
          "conversation_id": {
            "minLength": 1,
            "title": "Conversation Id",
            "type": "string"
          },
          "topic_id": {
            "anyOf": [
              {
                "minLength": 1,
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "default": null,
            "title": "Topic Id"
          }
        },
        "required": [
          "provider",
          "account_id",
          "conversation_kind",
          "conversation_id"
        ],
        "title": "ChannelChatIdentity",
        "type": "object"
      },
      "ChannelProviderIdentity": {
        "additionalProperties": false,
        "properties": {
          "package_id": {
            "minLength": 1,
            "title": "Package Id",
            "type": "string"
          },
          "package_version": {
            "title": "Package Version",
            "type": "string"
          },
          "plugin_id": {
            "minLength": 1,
            "title": "Plugin Id",
            "type": "string"
          },
          "provider_id": {
            "minLength": 1,
            "title": "Provider Id",
            "type": "string"
          }
        },
        "required": [
          "package_id",
          "package_version",
          "plugin_id",
          "provider_id"
        ],
        "title": "ChannelProviderIdentity",
        "type": "object"
      },
      "ChannelReplyTarget": {
        "additionalProperties": false,
        "properties": {
          "chat": {
            "$ref": "#/$defs/ChannelChatIdentity"
          },
          "binding_revision": {
            "minimum": 1,
            "title": "Binding Revision",
            "type": "integer"
          }
        },
        "required": [
          "chat",
          "binding_revision"
        ],
        "title": "ChannelReplyTarget",
        "type": "object"
      }
    },
    "additionalProperties": false,
    "properties": {
      "text": {
        "description": "本次发送的进展、问题或结论。",
        "minLength": 1,
        "title": "Text",
        "type": "string"
      },
      "target": {
        "anyOf": [
          {
            "$ref": "#/$defs/ChannelReplyTarget"
          },
          {
            "type": "null"
          }
        ],
        "default": null,
        "description": "从当前通道上下文复制完整 chat 与 binding_revision；多绑定且无来源时必须选择。"
      }
    },
    "required": [
      "text"
    ],
    "title": "SendChannelMessageInput",
    "type": "object"
  }
}
```
