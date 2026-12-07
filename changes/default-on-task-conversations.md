### Changed

- **Default behaviour changes:** Task conversations and the Work page are enabled after installation or upgrade when `tasks.conversations.enabled` has never been set. Existing explicit off settings stay off. To turn off both task conversations and the Work page, submit `{"enabled": false}` to the operator-only `task_conversations.update` operation and confirm the change. [#2040](https://github.com/foolzzz/looper/pull/2040)
- **默认行为变更：** 安装或升级后，未设置 `tasks.conversations.enabled` 的实例默认开启任务会话和工作台。已显式关闭的实例继续关闭。要同时关闭任务会话和工作台，请通过仅限操作者的 `task_conversations.update` 提交 `{"enabled": false}` 并确认变更。 [#2040](https://github.com/foolzzz/looper/pull/2040)
