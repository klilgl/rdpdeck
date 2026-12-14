#ifndef RDPDECK_HOST_H
#define RDPDECK_HOST_H

/* RdpDeck 原生 RDP 宿主：把 FreeRDP 渲染进我们自己的子窗口，输入也由我们转发。
 * 这是纯 C 接口，Python 侧用 ctypes 调用。
 */

#include <windows.h>

#ifdef RDPDECK_HOST_EXPORTS
#define RDH_API __declspec(dllexport)
#else
#define RDH_API __declspec(dllimport)
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* 状态 */
enum
{
	RDH_IDLE = 0,
	RDH_CONNECTING = 1,
	RDH_CONNECTED = 2,
	RDH_FAILED = 3,
	RDH_STOPPED = 4,
};

typedef void (*rdh_log_fn)(int level, const char* message);

typedef struct
{
	HWND parent;
	int x, y, width, height;
	const char* host;
	int port;
	const char* user;
	const char* password;
	const char* domain;
	int desktop_width, desktop_height; /* 远端会话分辨率 */
	int color_depth;                   /* 16 / 24 / 32，0 = 默认 32 */
	int security;                      /* 0 = 自动, 1 = NLA, 2 = TLS, 3 = RDP */
	int use_gfx;                       /* 1 = 启用 RDPGFX（画面加速通道） */
	int use_avc;                       /* 1 = 启用 H.264/AVC（需 use_gfx） */
	int rdp_log;                       /* 1 = 把 FreeRDP 日志写到文件 */
} rdh_config;

/* 创建宿主：窗口建在调用线程（即 Tk 主线程），连接和事件循环在后台线程。 */
RDH_API void* rdh_create(const rdh_config* cfg);
/* 等待连接完成，返回 RDH_CONNECTED / RDH_FAILED 等 */
RDH_API int rdh_wait_connected(void* handle, int timeout_ms);
RDH_API int rdh_state(void* handle);
RDH_API const char* rdh_last_error(void* handle);
RDH_API void rdh_set_log(void* handle, rdh_log_fn fn);
/* 调整窗口位置（子窗口坐标相对于父窗口） */
RDH_API void rdh_resize(void* handle, int x, int y, int width, int height);
/* 焦点：让宿主窗口参与输入 */
RDH_API void rdh_focus(void* handle);
/* 主动断开并停止（可重复调用） */
RDH_API void rdh_disconnect(void* handle);
/* 销毁（内部会先 disconnect） */
RDH_API void rdh_destroy(void* handle);
/* 强制重绘 */
RDH_API void rdh_refresh(void* handle);
/* 会话统计：返回 0 表示成功，写入宽高与已收帧数 */
RDH_API int rdh_stats(void* handle, int* width, int* height, unsigned long long* frames);
/* 取子窗口句柄（显示/隐藏用） */
RDH_API HWND rdh_hwnd(void* handle);
/* 诊断计数：out 至少 5 个 int，依次为
 * [收到鼠标消息, 收到键盘消息, 已发鼠标, 已发键盘, SetFocus 次数] */
/* 鼠标接管模式 */
#define RDH_INPUT_CAPTURED 0        /* 接管：光标裁剪在窗口内，输入全部转发 */
#define RDH_INPUT_RELEASED_BLOCK 1  /* 释放：不转发输入（鼠标可从画面上经过） */
#define RDH_INPUT_RELEASED_PASS 2   /* 释放但仍可交互：鼠标落在窗口上时照常转发 */

/* 设置输入模式：接管时把光标限制在窗口内，释放时解除限制 */
RDH_API void rdh_set_input_mode(void* handle, int mode);
RDH_API int rdh_input_mode(void* handle);

/* 把光标移到画面中心（接管时用，避免光标停在画面外） */
RDH_API void rdh_warp_center(void* handle);

/* 诊断计数：out 至少 7 个 int，依次为
 * [收到鼠标消息, 收到键盘消息, 已发鼠标, 已发键盘, SetFocus, 绘制次数, 真实画面帧数] */
RDH_API void rdh_counters(void* handle, int* out);
/* 帧缓冲自检：out[0]=不同颜色数(上限256)，out[1]=非纯白像素百分比 */
RDH_API void rdh_frame_stats(void* handle, int* out);

#ifdef __cplusplus
}
#endif

#endif /* RDPDECK_HOST_H */