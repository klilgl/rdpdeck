# FreeRDP 补丁

随包分发的 `freerdp-client3.dll` 是基于 **FreeRDP 3.34.2** 加上本目录补丁构建的。
FreeRDP 采用 Apache-2.0 许可；按该许可要求，这里公开修改内容与获取方式。

## 补丁清单

| 文件 | 作用 |
|---|---|
| `freerdp-3.34.2-drdynvc-flush.patch` | 缓存"回调安装之前到达"的动态通道事件，并导出 `freerdp_drdynvc_flush_pending()` 供宿主补发 |

## 为什么需要它

服务端可能在激活阶段就创建动态通道（典型是 `rdpgfx`）。此时客户端还没安装
`OnChannelConnected`（那是在 `freerdp_channels_post_connect` 里做的），事件被直接丢弃，
于是 `gdi_graphics_pipeline_init()` 不会被调用 —— 表现就是**整屏白**。
补丁把这类事件排队到 `context->reserved[0]`（不改 ABI），并提供
`freerdp_drdynvc_flush_pending()` 让宿主在连接后补发。

## 应用与构建

```bash
# 1) 取 FreeRDP 3.34.2 源码
git clone --depth 1 --branch 3.34.2 https://github.com/FreeRDP/FreeRDP.git freerdp-3.34.2
cd freerdp-3.34.2

# 2) 打补丁
git apply -p1 /path/to/rdpdeck/patches/freerdp-3.34.2-drdynvc-flush.patch

# 3) 构建（示例参数，按需调整）
cmake -B build -G "Visual Studio 17 2022" -A x64 \
      -DCMAKE_INSTALL_PREFIX=../freerdp-out \
      -DBUILD_SHARED_LIBS=ON -DWITH_CLIENT=ON -DWITH_CHANNELS=ON
cmake --build build --config Release --target install
```

产物 `freerdp-out` 即可作为 `native/CMakeLists.txt` 的 `FREERDP_ROOT`。

## 不打补丁可以吗

**可以编译、也可以运行。** `native/src/host.cpp` 不再直接链接该符号，而是运行时用
`GetProcAddress` 从 `freerdp-client3.dll` 解析：

- 打了补丁 → 连接后补发事件，gfx/H.264 正常；
- 没打补丁 → 日志出现「FreeRDP 未打 drdynvc-flush 补丁…」，画面可能白屏（位图路径仍可用）。

也就是说，官方 FreeRDP 可以满足"能构建、能跑"，补丁只影响 gfx 画质路径。
