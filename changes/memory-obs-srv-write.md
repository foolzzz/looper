### Changed

- **Unattended obs-srv vault writes stay inside registered folders**: a role's `looper_vault_write` on the obs-srv backend may land only in `knowledge_vault.generated_folders` (each inside a writable folder; empty by default, so nothing is sent until the operator registers one). A write outside that registry is refused and nothing is sent. An attended write, including confirmed memory, keeps the writable-folder rule. The files backend is unchanged (#2012).
- **中文。** `memory_write.enabled` 默认关闭；操作者通过 `memory.settings_put` 将 `enabled` 设为 `true` 并确认后才打开；关闭期间写入循环直接返回，不检查文件系统、不运行 git、不向 obs-srv 发请求，也不推进候选状态。
