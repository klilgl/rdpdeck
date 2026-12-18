/* RdpDeck 原生 RDP 宿主实现。
 *
 * 设计要点：
 *  - 子窗口由本模块在调用线程（Tk 主线程）创建，天然是父窗口的子窗口，
 *    不需要跨进程 SetParent，也不依赖窗口是否处于前台。
 *  - FreeRDP 的连接与事件循环跑在后台线程；渲染结果拷进后台缓冲，
 *    窗口线程只在 WM_PAINT 里把缓冲贴上去（双缓冲，避免撕裂）。
 *  - 鼠标/键盘由窗口过程直接转发给 freerdp_input_send_*，走正常 RDP 协议，
 *    因此输入不依赖窗口焦点归属。
 */

#include "host.h"

#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <windowsx.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include <freerdp/freerdp.h>
#include <freerdp/client.h>
#include <winpr/collections.h>
#include <winpr/wlog.h>
#include <freerdp/gdi/gdi.h>
#include <freerdp/gdi/gfx.h>
#include <freerdp/channels/channels.h>
#include <freerdp/channels/drdynvc.h>
#include <freerdp/channels/rdpgfx.h>
#include <freerdp/client/drdynvc.h>

/* 可选补丁：补发早到的动态通道事件。
 *
 * 这是对 FreeRDP 的一个小补丁（见 patches/freerdp-*-drdynvc-flush.patch），
 * 因为上游没有这个接口。为了让**官方 FreeRDP** 也能编译、也能运行，这里不直接
 * 链接该符号，而是运行时从 freerdp-client3.dll 解析：没打补丁就只有白屏风险，
 * 不会链接失败。 */
typedef UINT (*rdh_flush_pending_fn)(DrdynvcClientContext*);

static rdh_flush_pending_fn rdh_resolve_flush_pending(void)
{
	static rdh_flush_pending_fn cached = NULL;
	static LONG tried = 0;
	if (InterlockedCompareExchange(&tried, 1, 0) == 0)
	{
		HMODULE module = GetModuleHandleW(L"freerdp-client3.dll");
		if (module)
			cached = (rdh_flush_pending_fn)(void*)GetProcAddress(
			    module, "freerdp_drdynvc_flush_pending");
	}
	return cached;
}


#include <freerdp/input.h>
#include <freerdp/scancode.h>
#include <freerdp/settings.h>
#include <freerdp/codec/color.h>

#define WM_RDH_REFRESH (WM_APP + 17)
#define RDH_CLASS L"RdpDeckHostWindow"

typedef struct rdh_host rdh_host;

struct rdh_host
{
	HWND hwnd;
	freerdp* inst;
	rdpContext* ctx;
	rdpGdi* gdi;

	HANDLE thread;
	HANDLE input_event;   /* 主线程送输入后置位，立刻唤醒 RDP 线程发出去 */
	volatile LONG state;
	volatile LONG stop;
	volatile LONG thread_done;  /* RDP 线程已退出；释放全部资源的前提 */

	CRITICAL_SECTION lock;
	BYTE* frame;      /* 后台线程写入的帧快照（BGRA） */
	size_t frame_cap;
	int frame_w, frame_h;
	BYTE* paint;      /* 主线程绘制用的缓冲，避免每帧 malloc */
	size_t paint_cap;
	volatile LONG paint_pending;
	volatile LONG pending_since;   /* 进入 pending 的时刻，用于超时兜底 */
	unsigned long long frames;
	volatile LONG c_paint;
	volatile LONG c_video;        /* 真实画面帧（EndPaint 次数） */
	BOOL (*orig_end_paint)(rdpContext*);
	volatile LONG dvc_rc;      /* install_dvc_events 的返回值（诊断用） */
	volatile LONG input_mode;  /* 0=接管(裁剪在窗口内) 1=释放且屏蔽输入 2=释放但可交互 */
	volatile LONG cursor_clipped;
	volatile LONG pending_char_key; /* 刚转发过 WM_KEYDOWN，紧随的 WM_CHAR 是它的翻译结果 */

	/* 已转发给远端、但还没收到 keyup/button-up 的输入（仅窗口线程读写）。
	 * 失焦/释放捕获/切换输入模式/隐藏/断开时必须补发释放，否则远端会
	 * 认为键还按着——典型：按 Win 打开本机开始菜单后 keyup 丢失，
	 * 子系统里 Win 一直处于按下状态。 */
	UINT32 pressed_keys[64];
	int n_pressed;
	BOOL mouse_down[3];
	int last_mx, last_my;
	BOOL suppress_capture_release; /* 内部释放捕获时不要误释放仍按住的键 */

	int desk_w, desk_h; /* 远端分辨率 */
	/* 诊断计数：消息收到多少、真正发进 RDP 多少 */
	volatile LONG c_msg_mouse;
	volatile LONG c_msg_key;
	volatile LONG c_sent_mouse;
	volatile LONG c_sent_key;
	volatile LONG c_focus;
	char error[512];
	rdh_log_fn log_fn;
	rdh_host* next;
};

static CRITICAL_SECTION g_list_lock;
static rdh_host* g_hosts = NULL;

static void rdh_log(rdh_host* h, int level, const char* fmt, ...)
{
	char buf[1024];
	va_list ap;
	va_start(ap, fmt);
	_vsnprintf_s(buf, sizeof(buf), _TRUNCATE, fmt, ap);
	va_end(ap);
	if (h && h->log_fn)
		h->log_fn(level, buf);
}

/* ------------------------------------------------------------------ 查找 */

static rdh_host* host_from_hwnd(HWND hwnd)
{
	rdh_host* p;
	EnterCriticalSection(&g_list_lock);
	for (p = g_hosts; p; p = p->next)
	{
		if (p->hwnd == hwnd)
			break;
	}
	LeaveCriticalSection(&g_list_lock);
	return p;
}

static rdh_host* g_last_host = NULL;

static rdh_host* host_from_ctx(rdpContext* ctx);

static void copy_frame(rdh_host* h);

/* 真正的"画面帧"信号：gdi 每处理完一批更新就会调 EndPaint。
	 * 之前我们把 freerdp_check_event_handles 返回真都当成一帧，
	 * 心跳/通道数据也会让它返回真，导致帧率数字虚高。 */
static BOOL rdh_end_paint(rdpContext* context)
{
	rdh_host* h = host_from_ctx(context);
	BOOL rc = TRUE;
	if (h && h->orig_end_paint)
		rc = h->orig_end_paint(context);
	if (h)
	{
		copy_frame(h);
		InterlockedIncrement(&h->c_video);
	}
	return rc;
}

/* 桌面尺寸变化回调。
 * 必须由客户端提供：gdi_ResetGraphics 里是 update->DesktopResize(...) 直接调用、不判空。
 * 官方客户端都在自己的 PostConnect 里挂它（wf/xf/sdl 都如此）。
 * 我们最初漏了，于是 gfx 一收到 ResetGraphics 就跳到地址 0 崩溃。 */
static BOOL rdh_desktop_resize(rdpContext* context)
{
	rdh_host* h = host_from_ctx(context);
	if (!context || !context->settings || !context->gdi)
		return FALSE;

	const UINT32 w = freerdp_settings_get_uint32(context->settings, FreeRDP_DesktopWidth);
	const UINT32 hgt = freerdp_settings_get_uint32(context->settings, FreeRDP_DesktopHeight);
	if (w == 0 || hgt == 0)
		return FALSE;

	if (!gdi_resize(context->gdi, w, hgt))
	{
		if (h)
			rdh_log(h, 3, "gdi_resize %ux%u failed", w, hgt);
		return FALSE;
	}

	if (h)
	{
		EnterCriticalSection(&h->lock);
		h->frame_w = 0;
		h->frame_h = 0;
		LeaveCriticalSection(&h->lock);
		h->desk_w = (int)w;
		h->desk_h = (int)hgt;
		rdh_log(h, 2, "desktop resize -> %ux%u", w, hgt);
	}
	return TRUE;
}

