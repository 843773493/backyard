## ADDED Requirements

### Requirement: Thread 大纲按页读取用户预览

Workbench 的 Thread 大纲 SHALL 沿原 Thread 历史 owner 以 `user_preview` 首读最近 20 轮，显式选择加载更早轮次时才按原游标续读。预览和接受仍走当前编辑器组的原 Thread 阅读定位。

#### Scenario: 打开大纲并加载更早轮次
- **WHEN** 用户打开 Thread 大纲后选择加载更早轮次
- **THEN** 开始时和每次续读只读取一页用户预览，保持当前编辑器组和大纲位置，确认跳转时才读取目标对应的历史窗口
