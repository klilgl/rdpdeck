# 贡献指南

感谢有意改进 RdpDeck！

## 开发环境搭建

1. Windows 10/11 x64 + 管理员权限
2. Python 3.12+（建议 3.14）
3. 第三方运行时：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/fetch-deps.ps1`
4. 构建原生宿主：CMake + MSVC + FreeRDP 开发库（见 `native/CMakeLists.txt`）
5. 安装 RDPWrap（匹配本机 termsrv 的 ini）+ Interception
6. 源码运行：`python entry.py`

> 建议在**虚拟机/测试机**上验证会话生命周期相关改动——错误的注销/重连时序可能把
> 服务端推进"只能重启"的状态（见 `docs/wedge-analysis.md`）。

## 代码约定

- Python：标准库优先；Win32 调用集中在 `rdpdeck/win32.py`，**ctypes 签名在导入时声明**。
- 涉及服务端会话操作的改动，务必考虑**生命周期串行**（不要并发新建/拆除会话）。
- 注释/文档可用中文或英文；保持与所在文件一致。
- **不要提交**：密码、SID、用户名、机器特定路径、第三方二进制、微软二进制、
  `config.json`、`backups/`、构建产物（见 `.gitignore`）。

## 提交 PR

1. Fork + 新建分支
2. 改动聚焦单一问题；附复现/验证说明
3. 涉及会话/图形路径：说明在何种环境（GPU/驱动/Windows build）验证过
4. 更新相关文档（README / docs）
5. 提交 PR，描述动机与测试

## 报告 bug

请附：Windows build、GPU 型号 + 驱动版本、RDPWrap ini 版本、复现步骤、
相关事件日志（**抹掉 SID/用户名/密码**）。图形/会话类问题尤其需要 GPU 与驱动信息。

## 安全

发现安全问题请私下联系维护者，不要公开 issue 暴露细节。
