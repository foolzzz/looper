### Added

- The container image preinstalls pinned Codex, DSH (with Node.js), and Grok, and keeps their licence and notice files. Claude Code and agy are not included in this image. On first start, the container downloads them from their official sources into a persistent volume; each tool is subject to its own license terms, which the operator running the container accepts. Set LOOPER_INSTALL_CLAUDE_CODE=0 or LOOPER_INSTALL_AGY=0 to skip either download.
- 本镜像不包含 Claude Code 和 agy。容器首次启动时从各自的官方渠道下载到持久卷；这两个工具受各自许可条款约束，由运行容器的操作者接受。设置 LOOPER_INSTALL_CLAUDE_CODE=0 或 LOOPER_INSTALL_AGY=0 可分别跳过下载。
- Compose stores those two CLIs on the named `agent-clis` volume. The first-start health check waits up to 300 seconds. A disabled, offline, or failed download does not stop Looper; that runtime stays unavailable, and the reason is shown in the container log, `looper doctor`, and Settings → Agent Profiles.