/* 包装官方处理函数，顺便记录通道名和 gfx 是否接上 gdi */
static void rdh_on_channel_connected(void* ctx, const ChannelConnectedEventArgs* e)
{
	rdh_host* h = host_from_ctx((rdpContext*)ctx);
	if (!h)
		h = g_last_host;
	if (h && e && e->name)
		rdh_log(h, 2, "channel connected: %s", e->name);
	freerdp_client_OnChannelConnectedEventHandler(ctx, e);
	if (h && h->ctx && h->ctx->gdi && e && e->name)
	{
		if (strcmp(e->name, RDPGFX_DVC_CHANNEL_NAME) == 0)
			rdh_log(h, 2, "gfx event: gdi->gfx=%p", (void*)h->ctx->gdi->gfx);
	}
}

static rdh_host* host_from_ctx(rdpContext* ctx)
{
	rdh_host* p;
	if (!ctx)
		return NULL;
	EnterCriticalSection(&g_list_lock);
	for (p = g_hosts; p; p = p->next)
	{
		if (p->ctx == ctx)
			break;
	}
	LeaveCriticalSection(&g_list_lock);
	return p;
}

/* PostConnect：必须在通道连接之前把 gdi 建好。
 * RDPGFX 通道打开时，客户端公共代码会调用 gdi_graphics_pipeline_init(context->gdi, gfx)；
 * 如果那时 gdi 还是 NULL，这个调用直接返回 FALSE，gfx 的 OnOpen 等回调就永远为空，
 * 结果就是帧照收、画面全是白的。 */
static BOOL rdh_post_connect(freerdp* instance)
{
	rdh_host* h = host_from_ctx(instance ? instance->context : NULL);
	if (!h || !instance)
		return FALSE;
	if (h->gdi)
		return TRUE;
	if (!gdi_init(instance, PIXEL_FORMAT_BGRX32))
	{
		rdh_log(h, 3, "gdi_init failed in post_connect");
		return FALSE;
	}
h->gdi = instance->context->gdi;

	/* 挂 EndPaint：这是"真正收到一帧画面"的信号 */
	if (instance->context->update)
	{
		h->orig_end_paint = instance->context->update->EndPaint;
		instance->context->update->DesktopResize = rdh_desktop_resize;
		instance->context->update->EndPaint = rdh_end_paint;
	}



	/* 注意：freerdp_channels_post_connect 会在 freerdp_connect 内部、PostConnect 返回 TRUE 之后
	 * 自动调用，不需要（也无法）在这里手动调——它没有导出，公开头文件里也没有声明。 */
	return TRUE;
}

/* 把 FreeRDP 自己的日志写进文件（窗口化程序会丢弃 stderr）。
 * 默认关闭；设 RDPDECK_LOG=1 打开，日志落在 C:\ProgramData\RdpDeck\freerdp.log。 */
static void freerdp_log_to_file(const char* dir, const char* level)
{
	/* 目录可能不存在（新机器/沙盒），建一下再写 */
	CreateDirectoryA(dir, NULL);

	wLog* root = WLog_GetRoot();
	if (!root)
		return;
	if (!WLog_SetLogAppenderType(root, WLOG_APPENDER_FILE))
		return;
	wLogAppender* appender = WLog_GetLogAppender(root);
	if (!appender)
		return;
	(void)WLog_ConfigureAppender(appender, "outputfilepath", (void*)dir);
	(void)WLog_ConfigureAppender(appender, "outputfilename", (void*)"freerdp.log");
	if (!WLog_OpenAppender(root))
		return;
	(void)WLog_SetStringLogLevel(root, level ? level : "DEBUG");
}

/* ------------------------------------------------------------ 崩溃取证
 * 窗口化程序崩溃时 stderr 被丢弃，事件日志只给一个 0xc0000005。
 * 这里装一个未处理异常过滤器：把异常码、出错地址所属模块、以及调用栈
 * （逐帧解析到 模块+偏移）写进 C:\ProgramData\RdpDeck\crash.log。
 */
