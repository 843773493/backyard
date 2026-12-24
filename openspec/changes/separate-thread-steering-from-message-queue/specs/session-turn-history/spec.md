## MODIFIED Requirements

### Requirement: Turn 是默认分页边界

系统 SHALL 将真实任务根、实际在该 Turn 采用的独立非 root 引导输入、工具活动和模型最终状态组织为完整 Turn；内部消息和工具记录不得把 Turn 拆成独立的主时间线分页项。

默认分页完整性 SHALL 指真实 Turn envelope 与成员归属不被拆散，不代表一页必须交付该 Turn 的所有正文。过程内部的 activity_outline 和选中 Item 正文可以有界续读，响应明确所覆盖成员与未加载范围；不产生伪 Turn、不以详情片段替换整个 Turn，不影响主时间线分页坐标。

#### Scenario: 工具活动保持完整

- **WHEN** 一个 Turn 包含 assistant tool_call、多个 tool_result 和最终 assistant 响应
- **THEN** 任意历史方向的结果都不会拆分这个 Turn

#### Scenario: 大型 Turn 的内部详情分页
- **WHEN** 一个 Turn 的工具活动或中间文本超过详情单页预算
- **THEN** 主时间线仍展示同一个 Turn，内部轮廓与正文分片补读且保留既有成员，未加载内容不被当作已删除或完整交付

#### Scenario: 多条引导属于原 Turn

- **WHEN** 同一 Thread 接收多条引导，部分在当前 Turn 首次采用，部分仍待采用或最后由新 Turn 使用
- **THEN** 当前 Turn 只包含实际由它采用的独立输入，正文沿原有界窗口读取。另开轮的引导按实际新 Turn 归属显示，待采用或未采用的操作只按其权威回执展示。已结算旧输入保留原采用位置
