### Changed

- **Unattended obs-srv vault writes stay inside registered folders**: a role's `looper_vault_write` on the obs-srv backend may land only in `knowledge_vault.generated_folders` (each inside a writable folder; empty by default, so nothing is sent until the operator registers one). A write outside that registry is refused and nothing is sent. An attended write, including confirmed memory, keeps the writable-folder rule. The files backend is unchanged (#2012).