static void crash_write(const char* text)
{
	HANDLE f = CreateFileA("C:\\ProgramData\\RdpDeck\\crash.log", FILE_APPEND_DATA,
	                       FILE_SHARE_READ, NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
	if (f == INVALID_HANDLE_VALUE)
		return;
	DWORD written = 0;
	WriteFile(f, text, (DWORD)strlen(text), &written, NULL);
	CloseHandle(f);
}

static void crash_module_of(DWORD64 addr, char* out, size_t cap)
{
	HMODULE mod = NULL;
	char path[MAX_PATH];
	const char* name = "<?>";
	DWORD64 base = 0;

	if (RtlPcToFileHeader((PVOID)(uintptr_t)addr, (PVOID*)&mod) && mod)
	{
		if (GetModuleFileNameA(mod, path, MAX_PATH))
		{
			char* slash = strrchr(path, '\\');
			name = slash ? slash + 1 : path;
		}
		base = (DWORD64)(uintptr_t)mod;
	}
	_snprintf_s(out, cap, _TRUNCATE, "%s+0x%llx", name,
	            (unsigned long long)(addr - base));
}

static LONG WINAPI rdh_crash_filter(EXCEPTION_POINTERS* ep)
{
	char buf[2048];
	char mod[512];

	const DWORD code = ep && ep->ExceptionRecord ? ep->ExceptionRecord->ExceptionCode : 0;
	const DWORD64 addr = (ep && ep->ExceptionRecord)
	                         ? (DWORD64)(uintptr_t)ep->ExceptionRecord->ExceptionAddress
	                         : 0;
	const DWORD64 faultAddr = (ep && ep->ExceptionRecord &&
	                           ep->ExceptionRecord->NumberParameters >= 2)
	                              ? (DWORD64)ep->ExceptionRecord->ExceptionInformation[1]
	                              : 0;

	crash_module_of(addr, mod, sizeof(mod));
	_snprintf_s(buf, sizeof(buf), _TRUNCATE,
	            "\r\n=== RdpDeck crash %llu ===\r\n"
	            "code=0x%08lx  ip=%s  faultaddr=0x%llx\r\n",
	            (unsigned long long)GetTickCount64(), code, mod,
	            (unsigned long long)faultAddr);
	crash_write(buf);

	/* 用 ContextRecord + RtlVirtualUnwind 走真实调用栈
	 * （RtlCaptureStackBackTrace 在这里只能看到过滤器自己的栈） */
	if (ep && ep->ContextRecord)
	{
		CONTEXT ctx = *ep->ContextRecord;
		for (int i = 0; i < 20; i++)
		{
			DWORD64 imageBase = 0;
			PRUNTIME_FUNCTION fn = RtlLookupFunctionEntry(ctx.Rip, &imageBase, NULL);
			crash_module_of((DWORD64)ctx.Rip, mod, sizeof(mod));
			_snprintf_s(buf, sizeof(buf), _TRUNCATE, "  [%02d] %s\r\n", i, mod);
			crash_write(buf);

			if (fn)
			{
				PVOID handlerData = NULL;
				DWORD64 establisher = 0;
				RtlVirtualUnwind(UNW_FLAG_NHANDLER, imageBase, ctx.Rip, fn, &ctx,
				                 &handlerData, &establisher, NULL);
			}
			else
			{
				const DWORD64* sp = (const DWORD64*)(uintptr_t)ctx.Rsp;
				if (!sp || IsBadReadPtr(sp, sizeof(DWORD64)))
					break;
				ctx.Rip = *sp;
				ctx.Rsp += sizeof(DWORD64);
			}
			if (!ctx.Rip)
				break;
		}
	}
	return EXCEPTION_EXECUTE_HANDLER;
}

static void crash_install_filter(void)
{
	static LONG installed = 0;
	if (InterlockedCompareExchange(&installed, 1, 0) == 0)
		SetUnhandledExceptionFilter(rdh_crash_filter);
}

/* ------------------------------------------------------------------ 输入 */

static BOOL send_mouse(rdh_host* h, UINT16 flags, int px, int py)
{
	int cw, ch;
	RECT rc;
	if (!h || !h->ctx || !h->ctx->input)
		return FALSE;
	/* 释放状态且未开启"可交互"时，鼠标事件一律不转发 */
	if (InterlockedCompareExchange(&h->input_mode, 0, 0) == RDH_INPUT_RELEASED_BLOCK)
		return FALSE;
	if (!GetClientRect(h->hwnd, &rc))
		return FALSE;
	cw = rc.right - rc.left;
	ch = rc.bottom - rc.top;
	if (cw <= 0 || ch <= 0)
		return FALSE;
	/* 窗口坐标 -> 远端会话坐标 */
	int x = (int)((int64_t)px * h->desk_w / cw);
	int y = (int)((int64_t)py * h->desk_h / ch);
	if (x < 0) x = 0;
	if (y < 0) y = 0;
	if (x > h->desk_w - 1) x = h->desk_w - 1;
	if (y > h->desk_h - 1) y = h->desk_h - 1;
	freerdp_input_send_mouse_event(h->ctx->input, flags, (UINT16)x, (UINT16)y);
	InterlockedIncrement(&h->c_sent_mouse);
	h->last_mx = x;
	h->last_my = y;
	/* 记录按下/松开，失焦或切输入模式时补发 button-up（仅窗口线程访问） */
	if (flags & PTR_FLAGS_DOWN)
	{
		if (flags & PTR_FLAGS_BUTTON1) h->mouse_down[0] = TRUE;
		else if (flags & PTR_FLAGS_BUTTON2) h->mouse_down[1] = TRUE;
		else if (flags & PTR_FLAGS_BUTTON3) h->mouse_down[2] = TRUE;
	}
	else if (!(flags & PTR_FLAGS_MOVE))
	{
		if (flags & PTR_FLAGS_BUTTON1) h->mouse_down[0] = FALSE;
		else if (flags & PTR_FLAGS_BUTTON2) h->mouse_down[1] = FALSE;
		else if (flags & PTR_FLAGS_BUTTON3) h->mouse_down[2] = FALSE;
	}
	/* 立刻叫醒 RDP 线程，否则要等下一次超时才真正发出去 */
	if (h->input_event)
		SetEvent(h->input_event);
	return TRUE;
}

static BOOL send_key(rdh_host* h, UINT32 scancode, BOOL down, BOOL repeat)
{
	BOOL ok;
	if (!h || !h->ctx || !h->ctx->input)
		return FALSE;
	if (InterlockedCompareExchange(&h->input_mode, 0, 0) == RDH_INPUT_RELEASED_BLOCK)
		return FALSE;
	ok = freerdp_input_send_keyboard_event_ex(h->ctx->input, down, repeat, scancode);
	InterlockedIncrement(&h->c_sent_key);
	if (h->input_event)
		SetEvent(h->input_event);
	return ok;
}

/* ---------------------------------------------------------------- 按键状态跟踪 */

static void pressed_add(rdh_host* h, UINT32 scancode)
{
	if (!h)
		return;
	for (int i = 0; i < h->n_pressed; i++)
	{
		if (h->pressed_keys[i] == scancode)
			return;   /* 自动重复的 keydown 不重复记 */
	}
	if (h->n_pressed < (int)(sizeof(h->pressed_keys) / sizeof(h->pressed_keys[0])))
		h->pressed_keys[h->n_pressed++] = scancode;
}

static void pressed_remove(rdh_host* h, UINT32 scancode)
{
	if (!h)
		return;
	for (int i = 0; i < h->n_pressed; i++)
	{
		if (h->pressed_keys[i] == scancode)
		{
			h->pressed_keys[i] = h->pressed_keys[--h->n_pressed];
			return;
		}
	}
}

/* 把已转发给远端、但还没收到 keyup/button-up 的输入全部释放。
 * 调用点：失焦、捕获变化、窗口失活/隐藏、切换输入模式、断开。
 * 这里**绕过** input_mode 门控直接发：进入"释放且屏蔽"后 send_key 会丢弃
 * keyup，远端就会一直认为键按着（按 Win 打开本机开始菜单后卡 Win 的根因）。 */
static void release_all_input(rdh_host* h, const char* why)
{
	int nk;
	int nb = 0;

	if (!h)
		return;
	nk = h->n_pressed;
	if (h->ctx && h->ctx->input)
	{
		for (int i = 0; i < nk; i++)
		{
			freerdp_input_send_keyboard_event_ex(h->ctx->input, FALSE, FALSE,
			                                     h->pressed_keys[i]);
			InterlockedIncrement(&h->c_sent_key);
		}
		for (int b = 0; b < 3; b++)
		{
			UINT16 flag;
			if (!h->mouse_down[b])
				continue;
			flag = b == 0 ? PTR_FLAGS_BUTTON1
			              : (b == 1 ? PTR_FLAGS_BUTTON2 : PTR_FLAGS_BUTTON3);
			freerdp_input_send_mouse_event(h->ctx->input, flag,
			                               (UINT16)h->last_mx, (UINT16)h->last_my);
			InterlockedIncrement(&h->c_sent_mouse);
			h->mouse_down[b] = FALSE;
			nb++;
		}
		if ((nk > 0 || nb > 0) && h->input_event)
			SetEvent(h->input_event);
	}
	else
	{
		for (int b = 0; b < 3; b++)
			h->mouse_down[b] = FALSE;
		nk = 0;
	}
	h->n_pressed = 0;
	InterlockedExchange(&h->pending_char_key, 0);
	if (nk > 0 || nb > 0)
		rdh_log(h, 2, "input: released %d key(s) + %d mouse button(s) (%s)",
		        nk, nb, why ? why : "?");
}

/* ------------------------------------------------------------------ 绘制 */

static void blit(rdh_host* h, HDC hdc)
{
	RECT rc;
	BITMAPINFO bmi;
	int cw, ch;
	int fw = 0, fh = 0;

	if (!h->frame)
		return;
	if (!GetClientRect(h->hwnd, &rc))
		return;
	cw = rc.right - rc.left;
	ch = rc.bottom - rc.top;
	if (cw <= 0 || ch <= 0)
		return;

	/* 拷到绘制缓冲后就释放锁，避免阻塞解码线程 */
	EnterCriticalSection(&h->lock);
	if (h->frame_w > 0 && h->frame_h > 0)
	{
		size_t need = (size_t)h->frame_w * h->frame_h * 4;
		if (h->paint_cap < need)
		{
			BYTE* nb = (BYTE*)realloc(h->paint, need);
			if (!nb)
			{
				LeaveCriticalSection(&h->lock);
				return;
			}
			h->paint = nb;
			h->paint_cap = need;
		}
		memcpy(h->paint, h->frame, need);
		fw = h->frame_w;
		fh = h->frame_h;
	}
	LeaveCriticalSection(&h->lock);

	if (fw <= 0 || fh <= 0)
		return;

	/* 只能用 BLACKONWHITE / WHITEONBLACK / COLORONCOLOR / HALFTONE 之一。
	 * 之前误传 SRCCOPY（那是 ROP 码），会让 SetStretchBltMode 进入无效状态，
	 * 后续绘制失败表现为整屏白。1:1 时 COLORONCOLOR 本身就是快速直拷。 */
	SetStretchBltMode(hdc, COLORONCOLOR);

	memset(&bmi, 0, sizeof(bmi));
	bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
	bmi.bmiHeader.biWidth = fw;
	bmi.bmiHeader.biHeight = -fh; /* 自上而下 */
	bmi.bmiHeader.biPlanes = 1;
	bmi.bmiHeader.biBitCount = 32;
	bmi.bmiHeader.biCompression = BI_RGB;

	StretchDIBits(hdc, 0, 0, cw, ch, 0, 0, fw, fh, h->paint, &bmi,
	              DIB_RGB_COLORS, SRCCOPY);
	InterlockedIncrement(&h->c_paint);
	InterlockedExchange(&h->paint_pending, 0);
}

/* ------------------------------------------------------------------ 窗口过程 */

static LRESULT CALLBACK rdh_wndproc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp)
{
	rdh_host* h = host_from_hwnd(hwnd);

	switch (msg)
	{
		case WM_ERASEBKGND:
			return 1;

		case WM_PAINT:
		{
			PAINTSTRUCT ps;
			HDC hdc;
			RECT rc;
			GetClientRect(hwnd, &rc);
			hdc = BeginPaint(hwnd, &ps);
			if (h)
				blit(h, hdc);
			else
			{
				FillRect(hdc, &rc, (HBRUSH)GetStockObject(BLACK_BRUSH));
			}
			EndPaint(hwnd, &ps);
			return 0;
		}

		case WM_RDH_REFRESH:
			InvalidateRect(hwnd, NULL, FALSE);
			return 0;

		case WM_MOUSEMOVE:
			if (h) InterlockedIncrement(&h->c_msg_mouse);
			if (h && (wp & MK_LBUTTON))
				send_mouse(h, PTR_FLAGS_MOVE | PTR_FLAGS_BUTTON1, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			else if (h && (wp & MK_RBUTTON))
				send_mouse(h, PTR_FLAGS_MOVE | PTR_FLAGS_BUTTON2, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			else if (h)
				send_mouse(h, PTR_FLAGS_MOVE, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			return 0;

		case WM_LBUTTONDOWN:
			if (h)
			{
				InterlockedIncrement(&h->c_msg_mouse);
				SetCapture(hwnd);
				SetFocus(hwnd);
				InterlockedIncrement(&h->c_focus);
				send_mouse(h, PTR_FLAGS_DOWN | PTR_FLAGS_BUTTON1, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			}
			return 0;

		case WM_LBUTTONUP:
			if (h)
			{
				if (GetCapture() == hwnd)
				{
					/* ReleaseCapture sends WM_CAPTURECHANGED synchronously.
					 * This is the normal end of a click, not a focus/capture
					 * loss; do not flush held keyboard keys here. */
					h->suppress_capture_release = TRUE;
					ReleaseCapture();
					h->suppress_capture_release = FALSE;
				}
				send_mouse(h, PTR_FLAGS_BUTTON1, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			}
			return 0;

		case WM_RBUTTONDOWN:
			if (h)
				send_mouse(h, PTR_FLAGS_DOWN | PTR_FLAGS_BUTTON2, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			return 0;

		case WM_RBUTTONUP:
			if (h)
				send_mouse(h, PTR_FLAGS_BUTTON2, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			return 0;

		case WM_MBUTTONDOWN:
			if (h)
				send_mouse(h, PTR_FLAGS_DOWN | PTR_FLAGS_BUTTON3, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			return 0;

		case WM_MBUTTONUP:
			if (h)
				send_mouse(h, PTR_FLAGS_BUTTON3, GET_X_LPARAM(lp), GET_Y_LPARAM(lp));
			return 0;

		case WM_MOUSEWHEEL:
			if (h)
			{
				short delta = GET_WHEEL_DELTA_WPARAM(wp);
				UINT16 flags = PTR_FLAGS_WHEEL;
				if (delta < 0)
					flags |= PTR_FLAGS_WHEEL_NEGATIVE | (UINT16)(-delta);
				else
					flags |= (UINT16)delta;
				/* WM_MOUSEWHEEL 的 lParam 是**屏幕坐标**（MSDN），
				 * 其余鼠标消息才是客户区坐标。不换算的话滚轮位置会
				 * 被钳到画面边缘，远端滚轮落在错误的位置上。 */
				POINT pt;
				pt.x = GET_X_LPARAM(lp);
				pt.y = GET_Y_LPARAM(lp);
				ScreenToClient(hwnd, &pt);
				send_mouse(h, flags, pt.x, pt.y);
			}
			return 0;

		case WM_KEYDOWN:
		case WM_SYSKEYDOWN:
			if (h)
			{
				InterlockedIncrement(&h->c_msg_key);
				/* 输入法正在处理这次按键：真正的字符会通过 WM_CHAR 到达。
				 * 这里若把扫描码转发出去，远端会多收一次按键；而置上
				 * pending_char_key 又会让 IME 提交的字符被当成"已发过"吞掉。 */
				if (wp == VK_PROCESSKEY)
					return 0;
				/* 只转发“当前仍持有焦点”的按键。Win 键会打开本机开始菜单：
				 * keydown 可能先在队列里、焦点随后切走才被处理。若此时还转发，
				 * 远端只能收到 Win down、永远等不到 keyup —— 光靠失焦释放
				 * 救不了这个“迟到”的 keydown，必须在入口按焦点状态丢弃。 */
				if (GetFocus() != hwnd)
					return 0;
				UINT32 sc = ((lp >> 16) & 0xFF);
				BOOL ext = (lp & (1 << 24)) != 0;
				BOOL repeat = (lp & (1 << 30)) != 0;
				UINT32 rdpsc = MAKE_RDP_SCANCODE((BYTE)sc, ext);
				if (send_key(h, rdpsc, TRUE, repeat))
					pressed_add(h, rdpsc);
				/* 标记：TranslateMessage 随后会为这次按键产生一个 WM_CHAR，
				 * 那是同一次按键的翻译结果，不能再当独立输入发一遍。 */
				InterlockedExchange(&h->pending_char_key, 1);
			}
			return 0;

		case WM_KEYUP:
		case WM_SYSKEYUP:
			if (h)
			{
				UINT32 sc = ((lp >> 16) & 0xFF);
				BOOL ext = (lp & (1 << 24)) != 0;
				UINT32 rdpsc = MAKE_RDP_SCANCODE((BYTE)sc, ext);
				send_key(h, rdpsc, FALSE, FALSE);
				pressed_remove(h, rdpsc);
				/* 方向键/F 键这类不会产生 WM_CHAR，清掉标记，
				 * 免得之后真正的输入法字符被误判成"已发过"。 */
				InterlockedExchange(&h->pending_char_key, 0);
			}
			return 0;

		case WM_CHAR:
			/*
			 * 正常键入时，字符已经由 WM_KEYDOWN 的 scancode 送进远端，
			 * 这里如果再把 WM_CHAR 当 unicode 发一次，远端会**敲出两个字符**。
			 * 所以：由按键翻译来的 WM_CHAR 一律吞掉；只有没有对应 WM_KEYDOWN
			 * 的字符（输入法组合结果等）才走 unicode 通道。
			 */
			if (h && h->ctx && h->ctx->input)
			{
				if (GetFocus() != hwnd)
					return 0;   /* 焦点已不在宿主上，迟到的字符不再注入 */
				if (InterlockedExchange(&h->pending_char_key, 0))
					return 0;   /* 已被 scancode 覆盖 */
				if (InterlockedCompareExchange(&h->input_mode, 0, 0)
				    == RDH_INPUT_RELEASED_BLOCK)
					return 0;   /* 释放且屏蔽输入时不注入 */
				UINT32 ch = (UINT32)wp;
				if (ch >= 0x20 && ch != 0x7F)
					freerdp_input_send_unicode_keyboard_event(h->ctx->input, 0, (UINT16)ch);
			}
			return 0;

		case WM_SETFOCUS:
			/* 回到画面且仍处于接管状态时，重新施加裁剪 */
			if (h && h->input_mode == RDH_INPUT_CAPTURED && h->hwnd)
			{
				RECT rc;
				if (GetWindowRect(h->hwnd, &rc))
				{
					ClipCursor(&rc);
					InterlockedExchange(&h->cursor_clipped, 1);
				}
			}
			return 0;

		case WM_KILLFOCUS:
			/* 切到别的程序（Alt+Tab、点主界面按钮）时先解开裁剪，
			 * 否则光标被一直困在画面里，用户会以为程序卡住了。 */
			if (h && InterlockedExchange(&h->cursor_clipped, 0))
				ClipCursor(NULL);
			/* 失焦时不会有对应的 KEYUP：把还按着的键/鼠标键全部补发 keyup，
			 * 否则远端会卡键（按 Win 打开本机开始菜单后 Win 一直按着）。 */
			if (h)
			{
				release_all_input(h, "focus lost");
				InterlockedExchange(&h->pending_char_key, 0);
			}
			return 0;

		case WM_ACTIVATE:
			if (h && LOWORD(wp) == WA_INACTIVE)
				release_all_input(h, "window deactivated");
			return 0;

		case WM_MOVE:
	case WM_WINDOWPOSCHANGED:
		/* 接管状态下裁剪矩形要跟着窗口走 */
		if (h && InterlockedCompareExchange(&h->cursor_clipped, 0, 0))
		{
			RECT rc;
			if (GetWindowRect(hwnd, &rc))
				ClipCursor(&rc);
		}
		return 0;

	case WM_CAPTURECHANGED:
		if (h)
		{
			if (!h->suppress_capture_release)
				release_all_input(h, "capture changed");
			if (InterlockedExchange(&h->cursor_clipped, 0))
				ClipCursor(NULL);
		}
		return 0;

	case WM_SHOWWINDOW:
		if (h && !wp)
			release_all_input(h, "window hidden");
		return 0;


	case WM_SIZE:
			InvalidateRect(hwnd, NULL, FALSE);
			return 0;

		default:
			break;
	}
	return DefWindowProc(hwnd, msg, wp, lp);
}

/* ------------------------------------------------------------------ FreeRDP 回调 */

static DWORD cb_verify_cert(freerdp* instance, const char* host, UINT16 port,
                            const char* common_name, const char* subject,
                            const char* issuer, const char* fingerprint, DWORD flags)
{
	/* 自签证书直接接受（与 /cert:ignore 等价） */
	return 1;
}

static DWORD cb_verify_changed(freerdp* instance, const char* host, UINT16 port,
                               const char* common_name, const char* subject,
                               const char* issuer, const char* new_fingerprint,
                               const char* old_subject, const char* old_issuer,
                               const char* old_fingerprint, DWORD flags)
{
	return 1;
}

/* ------------------------------------------------------------------ 连接线程 */

static void copy_frame(rdh_host* h)
{
	if (!h->gdi || !h->gdi->primary_buffer)
		return;
	/* 窗口被隐藏（"收起"/弹出）时连接仍然保留，但没必要每帧拷 3.5MB
	 * 再 PostMessage 一次——纯浪费 CPU，也让服务端白白编码。 */
	if (h->hwnd && !IsWindowVisible(h->hwnd))
		return;
	int w = h->gdi->width;
	int hgt = h->gdi->height;
	size_t need = (size_t)w * hgt * 4;
	if (need == 0)
		return;

	/* 上一帧还没画完就跳过这一帧：绘制跟不上时宁可丢帧，也不要堆积。
	 * 但如果窗口被隐藏、或主线程很忙导致一直没画，就超时放行，避免彻底停更。 */
	DWORD now = GetTickCount();
	if (InterlockedCompareExchange(&h->paint_pending, 1, 0) != 0)
	{
		DWORD since = (DWORD)InterlockedCompareExchange(&h->pending_since, 0, 0);
		if ((DWORD)(now - since) < 60)
			return;
	}
	InterlockedExchange(&h->pending_since, (LONG)now);

	EnterCriticalSection(&h->lock);
	if (h->frame_cap < need)
	{
		BYTE* nb = (BYTE*)realloc(h->frame, need);
		if (!nb)
		{
			LeaveCriticalSection(&h->lock);
			InterlockedExchange(&h->paint_pending, 0);
			return;
		}
		h->frame = nb;
		h->frame_cap = need;
	}
	memcpy(h->frame, h->gdi->primary_buffer, need);
	h->frame_w = w;
	h->frame_h = hgt;
	h->frames++;
	LeaveCriticalSection(&h->lock);

	if (!PostMessage(h->hwnd, WM_RDH_REFRESH, 0, 0))
		InterlockedExchange(&h->paint_pending, 0);
}

static DWORD WINAPI rdh_thread(LPVOID param)
{
	rdh_host* h = (rdh_host*)param;
	HANDLE handles[64];
	DWORD count = 0;
	DWORD timeout = 100;

	InterlockedExchange(&h->state, RDH_CONNECTING);
	h->inst->VerifyCertificateEx = cb_verify_cert;
	h->inst->VerifyChangedCertificateEx = cb_verify_changed;

	if (!freerdp_connect(h->inst))
	{
		snprintf(h->error, sizeof(h->error) - 1, "connect failed (0x%08X)",
		         freerdp_get_last_error(h->ctx));
		InterlockedExchange(&h->state, RDH_FAILED);
		InterlockedExchange(&h->thread_done, 1);
		rdh_log(h, 3, "连接失败: %s", h->error);
		return 0;
	}

	InterlockedExchange(&h->state, RDH_CONNECTED);

	/* 正常情况下 gdi 已由 PostConnect 建好；这里只是兜底 */
	if (!h->gdi)
	{
		if (!gdi_init(h->inst, PIXEL_FORMAT_BGRX32))
		{
			snprintf(h->error, sizeof(h->error) - 1, "gdi_init failed");
			InterlockedExchange(&h->state, RDH_FAILED);
			InterlockedExchange(&h->thread_done, 1);
			rdh_log(h, 3, "gdi_init 失败");
			return 0;
		}
		h->gdi = h->ctx->gdi;
	}

	/* 补发 rdpgfx 等动态通道在"回调尚未安装"时被缓存下来的 ChannelConnected 事件。
	 * 没有这一步，gdi_graphics_pipeline_init 不会被调用，gfx 画面进不了主缓冲（整屏白）。
	 * 这个能力来自我们对 FreeRDP 的补丁；没打补丁时运行时会解析失败（只告警，
	 * 画面可能整屏白），但**编译不再依赖它**，官方 FreeRDP 也能构建。 */
	{
		DrdynvcClientContext* dvc =
		    (DrdynvcClientContext*)freerdp_channels_get_static_channel_interface(
		        h->ctx->channels, DRDYNVC_SVC_CHANNEL_NAME);
		if (dvc)
		{
			rdh_flush_pending_fn flush = rdh_resolve_flush_pending();
			if (flush)
			{
				const UINT rc = flush(dvc);
				InterlockedExchange(&h->dvc_rc, (LONG)rc + 1);
				rdh_log(h, 2, "flush pending channel events rc=%u", rc);
			}
			else
			{
				InterlockedExchange(&h->dvc_rc, -1);
				rdh_log(h, 3, "FreeRDP 未打 drdynvc-flush 补丁；早到的通道事件可能丢失（gfx 可能白屏）");
			}
		}
		else
		{
			rdh_log(h, 3, "drdynvc interface not found");
		}
	}
	rdh_log(h, 2, "已连接 %dx%d, 协商色深=%u", h->desk_w, h->desk_h,
	        freerdp_settings_get_uint32(h->ctx->settings, FreeRDP_ColorDepth));
	copy_frame(h);

	while (InterlockedCompareExchange(&h->stop, 0, 0) == 0)
	{
		DWORD n = freerdp_get_event_handles(h->ctx, handles, 63);
		if (n == 0)
		{
			Sleep(10);
			continue;
		}
		/* 把"有输入待发"这个事件也放进等待集合：
		 * 主线程送完输入会 SetEvent，这里立刻醒来把它发出去，
		 * 不用等超时（原来 100ms 的超时会造成明显的点击延迟）。 */
		if (h->input_event)
			handles[n++] = h->input_event;

		DWORD wait = WaitForMultipleObjects(n, handles, FALSE, 10);
		if (wait == WAIT_FAILED)
			break;
		/* 画面帧由 EndPaint 回调负责拷贝与计数，这里只处理事件 */
		(void)freerdp_check_event_handles(h->ctx);
		if (freerdp_shall_disconnect_context(h->ctx))
			break;
	}

	rdh_log(h, 2, "连接结束");
	freerdp_disconnect(h->inst);
	InterlockedExchange(&h->state, RDH_STOPPED);
	InterlockedExchange(&h->thread_done, 1);
	return 0;
}

/* ------------------------------------------------------------------ 生命周期 */

/* 等 RDP 线程退出；返回 TRUE 表示已确认退出（此时线程句柄已关闭）。 */
static BOOL rdh_join_thread(rdh_host* h, DWORD timeout_ms)
{
	if (!h->thread)
		return TRUE;
	if (WaitForSingleObject(h->thread, timeout_ms) == WAIT_OBJECT_0)
	{
		CloseHandle(h->thread);
		h->thread = NULL;
		return TRUE;
	}
	return FALSE;
}

/* 释放宿主。**调用前必须确认 RDP 线程已退出**，否则线程仍会访问 h，
 * 就成了典型的 use-after-free（表现为随机 0xc0000005）。 */
static void rdh_release(rdh_host* h)
{
	EnterCriticalSection(&g_list_lock);
	{
		rdh_host** pp = &g_hosts;
		while (*pp && *pp != h)
			pp = &(*pp)->next;
		if (*pp)
			*pp = h->next;
	}
	if (g_last_host == h)
		g_last_host = NULL;
	LeaveCriticalSection(&g_list_lock);

	if (h->gdi)
	{
		gdi_free(h->inst);
		h->gdi = NULL;
	}
	if (h->ctx)
	{
		freerdp_client_context_free(h->ctx);
		h->ctx = NULL;
		h->inst = NULL;
	}
	if (h->input_event)
	{
		CloseHandle(h->input_event);   /* 之前每轮重连都泄漏一个内核事件句柄 */
		h->input_event = NULL;
	}
	if (h->hwnd)
	{
		DestroyWindow(h->hwnd);
		h->hwnd = NULL;
	}
	free(h->frame);
	free(h->paint);
	DeleteCriticalSection(&h->lock);
	free(h);
}

/* ------------------------------------------------------------------ 对外接口 */

static BOOL CALLBACK rdh_class_once(PINIT_ONCE once, PVOID param, PVOID* context)
{
	WSADATA wsa;
	WNDCLASSEX wc;
	(void)once;
	(void)param;
	(void)context;

	/* FreeRDP 用 getaddrinfo 解析地址，必须先初始化 Winsock；
	 * 不能指望宿主进程（Python）替我们做过这件事。 */
	WSAStartup(MAKEWORD(2, 2), &wsa);

	/* 先建锁再注册窗口类：窗口过程随时会被调用，而它要拿 g_list_lock。
	 * 原来先置"就绪"标志再初始化，并发调用者可能拿到未初始化的临界区。 */
	InitializeCriticalSection(&g_list_lock);

	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.style = CS_HREDRAW | CS_VREDRAW | CS_OWNDC;
	wc.lpfnWndProc = rdh_wndproc;
	wc.hInstance = GetModuleHandleW(NULL);
	wc.hCursor = LoadCursor(NULL, IDC_ARROW);
	wc.hbrBackground = NULL;
	wc.lpszClassName = RDH_CLASS;
	RegisterClassEx(&wc);
	return TRUE;
}

static void ensure_class(void)
{
	static INIT_ONCE once = INIT_ONCE_STATIC_INIT;
	InitOnceExecuteOnce(&once, rdh_class_once, NULL, NULL);
}

void* rdh_create(const rdh_config* cfg)
{
	if (!cfg)
		return NULL;
	ensure_class();

	rdh_host* h = (rdh_host*)calloc(1, sizeof(rdh_host));
	if (!h)
		return NULL;
	InitializeCriticalSection(&h->lock);
	h->desk_w = cfg->desktop_width > 0 ? cfg->desktop_width : 1024;
	h->desk_h = cfg->desktop_height > 0 ? cfg->desktop_height : 768;

	DWORD style = cfg->parent
	    ? (WS_CHILD | WS_VISIBLE | WS_CLIPCHILDREN | WS_CLIPSIBLINGS)
	    : (WS_POPUP | WS_VISIBLE | WS_CLIPCHILDREN);
	h->hwnd = CreateWindowExW(WS_EX_NOPARENTNOTIFY, RDH_CLASS, L"RdpDeck",
	                          style,
	                          cfg->x, cfg->y, cfg->width, cfg->height,
	                          cfg->parent, NULL, GetModuleHandleW(NULL), NULL);
	if (!h->hwnd)
	{
		snprintf(h->error, sizeof(h->error) - 1, "CreateWindow failed: %lu", GetLastError());
		DeleteCriticalSection(&h->lock);
		free(h);
		return NULL;
	}

	EnterCriticalSection(&g_list_lock);
	h->next = g_hosts;
	g_hosts = h;
	LeaveCriticalSection(&g_list_lock);

	/* 用客户端 API 创建上下文：它会初始化 cache、通道等基础设施，
	 * 否则 gdi_init 会在 brush cache 上断言失败。 */
	RDP_CLIENT_ENTRY_POINTS ep;
	memset(&ep, 0, sizeof(ep));
	ep.Size = sizeof(ep);
	ep.Version = RDP_CLIENT_INTERFACE_VERSION;
	/* rdpClientContext 在 FreeRDP 3.34 里约 3 KB。FreeRDP 升级使结构增长后，
	 * 给不足会被 freerdp_client_context_new 按实际大小写入 → 静默堆溢出。
	 * 所以留足余量，并在升级 FreeRDP 版本时复核这里（见 fetch-deps.ps1 钉死的版本）。 */
	ep.ContextSize = 8192;

	rdpContext* ctx = freerdp_client_context_new(&ep);
	if (!ctx)
	{
		rdh_log(h, 3, "freerdp_client_context_new failed");
		/* 窗口已经建好、h 也已挂进链表，必须整条清理，否则窗口会以孤儿形式
		 * 留在画面区，而它的窗口过程还会解引用 NULL 的 ctx 崩溃。 */
		rdh_release(h);
		return NULL;
	}
	h->ctx = ctx;
	h->inst = ctx->instance;
	InterlockedExchange(&h->input_mode, RDH_INPUT_RELEASED_BLOCK);
	crash_install_filter();
	{
		const char* logEnv = getenv("RDPDECK_LOG");
		BOOL wantLog = (logEnv && logEnv[0]) ? (logEnv[0] == '1') : (cfg->rdp_log != 0);
		if (wantLog)
		{
			const char* lvl = getenv("RDPDECK_LOG_LEVEL");
			freerdp_log_to_file("C:\\ProgramData\\RdpDeck", lvl);
		}
	}

	/* 关键：订阅通道连接事件。
	 * RDPGFX 的解码结果要靠 gdi_graphics_pipeline_init() 接到主缓冲上，
	 * 而官方客户端是在 OnChannelConnected 里做这件事的
	 * （client.c: 名字等于 RDPGFX_DVC_CHANNEL_NAME 时调用它）。
	 * 之前没订阅，gfx 通道虽然加载了，但画面永远是一片白。 */
	g_last_host = h;
	{
		const int subrc = PubSub_SubscribeChannelConnected(ctx->pubSub, rdh_on_channel_connected);
		rdh_log(h, 2, "subscribe ChannelConnected rc=%d", subrc);
	}
	/* gdi 必须在通道连接前建好，所以挂在 PostConnect 里 */
	h->inst->PostConnect = rdh_post_connect;

	rdpSettings* s = h->ctx->settings;
	freerdp_settings_set_string(s, FreeRDP_ServerHostname, cfg->host ? cfg->host : "127.0.0.1");
	freerdp_settings_set_uint32(s, FreeRDP_ServerPort,
	                            cfg->port > 0 ? (UINT32)cfg->port : 3389);
	if (cfg->user)
		freerdp_settings_set_string(s, FreeRDP_Username, cfg->user);
	if (cfg->password)
		freerdp_settings_set_string(s, FreeRDP_Password, cfg->password);
	if (cfg->domain)
		freerdp_settings_set_string(s, FreeRDP_Domain, cfg->domain);
	freerdp_settings_set_uint32(s, FreeRDP_DesktopWidth, (UINT32)h->desk_w);
	freerdp_settings_set_uint32(s, FreeRDP_DesktopHeight, (UINT32)h->desk_h);
	freerdp_settings_set_uint32(s, FreeRDP_ColorDepth,
	                            cfg->color_depth > 0 ? (UINT32)cfg->color_depth : 32);
	/* 保持默认的带宽自适应。
	 * 之前强行改成 NetworkAutoDetect=FALSE + ConnectionType=LAN，结果连不上
	 * （服务端在激活阶段超时，留下"查询中"幽灵会话）——连接协商阶段不能动这些。 */
	/* 明确关闭显示器布局 PDU 的协商。
	 * FreeRDP 默认就是 FALSE，但这里显式钉住：客户端一旦通告
	 * RNS_UD_CS_SUPPORT_MONITOR_LAYOUT_PDU，就会进入
	 * CONNECTION_STATE_CAPABILITIES_EXCHANGE_MONITOR_LAYOUT 等待服务端那条"可选"PDU；
	 * 很多服务端根本不发，9 秒后就是 ERRCONNECT_ACTIVATION_TIMEOUT (0x0002001C)。
	 * 参见 FreeRDP issue #8429 / #13141，修复 PR #13773 至今未合入。 */
	freerdp_settings_set_bool(s, FreeRDP_SupportMonitorLayoutPdu, FALSE);

	/* 激活等待超时（FreeRDP_TcpAckTimeout 默认 9000ms）。
	 * rdp_client_wait_for_activation 用它作为截止时间；服务端建会话慢一点
	 * （例如 DCOM 激活超时拖慢 winlogon）就会直接抛 ERRCONNECT_ACTIVATION_TIMEOUT。
	 * 实测本机在会话 churn 后确实会超过 9 秒，这里放宽到 30 秒。 */
	freerdp_settings_set_uint32(s, FreeRDP_TcpAckTimeout, 30000);

	freerdp_settings_set_bool(s, FreeRDP_NetworkAutoDetect, TRUE);
	/* 2.0 默认走 RDPGFX + H.264。
	 * 实测：AVC420 + FFmpeg 解码，帧率从 2–5 fps 提升到 26–29 fps。
	 * 回退开关：RDPDECK_GFX=0 回到位图路径；RDPDECK_AVC=0 只用渐进位图。 */
	{
		/* 配置优先级：环境变量（临时调试） > rdh_config（界面设置） > 默认开启 */
		const char* gfxEnv = getenv("RDPDECK_GFX");
		const char* avcEnv = getenv("RDPDECK_AVC");
		BOOL useGfx = cfg->use_gfx != 0;
		BOOL useAvc = cfg->use_avc != 0;
		if (gfxEnv && gfxEnv[0])
			useGfx = gfxEnv[0] != '0';
		if (avcEnv && avcEnv[0])
			useAvc = avcEnv[0] != '0';
		useAvc = useAvc && useGfx;
		freerdp_settings_set_bool(s, FreeRDP_SupportGraphicsPipeline, useGfx);
		freerdp_settings_set_bool(s, FreeRDP_GfxH264, useAvc);
		freerdp_settings_set_bool(s, FreeRDP_GfxAVC444, useAvc);
		rdh_log(h, 2, useGfx ? (useAvc ? "gfx+avc enabled" : "gfx enabled (avc off)")
		                     : "bitmap path (gfx disabled)");
	}
	freerdp_settings_set_bool(s, FreeRDP_FastPathOutput, TRUE);
	freerdp_settings_set_bool(s, FreeRDP_FastPathInput, TRUE);
	freerdp_settings_set_bool(s, FreeRDP_BitmapCacheEnabled, TRUE);
	/* RemoteFX：RDP 的位图编码，比原始位图省带宽得多，且解码器已在构建里，
	 * 不需要 RDPGFX / H.264 那套通道接线。游戏画面靠它把帧率拉起来。 */
	freerdp_settings_set_bool(s, FreeRDP_RemoteFxCodec, TRUE);
	freerdp_settings_set_bool(s, FreeRDP_RemoteFxImageCodec, TRUE);
	/* 离屏位图缓存：滚动/动画场景可以复用位图，减少重传 */
	freerdp_settings_set_uint32(s, FreeRDP_OffscreenSupportLevel, 1);
	/* 关键：关掉自动重连。
	 * 开着的话连接会带上一个 autoreconnect cookie，第二个并发会话拿着它去抢
	 * 已有会话，会把服务端的会话管理器卡死（表现为后续连接全部激活超时）。 */
	freerdp_settings_set_bool(s, FreeRDP_AutoReconnectionEnabled, FALSE);
	if (cfg->user)
	{
		char cname[64];
		snprintf(cname, sizeof(cname), "RdpDeck-%s", cfg->user);
		freerdp_settings_set_string(s, FreeRDP_ClientHostname, cname);
	}

	switch (cfg->security)
	{
		case 1:
			freerdp_settings_set_bool(s, FreeRDP_NlaSecurity, TRUE);
			freerdp_settings_set_bool(s, FreeRDP_TlsSecurity, FALSE);
			freerdp_settings_set_bool(s, FreeRDP_RdpSecurity, FALSE);
			break;
		case 2:
			freerdp_settings_set_bool(s, FreeRDP_NlaSecurity, FALSE);
			freerdp_settings_set_bool(s, FreeRDP_TlsSecurity, TRUE);
			freerdp_settings_set_bool(s, FreeRDP_RdpSecurity, FALSE);
			break;
		case 3:
			freerdp_settings_set_bool(s, FreeRDP_NlaSecurity, FALSE);
			freerdp_settings_set_bool(s, FreeRDP_TlsSecurity, FALSE);
			freerdp_settings_set_bool(s, FreeRDP_RdpSecurity, TRUE);
			break;
		default:
			break;
	}

	/* gdi_init 依赖连接阶段创建的 cache，放到 rdh_thread 里连接成功后再初始化 */

	ShowWindow(h->hwnd, SW_SHOW);
	UpdateWindow(h->hwnd);

	h->input_event = CreateEventW(NULL, FALSE, FALSE, NULL);
	h->thread = CreateThread(NULL, 0, rdh_thread, h, 0, NULL);
	if (!h->thread)
	{
		snprintf(h->error, sizeof(h->error) - 1, "CreateThread failed: %lu", GetLastError());
		rdh_release(h);
		return NULL;
	}
	return h;
}

int rdh_wait_connected(void* handle, int timeout_ms)
{
	rdh_host* h = (rdh_host*)handle;
	DWORD waited = 0;
	if (!h)
		return RDH_FAILED;
	while (waited < (DWORD)timeout_ms)
	{
		LONG st = InterlockedCompareExchange(&h->state, 0, 0);
		if (st == RDH_CONNECTED || st == RDH_FAILED || st == RDH_STOPPED)
			return st;
		Sleep(50);
		waited += 50;
	}
	return InterlockedCompareExchange(&h->state, 0, 0);
}

int rdh_state(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	return h ? InterlockedCompareExchange(&h->state, 0, 0) : RDH_FAILED;
}

const char* rdh_last_error(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	return h ? h->error : "no handle";
}

void rdh_set_log(void* handle, rdh_log_fn fn)
{
	rdh_host* h = (rdh_host*)handle;
	if (h)
		h->log_fn = fn;
}

void rdh_resize(void* handle, int x, int y, int width, int height)
{
	rdh_host* h = (rdh_host*)handle;
	if (!h || !h->hwnd)
		return;
	SetWindowPos(h->hwnd, NULL, x, y, width, height,
	             SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER);
	InvalidateRect(h->hwnd, NULL, FALSE);
}

void rdh_focus(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	if (h && h->hwnd)
		SetFocus(h->hwnd);
}

void rdh_refresh(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	if (h && h->hwnd)
		InvalidateRect(h->hwnd, NULL, FALSE);
}

int rdh_stats(void* handle, int* width, int* height, unsigned long long* frames)
{
	rdh_host* h = (rdh_host*)handle;
	if (!h)
		return -1;
	EnterCriticalSection(&h->lock);
	if (width)
		*width = h->frame_w;
	if (height)
		*height = h->frame_h;
	if (frames)
		*frames = h->frames;
	LeaveCriticalSection(&h->lock);
	return 0;
}

HWND rdh_hwnd(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	return h ? h->hwnd : NULL;
}

/* 诊断：返回 [收到鼠标消息, 收到键盘消息, 已发鼠标, 已发键盘, SetFocus 次数] */
void rdh_counters(void* handle, int* out)
{
	rdh_host* h = (rdh_host*)handle;
	if (!h || !out)
		return;
	out[0] = (int)InterlockedCompareExchange(&h->c_msg_mouse, 0, 0);
	out[1] = (int)InterlockedCompareExchange(&h->c_msg_key, 0, 0);
	out[2] = (int)InterlockedCompareExchange(&h->c_sent_mouse, 0, 0);
	out[3] = (int)InterlockedCompareExchange(&h->c_sent_key, 0, 0);
	out[4] = (int)InterlockedCompareExchange(&h->c_focus, 0, 0);
	out[5] = (int)InterlockedCompareExchange(&h->c_paint, 0, 0);
	out[6] = (int)InterlockedCompareExchange(&h->c_video, 0, 0);
}

/* 诊断：直接检查帧缓冲内容，不依赖截屏。
 * out[0] = 采样到的不同颜色数，out[1] = 非纯白像素占比（百分比） */
void rdh_frame_stats(void* handle, int* out)
{
	rdh_host* h = (rdh_host*)handle;
	if (!out)
		return;
	out[0] = 0;
	out[1] = 0;
	out[2] = 0;
	if (!h || !h->frame || h->frame_w <= 0 || h->frame_h <= 0)
		return;

	EnterCriticalSection(&h->lock);
	int total = 0, nonwhite = 0;
	UINT32 seen[256];
	int seenCount = 0;
	/* 采样要克制：这个函数最坏每 500ms 被看门狗调一次，而 copy_frame 用的
	 * 是同一把锁。旧的 720p 扫描约 1.4 万点 + 每点最多 256 次线性比较，
	 * 会明显卡住解码线程。这里限制到 ~1200 点，判断"有画面/没画面"足够。 */
	const size_t step = h->frame_w > 900 ? 32 : 16;
	const int row_step = h->frame_h > 600 ? 8 : 4;
	int budget = 1200;
	for (int y = 0; y < h->frame_h && budget > 0; y += row_step)
	{
		const BYTE* row = h->frame + (size_t)y * h->frame_w * 4;
		for (int x = 0; x < h->frame_w && budget > 0; x += (int)step)
		{
			budget--;
			UINT32 px;
			memcpy(&px, row + (size_t)x * 4, 4);
			total++;
			if ((px & 0x00FFFFFF) != 0x00FFFFFF)
				nonwhite++;
			int dup = 0;
			for (int i = 0; i < seenCount; i++)
			{
				if (seen[i] == px)
				{
					dup = 1;
					break;
				}
			}
			if (!dup && seenCount < 256)
				seen[seenCount++] = px;
		}
	}
	LeaveCriticalSection(&h->lock);
	out[0] = seenCount;
	out[1] = total > 0 ? (nonwhite * 100) / total : 0;
	out[2] = (int)InterlockedCompareExchange(&h->dvc_rc, 0, 0);
}

/* 接管 / 释放鼠标。
 * 接管：SetFocus + SetCapture + ClipCursor(窗口矩形)，光标出不去。
 * 释放：解除 ClipCursor，鼠标可自由移动；是否转发输入由 input_mode 决定。 */
void rdh_set_input_mode(void* handle, int mode)
{
	rdh_host* h = (rdh_host*)handle;
	if (!h)
		return;

	/* 切换模式（F9 接管/释放等）前先把已按下的键/鼠标键释放掉：
	 * 进入"释放且屏蔽"后 keyup 会被 send_key 丢弃，远端就会卡键。 */
	release_all_input(h, mode == RDH_INPUT_CAPTURED ? "capture on" : "capture off");

	InterlockedExchange(&h->input_mode, (LONG)mode);

	if (mode == RDH_INPUT_CAPTURED)
	{
		if (h->hwnd)
		{
			/* 只用 ClipCursor 把光标限制在画面内，【不要】SetCapture：
			 * 一旦 SetCapture，所有鼠标消息都被这个子窗口截走，
			 * 主界面上的「释放鼠标」等按钮就点不到了，用户会被困在画面里。
			 * 光标既然被裁剪在窗口内，点击自然会落在这个窗口上，不需要捕获。 */
			SetFocus(h->hwnd);
			RECT rc;
			if (GetWindowRect(h->hwnd, &rc))
			{
				ClipCursor(&rc);
				InterlockedExchange(&h->cursor_clipped, 1);
			}
		}
	}
	else
	{
		if (InterlockedExchange(&h->cursor_clipped, 0))
			ClipCursor(NULL);
		if (h->hwnd && GetCapture() == h->hwnd)
			ReleaseCapture();
	}
	rdh_log(h, 2, "input mode -> %s", mode == RDH_INPUT_CAPTURED ? "captured"
	                                                : (mode == RDH_INPUT_RELEASED_PASS
	                                                       ? "released(pass)" : "released(block)"));
}

void rdh_warp_center(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	if (!h || !h->hwnd)
		return;

	RECT rc;
	if (!GetWindowRect(h->hwnd, &rc))
		return;

	SetCursorPos((rc.left + rc.right) / 2, (rc.top + rc.bottom) / 2);
}
int rdh_input_mode(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	return h ? (int)InterlockedCompareExchange(&h->input_mode, 0, 0) : RDH_INPUT_RELEASED_BLOCK;
}

void rdh_disconnect(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	if (!h)
		return;
	release_all_input(h, "disconnect");
	InterlockedExchange(&h->stop, 1);
	if (h->input_event)
		SetEvent(h->input_event);   /* 让 RDP 线程立刻退出等待 */
	/* 线程可能还卡在 freerdp_connect 里：stop 标志要等进了事件循环才看得到，
	 * 而连接阶段最长可阻塞 TcpAckTimeout（已放宽到 30 秒）。不打断它，这里
	 * 就只能干等到超时，之后照样释放 = use-after-free。 */
	if (h->ctx && !InterlockedCompareExchange(&h->thread_done, 0, 0))
		freerdp_abort_connect_context(h->ctx);
	if (!rdh_join_thread(h, 15000))
		rdh_log(h, 3, "RDP 线程 15s 内未退出（连接可能仍在阻塞）");
}

int rdh_destroy(void* handle)
{
	rdh_host* h = (rdh_host*)handle;
	if (!h)
		return 0;
	rdh_disconnect(h);

	/* 线程没退出就绝不释放：宁可让这一次泄漏，也不能 free 掉一个还在跑的
	 * 线程正在使用的 h/ctx/gdi。之前这里无条件释放，正是随机 0xc0000005 的来源。 */
	if (!rdh_join_thread(h, 5000))
	{
		rdh_log(h, 3, "RDP 线程仍未退出，跳过释放以避免 use-after-free");
		/* 返回 1：句柄**没有**被释放，调用方必须保留它，否则这个宿主
		 * （窗口 + 线程 + gdi/ctx）就永远没人能关了。 */
		return 1;
	}
	rdh_release(h);
	return 0;
}
