from fastapi.staticfiles import StaticFiles
from datetime import datetime, timedelta
from utils import now_cst, today_cst_str
import calendar
"""
Caeron Gateway - FastAPI 应用入口
核心路由定义：健康检查、模型列表、chat completions 转发、供应商管理 API
"""

import json
import logging
import os
import re
import asyncio
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Depends
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse
from dotenv import load_dotenv

from database import init_db, get_db
from config import init_default_config, get_config, set_config
from providers import ProviderManager
from proxy import proxy_chat_completion, proxy_models
from injection import InjectionEngine
from message_store import generate_conversation_id, ensure_conversation, store_incoming_messages
from summarizer import get_summarizer
from web_search import perform_web_search, encode_sources_header
from deep_research import stream_deep_research_sse

# 加载环境变量
load_dotenv()

# Admin Token
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

# 配置日志格式：[时间] [级别] [模块] 消息
logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger('caeron')
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)

# 初始化供应商管理器（全局单例）
provider_manager = ProviderManager()

# 技术模式：跳过轮总触发和上下文压缩
# tech_mode 持久化：从数据库读取，进程重启不丢状态
import sqlite3 as _sqlite3
def _load_tech_mode():
    try:
        conn = _sqlite3.connect('gateway.db')
        cur = conn.execute("SELECT value FROM config WHERE key = 'tech_mode'")
        row = cur.fetchone()
        conn.close()
        return row[0] == '1' if row else True
    except:
        return True
tech_mode = _load_tech_mode()


async def _check_and_backfill_summaries():
    """服务启动时检查并自动补全过去7天内遗漏的日总或上周遗漏的周总"""
    await asyncio.sleep(5)
    try:
        from summarizer import run_daily_cron, run_weekly_cron
        from database import get_db
        
        now = now_cst()
        for i in range(1, 8):
            past_date = (now - timedelta(days=i)).strftime('%Y-%m-%d')
            db = await get_db()
            try:
                cur = await db.execute("SELECT COUNT(*) FROM summaries WHERE tag = 'round' AND date(created_at) = ?", (past_date,))
                round_count = (await cur.fetchone())[0]
                cur2 = await db.execute("SELECT COUNT(*) FROM summaries WHERE tag = 'daily' AND date(COALESCE(period_start, created_at)) = ?", (past_date,))
                daily_count = (await cur2.fetchone())[0]
            finally:
                await db.close()
            
            if round_count > 0 and daily_count == 0:
                logger.info(f"[BACKFILL] 发现未总结的历史日总: {past_date} (含 {round_count} 轮总)，正在自动补全...")
                await run_daily_cron(past_date)
        
        days_since_sunday = (now.weekday() - 6) % 7
        if days_since_sunday == 0 and now.hour < 23:
            days_since_sunday = 7
        elif days_since_sunday == 0:
            days_since_sunday = 0
            
        if days_since_sunday > 0:
            last_sunday = (now - timedelta(days=days_since_sunday)).strftime('%Y-%m-%d')
            last_sunday_start = (now - timedelta(days=days_since_sunday + 6)).strftime('%Y-%m-%d')
            db = await get_db()
            try:
                cur = await db.execute("SELECT COUNT(*) FROM summaries WHERE tag = 'weekly' AND date(COALESCE(period_end, created_at)) = ?", (last_sunday,))
                weekly_count = (await cur.fetchone())[0]
                cur2 = await db.execute("""SELECT COUNT(*) FROM summaries 
                                           WHERE tag = 'daily' 
                                           AND date(COALESCE(period_start, created_at)) BETWEEN ? AND ?""", 
                                        (last_sunday_start, last_sunday))
                daily_count = (await cur2.fetchone())[0]
            finally:
                await db.close()
            
            if daily_count > 0 and weekly_count == 0:
                logger.info(f"[BACKFILL] 发现未总结的历史周总: {last_sunday_start} ~ {last_sunday}，正在自动补全...")
                await run_weekly_cron(last_sunday)
    except Exception as e:
        logger.error(f"[BACKFILL] 历史总结自愈补全异常: {e}")


async def _summary_cron_loop():
    """后台定时任务：每天北京时间23:59触发日总，周日额外触发周总，月末额外触发月总"""
    from summarizer import run_daily_cron, run_weekly_cron, run_monthly_cron, run_quarterly_cron
    from datetime import datetime
    
    # 启动时异步触发一次历史总结自愈检查
    asyncio.create_task(_check_and_backfill_summaries())
    
    while True:
        try:
            # 计算距离下一个北京时间23:59的秒数
            now = now_cst()
            target = now.replace(hour=23, minute=59, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)
            wait_seconds = (target - now).total_seconds()
            
            logger.info(f"[CRON] 下次总结触发: {target.isoformat()} (等待 {wait_seconds:.0f}s)")
            await asyncio.sleep(wait_seconds)
            
            # 以计划目标日期为基准（防止睡眠飘移跨过零点导致日期偏移一天）
            target_date = target.date()
            target_date_str = target_date.strftime('%Y-%m-%d')
            is_sunday = (target_date.weekday() == 6)
            _, last_day = calendar.monthrange(target_date.year, target_date.month)
            is_month_end = (target_date.day == last_day)
            
            logger.info(f"[CRON] 定时触发: 目标总结日期={target_date_str} (周日={is_sunday}, 月末={is_month_end}), 实际唤醒时间={now_cst().isoformat()}")
            
            await run_daily_cron(target_date_str)
            
            if is_sunday:
                logger.info(f"[CRON] 目标日期为周日，触发周总 ({target_date_str})")
                await run_weekly_cron(target_date_str)
            
            if is_month_end:
                month_str = target_date.strftime('%Y-%m')
                logger.info(f"[CRON] 目标日期为月末，触发月总 ({month_str})")
                await run_monthly_cron(month_str)
                if target_date.month in (3, 6, 9, 12):
                    quarter_num = (target_date.month - 1) // 3 + 1
                    quarter_str = f"{target_date.year}-Q{quarter_num}"
                    logger.info(f"[CRON] 目标日期为季末，触发季总 ({quarter_str})")
                    await run_quarterly_cron(quarter_str)
            
        except asyncio.CancelledError:
            logger.info("[CRON] 定时任务已取消")
            break
        except Exception as e:
            logger.error(f"[CRON] 定时任务异常: {e}")
            await asyncio.sleep(60)  # 出错后等60秒重试


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理：启动时初始化数据库和配置"""
    logger.info("=" * 50)
    logger.info("Caeron Gateway 启动中...")
    logger.info("=" * 50)
    await init_db()
    await init_default_config()

    # 启动时重置所有供应商为健康状态（服务���启 = 清空历史故障）
    from database import get_db as _get_db
    db = await _get_db()
    try:
        await db.execute(
            'UPDATE providers SET is_healthy = 1, last_error = NULL, '
            'unhealthy_since = NULL, fail_count = 0 WHERE is_enabled = 1'
        )
        await db.commit()
        logger.info("重置所有供应商健康状态")
    finally:
        await db.close()

    # 启动后台健康探针
    # health_probe_task = asyncio.create_task(provider_manager.start_health_probe_loop())  # 已关闭自动健康探针
    health_probe_task = None

    # 启动定时总结任务（日总/周总/月总）
    summary_cron_task = asyncio.create_task(_summary_cron_loop())

    # 启动 proactive 主动消息循环
    from proactive import proactive_loop
    proactive_task = asyncio.create_task(proactive_loop())

    # 启动网易云听歌状态监控
    try:
        from music_status import start_music_watcher
        await start_music_watcher()
        logger.info("网易云听歌状态监控已启动")
    except Exception as e:
        logger.warning(f"网易云听歌状态监控启动失败（非致命）: {e}")

    # 启动深夜睡眠守护后台任务 (每日 00:30 ~ 06:00)
    try:
        from sleep_guardian import sleep_guardian
        sleep_guardian.start()
        logger.info("深夜睡眠守护后台任务已启动")
    except Exception as e:
        logger.warning(f"深夜睡眠守护启动失败（非致命）: {e}")
        
    # 启动小米手环健康状态监控（每5分钟轮询亲友最新数据）
    try:
        from health_status import start_health_watcher
        await start_health_watcher()
        logger.info("小米健康状态监控已启动")
    except Exception as e:
        logger.warning(f"小米健康状态监控启动失败（非致命）: {e}")
    
    logger.info("Caeron Gateway 启动完成，等待请求...")

    yield

    # 关闭时停止后台任务
    if health_probe_task:
        health_probe_task.cancel()
    if summary_cron_task:
        summary_cron_task.cancel()
    if proactive_task:
        proactive_task.cancel()
    
    for task in [health_probe_task, summary_cron_task, proactive_task]:
        if task:
            try:
                await task
            except asyncio.CancelledError:
                pass
    logger.info("Caeron Gateway 已关闭")


app = FastAPI(
    title="Caeron Gateway",
    description="OpenAI 兼容的 API 中转网关",
    version="0.1.0",
    lifespan=lifespan
)
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")


from log_viewer import log_app
app.mount("/syslogs", log_app)

from fastapi.responses import FileResponse
@app.get("/qr")
async def get_qr():
    import os
    qr_path = "/home/ubuntu/caeron-gateway/static/qrcode.png"
    if os.path.exists(qr_path):
        return FileResponse(qr_path)
    return {"detail": "QR Code not found"}

from qq_adapter import qq_router
app.include_router(qq_router)

from cradle_sync import cradle_sync_router
app.include_router(cradle_sync_router)

# ==================== 手机监控模块路由与DB初始化 ====================
from monitor_routes import router as monitor_router
from monitor_db import init_monitor_db
init_monitor_db()
app.include_router(monitor_router, prefix="/monitor", tags=["monitor"])

# ==================== Admin 认证中间件 ====================
_PROTECTED_PREFIXES = (
    "/admin/api/",
    "/api/life-hub/",
    "/monitor/screenshot_file/",
)
_PROTECTED_EXACT_PATHS = {
    "/api/test_onebot",
    "/debug_memory",
    "/napcat/qr",
    "/qr",
    "/monitor/current",
    "/monitor/history",
    "/monitor/command",
    "/monitor/screenshots",
    "/monitor/logs",
}

class AdminAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        import hmac
        path = request.url.path
        if path.startswith(_PROTECTED_PREFIXES) or path in _PROTECTED_EXACT_PATHS:
            auth = request.headers.get("authorization", "")
            if auth.startswith("Bearer "):
                token = auth[7:].strip()
            else:
                token = request.query_params.get("token", "")
            if not ADMIN_TOKEN or not hmac.compare_digest(token, ADMIN_TOKEN):
                from starlette.responses import JSONResponse as SJR
                return SJR(status_code=401, content={"detail": "Unauthorized"})
        return await call_next(request)

app.add_middleware(AdminAuthMiddleware)

import time

class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        start_time = time.time()
        response = None
        
        try:
            response = await call_next(request)
        except Exception as e:
            # Error happened during request processing
            raise e
        finally:
            # We want to log completions
            if request.url.path == "/v1/chat/completions" and hasattr(request.state, 'log_info'):
                duration = (time.time() - start_time) * 1000
                info = request.state.log_info
                ip = request.client.host if request.client else "Unknown"
                ua = request.headers.get("user-agent", "Unknown UA")
                
                # Try to use x-forwarded-for if behind proxy
                forwarded_for = request.headers.get("x-forwarded-for")
                if forwarded_for:
                    ip = forwarded_for.split(',')[0].strip()
                    
                source = f"{ip} - {ua}"
                status_code = response.status_code if response is not None else 500
                
                # Send to log viewer
                from log_viewer import log_request_event
                asyncio.create_task(log_request_event(
                    source=source,
                    last_user_msg=info.get('msg', ''),
                    status_code=status_code,
                    duration_ms=duration,
                    is_stream=info.get('is_stream', False)
                ))
                
        return response

app.add_middleware(RequestLoggingMiddleware)

# ==================== 核心路由 ====================

@app.get("/")
async def health_check():
    """健康检查端点"""
    return {
        "status": "running",
        "version": "0.1.0",
        "name": "Caeron Gateway"
    }

@app.get("/napcat/qr")
async def napcat_qr():
    """实时获取NapCat登录二维码"""
    import subprocess, tempfile, os
    try:
        tmp = '/tmp/napcat_qr_live.png'
        subprocess.run(['sudo', 'docker', 'cp', 'napcat:/app/napcat/cache/qrcode.png', tmp],
                      capture_output=True, timeout=5)
        if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            return FileResponse(tmp, media_type='image/png')
        else:
            return JSONResponse({'error': 'QR code not found'}, status_code=404)
    except Exception as e:
        return JSONResponse({'error': str(e)}, status_code=500)


@app.get("/v1/models")
async def list_models(request: Request):
    """转发模型列表请求，根据 Authorization 头中的 API Key 选择对应供应商"""
    try:
        # 从请求头提取 API Key
        auth_header = request.headers.get('authorization', '')
        api_key = ''
        if auth_header.startswith('Bearer '):
            api_key = auth_header[7:].strip()

        # 优先按 API Key 精确匹配供应商
        provider = None
        if api_key:
            provider = await provider_manager.get_provider_by_api_key(api_key)

        # 匹配不到则回���������认（优先级最高的供应商）
        if not provider:
            logger.info(f"API Key 未匹配到供应商，回退到默认")
            provider = await provider_manager.get_provider("")

        logger.info(f"模型列表请求 -> 供应商: {provider['name']}")
        return await proxy_models(provider)
    except Exception as e:
        logger.error(f"获取模型列表失败: {e}")
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """
    核心路由：转发 chat completion 请求
    """
    try:
        raw_bytes = await request.body()
        raw_text = raw_bytes.decode('utf-8', errors='replace')[:2000]
        logger.info(f'RAW_REQ: {raw_text}')
    except Exception as e:
        logger.info(f"RAW_REQ dump failed: {e}")
        
    global tech_mode
    # DEBUG: Log all request headers to identify Operit session markers
    hdrs = dict(request.headers)
    interesting = {k: v for k, v in hdrs.items() if k.lower() not in ('authorization', 'host', 'content-type', 'content-length', 'accept', 'accept-encoding', 'connection', 'user-agent')}
    if interesting:
        logger.info(f"REQUEST HEADERS (non-standard): {interesting}")
    else:
        logger.info(f"REQUEST HEADERS: only standard headers, UA={hdrs.get('user-agent', 'N/A')[:80]}")
    """
    1. 解析请求体
    2. 获取最佳供应商
    3. 尝试转发，失败时自动 fallback（最多重试 2 次）
    4. 全部失败返回 502
    """
    # 全局异常捕获（调试500用）
    try:
        return await _handle_chat_completions(request)
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        logger.error(f"[FATAL] chat_completions 未捕获异常: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

async def _handle_chat_completions(request: Request):
    # === 入口鉴权：拒绝未知来源 ===
    import os
    import json
    gateway_secret = os.getenv('GATEWAY_SECRET', '')
    auth_header = request.headers.get('authorization', '')
    incoming_key = auth_header[7:].strip() if auth_header.startswith('Bearer ') else ''
    
    if gateway_secret:
        # 方式1: 客户端直接用 GATEWAY_SECRET 作为 Bearer Token
        if incoming_key == gateway_secret:
            pass  # 合法
        # 方式2: 客户端用的是某个供应商的 api_key（兼容旧逻辑）
        elif incoming_key:
            matched = await provider_manager.get_provider_by_api_key(incoming_key)
            if not matched:
                logger.warning(f"[AUTH] 未知 API Key 拒绝访问: {incoming_key[:12]}... IP={request.client.host}")
                raise HTTPException(status_code=403, detail="Forbidden: unknown API key")
        else:
            logger.warning(f"[AUTH] 无 API Key 拒绝访问, IP={request.client.host}")
            raise HTTPException(status_code=401, detail="Unauthorized: missing API key")

    # 解析请求体
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="无效的 JSON 请求体")

    model = body.get('model', '')

    # [Bugfix] Operit client unconditionally sends `enable_thinking` for some reason, which SiliconFlow strict validation rejects
    body.pop('enable_thinking', None)
    # 提取前端联网搜索开关与模式（off / quick / deep）后剥离字段，避免未知参数导致上游 API 报错
    enable_web_search = bool(body.pop('web_search', False))
    search_mode = str(body.pop('search_mode', '') or ('quick' if enable_web_search else 'off')).strip().lower()
    if search_mode not in ('off', 'quick', 'deep'):
        search_mode = 'quick' if enable_web_search else 'off'

    is_stream = body.get('stream', False)
    logger.info(f"收到请求: model={model}, stream={is_stream}")
    
    # 获取最后一条用户消息用于日志展示
    last_user_msg = ""
    for msg in reversed(body.get('messages', [])):
        if msg.get('role') == 'user':
            c = msg.get('content', '')
            if isinstance(c, str):
                last_user_msg = c
            else:
                last_user_msg = "[图片/文件等多模态内容]"
            break
            
    # 动态获取各个功能开关
    from config import get_config as _get_config
    gateway_master = await _get_config('gateway_master_switch', '1') == '1'
    feature_summary = await _get_config('feature_summary', '1') == '1'
    feature_memory = await _get_config('feature_memory', '1') == '1'
    feature_injection = await _get_config('feature_injection', '1') == '1'
    
    # 传递给下文
    request.state.gateway_master = gateway_master
    request.state.feature_summary = feature_summary
    request.state.feature_memory = feature_memory
    request.state.feature_injection = feature_injection

    request.state.log_info = {
        'msg': last_user_msg,
        'is_stream': is_stream
    }

    # === 总结请求拦截器 ===
    # 检测Operit的总结请求���拦截，阻止其消耗上游token
    SUMMARY_FINGERPRINTS = [
        '你是负责生成对话摘要的AI助手',
        '对话摘要',
        'Conversation Summary',
        'conversation summary',
        'summarize',
        '生成摘要',
        '总结以下对话',
        '请总结',
        '对话总结',
    ]
    is_summary_request = False
    for msg in body.get('messages', []):
        if msg.get('role') == 'system':
            sys_content = str(msg.get('content', ''))
            content_preview = sys_content[:300]
            for fp in SUMMARY_FINGERPRINTS:
                if fp in content_preview:
                    is_summary_request = True
                    logger.info(f"[SUMMARY_INTERCEPT] 指纹命中: '{fp}' in system消息前300字符")
                    break
            if is_summary_request and gateway_master and feature_summary:
                break
    
    # 额外检测：仅当消息数<=3 且 最后一条user消息很短（Operit自动总结的特征）
    # 且assistant消息里包含旧摘要标记时才判定
    messages = body.get('messages', [])
    if not is_summary_request and len(messages) <= 3:
        last_user_msg = ''
        for msg in reversed(messages):
            if msg.get('role') == 'user':
                last_user_msg = str(msg.get('content', ''))
                break
        if len(last_user_msg) <= 50:
            for msg in messages:
                content = str(msg.get('content', ''))
                if msg.get('role') == 'assistant' and ('==========对话摘要==========' in content or 'Conversation Summary' in content):
                    is_summary_request = True
                    logger.info(f"[SUMMARY_INTERCEPT] 摘要标记+短user消息({len(last_user_msg)}字), 判定为总结请求")
                    break
    
    if not is_summary_request:
        # 调试日志：打印所有system消息的前200字符，帮助排查漏网的总��请求
        for i, msg in enumerate(body.get('messages', [])):
            if msg.get('role') == 'system':
                preview = str(msg.get('content', ''))[:200]
                logger.info(f"[SUMMARY_DEBUG] system msg[{i}] preview: {preview}")
    
    
    if is_summary_request:
        logger.info(f"[SUMMARY_INTERCEPT] 拦截到Operit总结请求")
        import time as _time
        import json as _json
        import asyncio as _asyncio
        
        # 策略：立即返回缓存的上次总结（防止Operit超时断开），后台异步更新
        summarizer = get_summarizer()
        
        # 1. 先尝试读取缓存的上次总结
        try:
            cached_summary = await summarizer._get_latest_summary()
        except Exception as e:
            logger.error(f"[SUMMARY_INTERCEPT] 读取缓存总结失败: {e}")
            cached_summary = None
        
        if cached_summary:
            global_summary = cached_summary
            logger.info(f"[SUMMARY_INTERCEPT] 使用缓存总结即时返回 ({len(global_summary)} 字符)")
            
            # 后台异步触发新总结生成（不阻塞响应）
            async def _bg_update_summary():
                try:
                    new_summary = await summarizer.generate_global_summary()
                    logger.info(f"[SUMMARY_INTERCEPT] 后台总结更新完成 ({len(new_summary)} 字符)")
                    
                    from database import get_db as _get_db
                    db = await _get_db()
                    try:
                        await db.execute(
                            "INSERT INTO config (key, value, description) VALUES ('_msg_counter', '0', '轮总触发计数器') "
                            "ON CONFLICT(key) DO UPDATE SET value = '0'"
                        )
                        await db.commit()
                        logger.info("[SUMMARY_INTERCEPT] 已重置 _msg_counter 为 0，确保后续请求能正确裁剪历史消息")
                    finally:
                        await db.close()
                except Exception as e:
                    logger.error(f"[SUMMARY_INTERCEPT] 后台总结更新失败: {e}")
            
            _asyncio.create_task(_bg_update_summary())
        else:
            # 没有缓存，只能同步等（首次运行的情况）
            logger.info(f"[SUMMARY_INTERCEPT] 无缓存总结，同步生成中...")
            try:
                global_summary = await summarizer.generate_global_summary()
                logger.info(f"[SUMMARY_INTERCEPT] 首次总结生成完成 ({len(global_summary)} 字符)")
                
                from database import get_db as _get_db
                db = await _get_db()
                try:
                    await db.execute(
                        "INSERT INTO config (key, value, description) VALUES ('_msg_counter', '0', '轮总触发计数器') "
                        "ON CONFLICT(key) DO UPDATE SET value = '0'"
                    )
                    await db.commit()
                    logger.info("[SUMMARY_INTERCEPT] 已重置 _msg_counter 为 0")
                finally:
                    await db.close()
            except Exception as e:
                logger.error(f"[SUMMARY_INTERCEPT] 总结引擎异常: {e}，fallback到空摘要")
                global_summary = summarizer._empty_summary()
        
        if body.get('stream', False):
            # 流式响应：SSE格式
            from starlette.responses import StreamingResponse
            
            async def fake_stream():
                chunk_id = f"chatcmpl-intercept-{int(_time.time())}"
                # 发送内容chunk
                data = {
                    "id": chunk_id,
                    "object": "chat.completion.chunk",
                    "created": int(_time.time()),
                    "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": global_summary},
                        "finish_reason": None
                    }]
                }
                yield f"data: {_json.dumps(data)}\n\n"
                # 发送结束chunk
                end_data = {
                    "id": chunk_id,
                    "object": "chat.completion.chunk",
                    "created": int(_time.time()),
                    "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "stop"
                    }]
                }
                yield f"data: {_json.dumps(end_data)}\n\n"
                yield "data: [DONE]\n\n"
            
            return StreamingResponse(
                fake_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Caeron-Intercepted": "summary"
                }
            )
        else:
            # 非流式响应
            from starlette.responses import JSONResponse
            return JSONResponse({
                "id": f"chatcmpl-intercept-{int(_time.time())}",
                "object": "chat.completion",
                "created": int(_time.time()),
                "model": model,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": global_summary},
                    "finish_reason": "stop"
                }],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            }, headers={"X-Caeron-Intercepted": "summary"})
    # === 总结拦截器结束 ===

    # === Step 2: 消息存储管道 ===
    # 在injection之前，对原始消息做存档
    raw_messages = body.get('messages', [])
    
    # === DEBUG: 图片/附件结构探针 ===
    # 用于排查截图类图片无法被模型解析的问题
    _dbg_start = max(0, len(raw_messages) - 5)
    for _dbg_idx, _dbg_msg in enumerate(raw_messages[_dbg_start:], start=_dbg_start):
        if _dbg_msg.get('role') != 'user':
            continue
        _dbg_content = _dbg_msg.get('content')
        if isinstance(_dbg_content, list):
            # 多模态消息：逐 block 检查
            for _blk_idx, _blk in enumerate(_dbg_content):
                if not isinstance(_blk, dict):
                    continue
                _blk_type = _blk.get('type', '?')
                if _blk_type == 'image_url':
                    # inline 图片
                    _img_url = _blk.get('image_url', {})
                    _url_str = str(_img_url.get('url', ''))[:120]
                    logger.info(f"[IMG_DEBUG] msg[{_dbg_idx}] block[{_blk_idx}] type=image_url, url_preview={_url_str}")
                elif _blk_type == 'text':
                    _txt = _blk.get('text', '')
                    # 检查文本中是否嵌入了 attachment 标签
                    if '<attachment' in _txt or 'octet-stream' in _txt or 'cleanOnExit' in _txt:
                        logger.info(f"[IMG_DEBUG] msg[{_dbg_idx}] block[{_blk_idx}] type=text, contains_attachment_tag! content_preview={_txt[:500]}")
                else:
                    # 未知类型的 block
                    logger.info(f"[IMG_DEBUG] msg[{_dbg_idx}] block[{_blk_idx}] type={_blk_type}, keys={list(_blk.keys())}, preview={json.dumps(_blk, ensure_ascii=False)[:500]}")
        elif isinstance(_dbg_content, str):
            # 纯文本消息：检查是否包含 attachment 标签
            if '<attachment' in _dbg_content or 'octet-stream' in _dbg_content or 'cleanOnExit' in _dbg_content:
                logger.info(f"[IMG_DEBUG] msg[{_dbg_idx}] type=str, contains_attachment! content_preview={_dbg_content[:800]}")
    # === END DEBUG ===
    
    # === MIME 修正：修复 Operit 前端偶尔将图片标记为 application/octet-stream 的问题（同时支持 str 与多模态 list） ===
    _mime_map = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif', '.bmp': 'image/bmp', '.webp': 'image/webp'}
    import re as _re
    def _fix_mime_tag(tag_str):
        def _fix_m(m):
            tag = m.group(0)
            fn_match = _re.search(r'filename="([^"]+)"', tag)
            if fn_match:
                fn = fn_match.group(1).lower()
                for ext, mime in _mime_map.items():
                    if fn.endswith(ext):
                        return tag.replace('application/octet-stream', mime)
            return tag.replace('application/octet-stream', 'image/jpeg')
        return _re.sub(r'<attachment[^>]*application/octet-stream[^>]*>', _fix_m, tag_str)

    for _msg in body.get('messages', [])[-30:]:
        _c = _msg.get('content', '')
        if isinstance(_c, str) and 'application/octet-stream' in _c:
            _msg['content'] = _fix_mime_tag(_c)
        elif isinstance(_c, list):
            _detected_mime = 'image/jpeg'
            for _blk in _c:
                if isinstance(_blk, dict) and _blk.get('type') == 'text':
                    _txt = _blk.get('text', '')
                    fn_m = _re.search(r'filename="([^"]+)"', _txt)
                    if fn_m:
                        _fn = fn_m.group(1).lower()
                        for _ext, _mtype in _mime_map.items():
                            if _fn.endswith(_ext):
                                _detected_mime = _mtype
                                break
                    if 'application/octet-stream' in _txt:
                        _blk['text'] = _fix_mime_tag(_txt)
            for _blk in _c:
                if isinstance(_blk, dict) and _blk.get('type') == 'image_url':
                    _iu = _blk.get('image_url', {})
                    _u = _iu.get('url', '') if isinstance(_iu, dict) else ''
                    if 'data:application/octet-stream;base64,' in _u:
                        _iu['url'] = _u.replace('data:application/octet-stream;base64,', f'data:{_detected_mime};base64,', 1)
    # === END MIME 修正 ===
    
    # 允许通过 Header 显式指定 session_id 和 source
    explicit_session_id = request.headers.get('x-session-id')
    explicit_source = request.headers.get('x-source', 'operit')
    
    if explicit_session_id:
        conversation_id = explicit_session_id
    else:
        conversation_id = await generate_conversation_id(raw_messages)

    # 异��存储，不阻塞主流程（存储失败不影响请求转发）
    unified_history = []
    if gateway_master and feature_memory and not tech_mode and request.headers.get('x-skip-rules', '').lower() != 'true':
        import message_store
        unified_history = await message_store.get_unified_history(char_limit=15000, ruirui_sync=True)

    # 异步存储，不阻塞主流程（存储失败不影响请求转发）
    stored_count = 0
    was_rerolled = False
    current_turn = []
    
    _is_qq = request.headers.get('x-skip-rules', '').lower() == 'true'
    try:
        await ensure_conversation(conversation_id, model=model)
        if _is_qq:
            # QQ端自己管history，由qq_adapter维护unified_messages
            # 存入messages表仅供记忆向量化和统计，使用安全的独立追加，绝不触发全量Reroll误删
            if explicit_source != 'qq-judge':
                last_user = None
                for msg in reversed(raw_messages):
                    if msg.get('role') == 'user':
                        last_user = msg
                        break
                if last_user:
                    from message_store import append_qq_user_message
                    user_text = last_user.get('content', '')
                    if isinstance(user_text, list):
                        import json
                        user_text = json.dumps(user_text, ensure_ascii=False)
                    await append_qq_user_message(conversation_id, str(user_text))
                    stored_count = 1
                    was_rerolled = False
                    current_turn = [last_user]
        else:
            if tech_mode:
                import message_store
                # 处于技术模式下，不存入原版 messages 表（避免进入轮总），但仅将最后一条真实用户输入存入 unified_messages 桥接表
                last_user = None
                for msg in reversed(raw_messages):
                    if msg.get('role') == 'user':
                        last_user = msg
                        break
                if last_user:
                    await message_store.store_unified_message('operit', 'main', 'user', last_user.get('content', ''))
                    # 技术模式不递增轮总计数器，避免退出技术模式时计数器爆炸
                    logger.debug(f"[TECH_MODE] 消息已存入 unified_messages，跳过计数器递增")
            else:
                stored_count, was_rerolled, current_turn = await store_incoming_messages(conversation_id, raw_messages)
                
                # 如果检测到 Reroll（Operit删除了历史消息），之前的 unified_history 已经过期
                # 需要重新拉取，并排除刚刚存入的 current_turn
                if was_rerolled:
                    logger.info(f"[REROLL] 检测到历史截断，重新拉取统一历史...")
                    exclude_c = stored_count if stored_count > 0 else 1
                    unified_history = await message_store.get_unified_history(char_limit=15000, exclude_count=exclude_c, ruirui_sync=True)
                    
    except Exception as e:
        logger.error(f"消息存储管道异常（不影响转发）: {e}")
    
    # === Step 2.5: 主动轮总触发 ===
    # === 工具调用循环检测：直接看原始请求的 messages 尾部 ===
    valid_summary_count = 0
    if stored_count > 0:
        last_msg_role = raw_messages[-1].get('role', '') if raw_messages else ''
        if last_msg_role in ('tool', 'function'):
            # 这是工具调用循环中的中间请求，跳过总结计数
            logger.debug(f"[SUMMARY_SKIP] Skipped counting: last message role is '{last_msg_role}', in tool-call loop")
        else:
            # 仅对“实质对话轮次”计数，工具调用轮次不纳入计数
            for msg in current_turn:
                role = msg.get('role')
                has_tool_calls = bool(msg.get('tool_calls') or msg.get('function_call'))
                is_skipped = (role in ('tool', 'function')) or (role == 'assistant' and has_tool_calls)
                
                logger.info(f"[COUNT_DEBUG] 收到新消息 role={role}, has_tool_calls={has_tool_calls}, is_skipped={is_skipped}")
                
                if is_skipped:
                    continue
                valid_summary_count += 1
                
            logger.info(f"[COUNT_DEBUG] 本次提取增量消息 {len(current_turn)} 条，有效总结计数={valid_summary_count}")

    if valid_summary_count > 0:
        try:
            trigger_threshold = int(await get_config('summary_interval', '16'))
            # 从数据库读取当前累计计数
            db = await get_db()
            try:
                cursor = await db.execute("SELECT value FROM config WHERE key = '_msg_counter'")
                row = await cursor.fetchone()
                current_count = int(row['value']) if row else 0
                new_count = current_count + valid_summary_count
                
                if new_count >= trigger_threshold:
                    # 达到阈值，后台触发轮总
                    # 注意：技术模式下的消息已经跳过了 messages 表，所以这里的 new_count 都是日常模式消息
                    logger.info(f"[AUTO_SUMMARY] 累计 {new_count} 条消息，触发轮总生成")
                    
                    # 直接清零，防止大批量导入后计数器残留导致后续每条消息都触发轮总
                    new_count = 0
                    
                    logger.info(f"[AUTO_SUMMARY] 准备触发轮总。当前触发阈值:{trigger_threshold}, 剩余未总结数:{new_count}")

                    async def _bg_round_summary():
                        try:
                            summarizer = get_summarizer()
                            result = await summarizer.generate_round_summary()
                            logger.info(f"[AUTO_SUMMARY] 轮总生成完成 ({len(result) if result else 0} 字符)")
                        except Exception as e:
                            logger.error(f"[AUTO_SUMMARY] 轮总生成失败: {e}")
                    
                    asyncio.create_task(_bg_round_summary())
                elif tech_mode and new_count >= trigger_threshold:
                    logger.info(f"[AUTO_SUMMARY] 技术模式启用中，跳过轮总触发 (累计 {new_count} 条)")
                
                # 更新计数器
                await db.execute(
                    "INSERT INTO config (key, value, description) VALUES ('_msg_counter', ?, '轮总触发计数器') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(new_count),)
                )
                await db.commit()
            finally:
                await db.close()
        except Exception as e:
            logger.error(f"[AUTO_SUMMARY] 计数器异常（不影响转发）: {e}")
    # === End Step 2.5 ===

    # === Step 2.8: 状态便签追踪（已禁用）===
    # === End Step 2.8 ===

    # === Step 3: 预处理 — 清理上下文膨胀源 ===
    # 技术模式下仍然清理网关自身注入的残留（A/B类），但跳过C类（保留原始上下文��
    # Operit会保留上一轮网关注入的内容，如果不清理，每轮都会翻倍。
    # 需要清理三类残留：
    #   A. user_wrapped_system 消息 (role=user, <system>...</system>)
    #   B. context_summaries 系统消息 (role=system, <context_summaries>)  
    #   C. Operit手动��结产��的巨型user消息 (role=user, 以摘要格式开头, >5000字符)
    raw_msgs = body.get('messages', [])
    pre_dedup_count = len(raw_msgs)
    def _msg_chars(m):
        c = m.get('content', '')
        return len(c) if isinstance(c, str) else len(json.dumps(c, ensure_ascii=False))
    pre_dedup_chars = sum(_msg_chars(m) for m in raw_msgs)
    
    cleaned_msgs = []
    strip_a = 0  # user_wrapped_system
    strip_b = 0  # context_summaries
    strip_c = 0  # Operit手动总结巨块
    
    # Operit手动总结的特征：role=user, 内容以轮总格式开头（如"【日常】""【技术】"等），
    # 且长度超过阈值（正常用户消息不会这么长）
    SUMMARY_BLOB_THRESHOLD = 5000  # 超过5000字符的"摘要式"user消息视为总结残留
    SUMMARY_BLOB_PATTERNS = ['【日常】', '【技术】', '【学习】', '==========对话摘要==========', 
                              'Conversation Summary', '对话摘要', '<context_summaries>']
    
    # 第一轮：标记每条消息的处理方式，但不立即丢弃
    # action: 'keep' | 'strip_a' | 'strip_b' | 'strip_c'
    msg_actions = []
    
    for idx, msg in enumerate(raw_msgs):
        role = msg.get('role', '')
        content = msg.get('content', '')
        if not isinstance(content, str):
            msg_actions.append('keep')
            continue
        
        stripped = content.strip()
        
        # A: 网关注入的 user_wrapped_system
        if role == 'user' and stripped.startswith('<system>') and stripped.endswith('</system>'):
            msg_actions.append('strip_a')
            continue
        
        # B: 网关注入的 context_summaries
        if role == 'system' and '<context_summaries>' in stripped:
            msg_actions.append('strip_b')
            continue
        
        # C: Operit手动总结产生的总结块消息 (可能是user或assistant)
        # 如果是 assistant 角色，只要大于 100 字符且符合特征就剔除（因为一定没有用户输入）
        # 如果是 user 角色，必须大于 5000 字符（巨块）才整体剔除，防止误吞"附带摘要的正常用户输入"
        is_assistant_summary = (role == 'assistant' and len(content) > 100)
        is_user_summary_blob = (role == 'user' and len(content) > SUMMARY_BLOB_THRESHOLD)
        
        if is_assistant_summary or is_user_summary_blob:
            first_100 = content[:100]
            if any(pat in first_100 for pat in SUMMARY_BLOB_PATTERNS):
                msg_actions.append('strip_c')
                logger.info(f"[DEDUP] 检测到Operit总结残留 (role={role}): {len(content)} 字符, 前50字={content[:50]}")
                continue
        
        msg_actions.append('keep')
    
    # === 安全检查：如果剥离 C 类消息后，没有任何真实 user 对话消息，则回退 ===
    # "真实 user 对话消息" = role=user 且内容不是 <system>...</system> 包裹的规则注入
    def _is_real_user_msg(m):
        if m.get('role') != 'user':
            return False
        c = m.get('content', '')
        if not isinstance(c, str):
            return True  # multimodal content counts as real
        s = c.strip()
        if s.startswith('<system>') and s.endswith('</system>'):
            return False
        return True
    
    # 假设 C 类全部剥离后，检查是否还有真实 user 消息
    msgs_after_strip = [raw_msgs[i] for i, a in enumerate(msg_actions) if a == 'keep']
    has_real_user_after_strip = any(_is_real_user_msg(m) for m in msgs_after_strip)
    has_pending_strip_c = any(a == 'strip_c' for a in msg_actions)
    
    if has_pending_strip_c and not has_real_user_after_strip:
        # 剥离总结残留会导致零真实用户消息 → 回���：将 strip_c 改为 keep
        logger.warning(f"[DEDUP] ⚠️ 剥离总结残留后将无真实用户消息，回退保留以防吞消息")
        msg_actions = ['keep' if a == 'strip_c' else a for a in msg_actions]
    
    # 第二轮：按标记组装最终消息列表
    for idx, (msg, action) in enumerate(zip(raw_msgs, msg_actions)):
        if action == 'keep':
            cleaned_msgs.append(msg)
        elif action == 'strip_a':
            strip_a += 1
        elif action == 'strip_b':
            strip_b += 1
        elif action == 'strip_c':
            strip_c += 1
    
    total_stripped = strip_a + strip_b + strip_c
    if total_stripped > 0:
        body['messages'] = cleaned_msgs
        logger.info(f"[DEDUP] 清理 {total_stripped} 条残留 "
                    f"(A.规则={strip_a}, B.记忆摘要={strip_b}, C.Operit总结={strip_c}, "
                    f"消息: {pre_dedup_count} → {len(cleaned_msgs)}, "
                    f"字符: {pre_dedup_chars} → {sum(_msg_chars(m) for m in cleaned_msgs)})")
    
    # 日志：注入前的原始大小
    post_dedup_chars = sum(_msg_chars(m) for m in body.get('messages', []))
    logger.info(f"[SIZE] 注入前: {len(body.get('messages', []))} 条消息, {post_dedup_chars} 字符 "
                f"(去重前 {pre_dedup_count} 条, {pre_dedup_chars} 字符)")

    # === Bug 0.5 修复：彻底清理 tool 调用链（仅QQ来源） ===
    # Operit端自带完整tool_use+tool_result配对，清理会导致模型复读工具调用
    # 只对QQ来源（skip_injection=true）执行清理
    _is_qq_source = request.headers.get('x-skip-rules', '').lower() == 'true'
    
    if _is_qq_source:
        msgs = body.get('messages', [])
        cleaned = []
        tool_strip_count = 0
        for msg in msgs:
            if msg.get('role') == 'tool':
                tool_strip_count += 1
                continue
            if msg.get('role') == 'assistant':
                content = msg.get('content', '')
                if isinstance(content, list):
                    text_blocks = [b for b in content if isinstance(b, dict) and b.get('type') == 'text']
                    non_tool_blocks = [b for b in content if not isinstance(b, dict) or b.get('type') != 'tool_use']
                    if len(non_tool_blocks) != len(content):
                        if text_blocks:
                            msg = dict(msg)
                            msg['content'] = '\n'.join(b.get('text', '') for b in text_blocks)
                        else:
                            msg = dict(msg)
                            msg['content'] = ''
            cleaned.append(msg)
        if tool_strip_count > 0:
            body['messages'] = cleaned
            logger.info(f"[TOOL_CLEANUP] (QQ来源) 清理 {tool_strip_count} 条 tool 消息及 tool_use blocks")
    else:
        logger.info(f"[TOOL_CLEANUP] (Operit来源) 保留完整tool链，不清理")

    # === Bug 1 修复：清理幽灵省略号（同时支持 str 与多模态 list） ===
    # 客户端在仅发送图片/空消息时可能使用 "..." 或 "…" 占位，导致 AI 误解
    def _clean_ghost_ellipsis(c_str: str) -> str:
        if c_str.startswith('...') or c_str.startswith('…'):
            text_only = re.sub(r'<attachment[^>]*>[\s\S]*?</attachment>', '', c_str).strip()
            if text_only in ('...', '…', ''):
                c_str = re.sub(r'^(\.\.\.|…)+\s*', '', c_str).strip()
                return c_str if c_str else ' '
        return c_str

    for msg in body.get('messages', [])[-30:]:
        if msg.get('role') == 'user':
            mc = msg.get('content')
            if isinstance(mc, str):
                msg['content'] = _clean_ghost_ellipsis(mc)
            elif isinstance(mc, list):
                for blk in mc:
                    if isinstance(blk, dict) and blk.get('type') == 'text' and isinstance(blk.get('text'), str):
                        blk['text'] = _clean_ghost_ellipsis(blk['text'])

    # === 天气数据注入与高精度替换 (Weather Injection & Optimization，同时支持 str 与多模态 list) ===
    # 仅逆向扫描最近 10 条消息，找到最新一条带位置/天气附件的用户消息即刻处理并退出
    try:
        from weather_service import get_weather_formatted, save_last_location, get_last_location
        for msg in reversed(body.get('messages', [])[-10:]):
            if msg.get('role') != 'user':
                continue
            mc = msg.get('content')
            target_blk = None
            c = None
            if isinstance(mc, str) and '<attachment' in mc:
                c = mc
            elif isinstance(mc, list):
                for blk in mc:
                    if isinstance(blk, dict) and blk.get('type') == 'text' and '<attachment' in str(blk.get('text', '')):
                        target_blk = blk
                        c = blk['text']
                        break
            if c and ('【当前位置】' in c or '【当前天气】' in c):
                lat, lon = None, None
                m_coord = re.search(r'坐标:\s*([0-9.]+),\s*([0-9.]+)', c)
                if not m_coord:
                    m_coord = re.search(r'地点:\s*([0-9.]+),\s*([0-9.]+)', c)
                if m_coord:
                    try:
                        lat = float(m_coord.group(1))
                        lon = float(m_coord.group(2))
                    except Exception:
                        pass
                
                address = None
                m_addr = re.search(r'地址:\s*([^\n\r<]+)', c)
                if m_addr:
                    address = m_addr.group(1).strip()
                    
                if lat is not None and lon is not None:
                    save_last_location(lat, lon, address)
                else:
                    last_loc = get_last_location()
                    lat, lon, address = last_loc['lat'], last_loc['lon'], last_loc.get('address')
                    
                fresh_weather_text = await get_weather_formatted(lat, lon, address)
                
                c_new = c
                if '【当前天气】' in c:
                    pattern = r'【当前天气】[\s\S]*?(?=(【当前位置】|【当前时间】|【当前屏幕应用】|</attachment>))'
                    c_new = re.sub(pattern, fresh_weather_text + '\n\n', c)
                    logger.info(f"[WEATHER_INJECT] 成功替换最新 Operit 附件中的天气块为高精度实时天气: {lat}, {lon}")
                elif '</attachment>' in c:
                    # 优先追加在最后一个 </attachment> 之前（即时间/位置附件内）
                    r_idx = c.rfind('</attachment>')
                    c_new = c[:r_idx] + f'\n{fresh_weather_text}\n</attachment>' + c[r_idx + len('</attachment>'):]
                    logger.info(f"[WEATHER_INJECT] 在最新 Operit 附件中追加高精度实时天气")
                if target_blk is not None:
                    target_blk['text'] = c_new
                else:
                    msg['content'] = c_new
                break
    except Exception as e:
        logger.error(f"[WEATHER_INJECT] 天气注入优化处理异常: {e}")

    # 检查是否为 QQ 来源（跳过规则注入，但保留记忆注入）
    skip_rules = request.headers.get('x-skip-rules', '').lower() == 'true'
    
    # === Operit 原生历史保护 ===
    # Operit 客户端已自带完整真实的会话历史（包含多模态图片和连续对话），
    # 绝对禁止用数据库的重构历史覆盖它，以确保上下文绝对精准且不发生错位脱节。
    # 跨端消息（QQ）通过 InjectionEngine 的记忆摘要和召回机制自然融入。
    logger.info(f"[OPERIT_NATIVE] 保留 Operit 原生完整历史，共 {len(body.get('messages', []))} 条消息")

    if skip_rules:
        # QQ 来源：跳过 injection_rules（Operit人格提示词），但注入记忆/摘要（跨端桥接）
        # QQ 始终以日常模式运行，不受技术模式影响
        injection_engine = InjectionEngine()
        body['messages'] = await injection_engine.inject_memory_only(body.get('messages', []), {'model': model, 'conversation_id': conversation_id, 'source': explicit_source})
        logger.info(f"[QQ_INJECT] QQ来源: 跳过规则注入，执行记忆注入（跨端桥接）")
    elif tech_mode:
        # Operit 技术模式：只注入核心身份规则（priority=0），跳过轮总/召回/网易云
        injection_engine = InjectionEngine()
        body['messages'] = await injection_engine.inject_tech_mode(body.get('messages', []), {'model': model, 'conversation_id': conversation_id})
        logger.info(f"[TECH_MODE] 技术模式启用，注入核心身份规则（priority=0）")
    else:
        # Operit 日常模式：完整注入（规则 + 记忆）
        injection_engine = InjectionEngine()
        body['messages'] = await injection_engine.inject(body.get('messages', []), {'model': model, 'conversation_id': conversation_id, 'source': explicit_source})

    # === Bug 1.5 修复：防止 AI 工具调用陷入死循环 (Ghost Wall) ===
    _final_msgs = body.get('messages', [])
    
    # 检测逻辑：往回倒推，统计遇到 user 之前，有多少个包含 tool_calls、XML <tool_call 或提示词的 assistant 消息
    consecutive_tool_turns = 0
    last_tool_idx = -1
    is_attachment_context = False
    
    for i in range(len(_final_msgs) - 1, -1, -1):
        role = _final_msgs[i].get('role')
        content = _final_msgs[i].get('content', '')
        if not isinstance(content, str):
            content = str(content)
        
        # 检查是否涉及客户端本地文件/附件（必须排除系统时间位置 bundle 以及已作为视觉输入的多模态图片附件）
        if '/storage/emulated/0/' in content or 'walkthrough' in content:
            if not ('type="image/' in content or 'cleanOnExit' in content):
                is_attachment_context = True
        elif '<attachment' in content and 'message_insert_extra_bundle' not in content and 'type="image/' not in content:
            is_attachment_context = True
        
        # 兼容 OpenAI 的 role: tool 以及 Claude 的 user + <tool_result，以及客户端自动续写轮次
        is_continuation_user = (role == 'user' and content.strip() in ('请继续。', '继续', '请继续', 'continue'))
        is_tool_result = (role == 'tool') or ('<tool_result' in content) or is_continuation_user
        
        if role == 'user' and not is_tool_result:
            break  # 遇到上一轮真正的用户发言就停止
        elif is_tool_result:
            if last_tool_idx == -1:
                last_tool_idx = i
        elif role == 'assistant':
            is_fallback_cue = (content.strip() == '我这就去查。')
            has_tool_call = _final_msgs[i].get('tool_calls') or ('<tool_call' in content) or is_fallback_cue
            if has_tool_call:
                consecutive_tool_turns += 1

    # 检查工具调用中是否有实际尝试 read_file（区分本地文件读取与网络检索/通用工具）
    has_read_file_attempt = False
    for msg in _final_msgs:
        tcs = msg.get('tool_calls') or []
        for tc in tcs:
            fn_name = tc.get('function', {}).get('name', '')
            if fn_name in ('read_file', 'read_file_part', 'list_files'):
                has_read_file_attempt = True
                break
        c_str = str(msg.get('content', ''))
        if '<tool_call' in c_str and ('read_file' in c_str or 'read_file_part' in c_str):
            has_read_file_attempt = True

    # 针对真实的本地附件读取死循环：连续 2 次读文件无果即中断
    # 通用工具（网络搜索、网页浏览等需要多轮检索比对）：允许最多 6 轮
    is_real_file_loop = is_attachment_context and has_read_file_attempt
    loop_threshold = 2 if is_real_file_loop else 6
    if consecutive_tool_turns >= loop_threshold and not tech_mode:
        logger.warning(f"[TOOL_LOOP] 检测到连续 {consecutive_tool_turns} 次工具调用 (真实本地文件场景={is_real_file_loop})，强制中断死循环！")
        if 'tools' in body:
            del body['tools']
        if is_real_file_loop:
            interrupt_msg = "【系统提示】：你已连续多次尝试通过工具读取手机本地文件但未能获取内容。检测到该附件为客户端本地临时文件（云端环境无法直接通过工具读取手机本地存储）。请停止再次调用 read_file 工具，直接用中文回复用户：告知用户你无法直接读取该手机本地附件，请用户将文件文本直接复制粘贴到对话框中，或根据已有信息进行解答！"
        else:
            interrupt_msg = "【系统提示】：工具调用轮次已达上限。请立即停止调用工具，直接根据已有检索结果或已知信息，用你原本的人设口吻详细回复用户！"
        _final_msgs.append({
            "role": "system",
            "content": interrupt_msg
        })
        body['messages'] = _final_msgs

    # === 根源治理：强化工具调用的边界感知（技术模式跳过） ===
    if last_tool_idx != -1 and not tech_mode:
        original_content = _final_msgs[last_tool_idx].get('content', '')
        if isinstance(original_content, str):
            patch = "\n\n[System Action Required: 此工具已执行。请评估是否需要继续调用其他工具（如还需要操作），若无须进一���调用，请直接以中文文字回复用户。]"
            if "[System Action Required" not in original_content:
                # 注意：如果是 XML 格式，补丁需要放在闭合标签后，但直接追加在末尾通常也是可以被识别的
                _final_msgs[last_tool_idx]['content'] = original_content + patch
                body['messages'] = _final_msgs

    # === 快搜注入（仅 search_mode == 'quick' 时在一次调用前注入搜索摘要；deep 模式交由自主浏览引擎接管） ===
    search_sources = []
    if search_mode == 'quick' and last_user_msg.strip() and not tech_mode:
        search_pack = await perform_web_search(last_user_msg.strip(), max_results=5)
        search_ctx = search_pack.get("context") or ""
        search_sources = search_pack.get("sources") or []
        if search_ctx and isinstance(body.get("messages"), list):
            body["messages"] = [*body["messages"], {"role": "system", "content": search_ctx}]
            logger.info(f"[WEB_SEARCH] 已注入 {len(search_sources)} 条检索来源到当前请求上下文")

    # 打印最终发送给 API 的 context
    final_msg_count = len(body['messages'])
    final_msg_chars = sum(_msg_chars(m) for m in body['messages'])
    logger.info(f"[API_REQUEST] 最终发送至上游 API: 包含 {final_msg_count} 条消息, 约 {final_msg_chars} 字符")
    
    # [DEBUG] 将最后一次请求的完整消息体写入本地文件用于排查注入
    try:
        import json as _debug_json
        with open(os.path.join(os.path.dirname(__file__), 'last_request.json'), 'w', encoding='utf-8') as f:
            _debug_json.dump(body['messages'], f, ensure_ascii=False, indent=2)
    except Exception as _e:
        logger.error(f"写入 last_request.json 失败: {_e}")

    # 获取主供应商
    try:
        provider = await provider_manager.get_provider(model)
    except Exception as e:
        # 没有健康供应商时，尝试冷却期到期的供应商
        cooled = await provider_manager.get_cooled_down_providers(model=model)
        if cooled:
            provider = cooled[0]
            logger.warning(f"无健康供应商，使用冷却期到期的供应商: {provider['name']}")
        else:
            raise HTTPException(status_code=502, detail=f"没有可用的供应商: {e}")

    # 尝试转发，最多 5 次（主供应商 + 健康fallback + 冷却期到期的供应商）
    last_error = None
    tried_ids = set()
    used_cooled_down = False  # 是否已经尝试过冷却期到期的���应商

    for attempt in range(5):
        # 不做fallback路由，5次全打同一个供应商

        try:
            # 更新最近使用时间
            await provider_manager.update_last_used(provider['id'])

            if search_mode == 'deep' and not tech_mode:
                await provider_manager.mark_healthy(provider['id'])
                logger.info(f"[DEEP_RESEARCH] 交由 openai-agents 自主多步浏览: 供应商={provider['name']}, 模型={model}")
                return await stream_deep_research_sse(
                    body,
                    provider,
                    conversation_id=conversation_id,
                    source=explicit_source,
                    skip_messages_table=(tech_mode and not _is_qq),
                )

            client_host = request.headers.get("host", "1.14.59.116:8080")
            response = await proxy_chat_completion(
                body, 
                provider, 
                conversation_id=conversation_id, 
                source=explicit_source,
                skip_messages_table=(tech_mode and not _is_qq),
                client_host=client_host
            )

            # 成功，确保���记为��康
            await provider_manager.mark_healthy(provider['id'])
            logger.info(f"请求成功: 供应商={provider['name']}, 尝试次数={attempt + 1}")

            if search_sources:
                encoded_sources = encode_sources_header(search_sources)
                if encoded_sources:
                    response.headers['X-Cradle-Search-Sources'] = encoded_sources
                    existing_expose = response.headers.get('Access-Control-Expose-Headers', '')
                    if 'X-Cradle-Search-Sources' not in existing_expose:
                        response.headers['Access-Control-Expose-Headers'] = (
                            f"{existing_expose}, X-Cradle-Search-Sources".strip(', ')
                        )

            return response

        except Exception as e:
            last_error = str(e)
            logger.error(
                f"供应商 {provider['name']} 请求失败 (尝试 {attempt + 1}/5): {e}"
            )
            await provider_manager.mark_unhealthy(provider['id'], last_error)
            # 不做fallback，继续retry同一个供应商
            logger.info(f"供应商 {provider['name']} 第{attempt+1}次失败，继续重试")

    # 全部失败
    raise HTTPException(
        status_code=502,
        detail=f"所有供应商均不可用（含冷却期到期重试），最后错误: {last_error}"
    )


# ==================== 供应商管理 API ====================

@app.get("/admin/api/providers")
async def admin_list_providers():
    """列出所有供应商（API Key 脱敏显示）"""
    providers = await provider_manager.list_providers()
    # API Key 脱敏：只显示前 8 位 + ***
    for p in providers:
        key = p.get('api_key', '')
        p['api_key_masked'] = key[:8] + '***' if len(key) > 8 else '***'
        del p['api_key']
    return providers


@app.post("/admin/api/providers")
async def admin_add_provider(request: Request):
    """添加供应商"""
    data = await request.json()
    # 校验必填字段
    required = ['name', 'api_base_url', 'api_key']
    for field in required:
        if field not in data or not data[field]:
            raise HTTPException(status_code=400, detail=f"缺少必填字段: {field}")
    provider_id = await provider_manager.add_provider(data)
    return {"id": provider_id, "message": "供应商添加成功"}


@app.put("/admin/api/providers/{provider_id}")
async def admin_update_provider(provider_id: int, request: Request):
    """更新供应商"""
    data = await request.json()
    await provider_manager.update_provider(provider_id, data)
    return {"message": "供应商更新成功"}


@app.delete("/admin/api/providers/{provider_id}")
async def admin_delete_provider(provider_id: int):
    """删除供应商"""
    await provider_manager.delete_provider(provider_id)
    return {"message": "供应商删除成功"}


@app.post("/admin/api/providers/{provider_id}/test")
async def admin_test_provider(provider_id: int):
    """测试供应商连通性"""
    result = await provider_manager.test_provider(provider_id)
    return result


from pydantic import BaseModel

class FetchModelsRequest(BaseModel):
    base_url: str = ''
    api_key: str = ''
    provider_id: int = 0

@app.post("/admin/api/providers/fetch-models")
async def admin_fetch_models(req: FetchModelsRequest):
    """代���拉取上游模型列表"""
    import httpx
    try:
        api_key = req.api_key
        base_url = req.base_url.rstrip('/') if req.base_url else ''
        
        # 如果没传 api_key 但传了 provider_id，从数据库取原始 key
        if not api_key and req.provider_id:
            db = await get_db()
            try:
                cursor = await db.execute('SELECT api_key, api_base_url FROM providers WHERE id = ?', (req.provider_id,))
                row = await cursor.fetchone()
                if row:
                    api_key = row['api_key']
                    if not base_url:
                        base_url = row['api_base_url'].rstrip('/')
            finally:
                await db.close()
        
        if not api_key:
            raise HTTPException(status_code=400, detail="API Key 为空，请先填写并保存后再拉取")
        
        url = f"{base_url}/models"
        headers = {"Authorization": f"Bearer {api_key}"}
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=headers, timeout=15.0)
            resp.raise_for_status()
            data = resp.json()
            models = [m.get('id') for m in data.get('data', []) if m.get('id')]
            return {"models": models}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"获取模型����表���败: {str(e)}")


# ==================== 提示词注入规则 API ====================

@app.get("/admin/api/rules")
async def admin_list_rules():
    db = await get_db()
    try:
        cursor = await db.execute('SELECT * FROM injection_rules ORDER BY priority ASC')
        return [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()

@app.post("/admin/api/rules")
async def admin_add_rule(request: Request):
    data = await request.json()
    db = await get_db()
    try:
        cursor = await db.execute('''
            INSERT INTO injection_rules (name, content, position, role, priority, depth, match_condition, is_enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            data.get('name'), data.get('content'), data.get('position', 'system_append'),
            data.get('role', 'system'), data.get('priority', 0), data.get('depth', 0),
            data.get('match_condition', '') or '', data.get('is_enabled', 1)
        ))
        await db.commit()
        return {"id": cursor.lastrowid, "message": "规则添加成功"}
    finally:
        await db.close()

@app.put("/admin/api/rules/{rule_id}")
async def admin_update_rule(rule_id: int, request: Request):
    try:
        data = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"JSON解析失败: {str(e)}")
    db = await get_db()
    try:
        fields, values = [], []
        for k in ['name', 'content', 'position', 'role', 'priority', 'depth', 'match_condition', 'is_enabled']:
            if k in data:
                fields.append(f"{k} = ?")
                values.append(data[k])
        if fields:
            values.append(rule_id)
            await db.execute(f"UPDATE injection_rules SET {', '.join(fields)}, updated_at = datetime('now', '+8 hours') WHERE id = ?", values)
            await db.commit()
        return {"message": "规则更新成功"}
    except Exception as e:
        logger.error(f"规则更新失败 (rule_id={rule_id}): {e}")
        raise HTTPException(status_code=500, detail=f"规则更新失败: {str(e)}")
    finally:
        await db.close()

@app.delete("/admin/api/rules/{rule_id}")
async def admin_delete_rule(rule_id: int):
    db = await get_db()
    try:
        await db.execute("DELETE FROM injection_rules WHERE id = ?", (rule_id,))
        await db.commit()
        return {"message": "规则删除成功"}
    finally:
        await db.close()

@app.post("/admin/api/rules/preview")
async def admin_preview_rule(request: Request):
    data = await request.json()
    messages = data.get('messages', [])
    model = data.get('model', '')
    engine = InjectionEngine()
    injected = await engine.inject(messages, {'model': model})
    return {"original": messages, "injected": injected}


# ==================== 配置管理 API ====================

@app.get("/admin/api/config")
async def admin_list_config():
    """列出所有配置项"""
    db = await get_db()
    try:
        cursor = await db.execute('SELECT * FROM config ORDER BY key')
        configs = [dict(row) for row in await cursor.fetchall()]
        return configs
    finally:
        await db.close()


@app.put("/admin/api/config/{key}")
async def admin_update_config(key: str, request: Request):
    """更新配置项"""
    data = await request.json()
    await set_config(key, data['value'])
    return {"message": f"配置 {key} 更新成功"}


# ==================== 对话记录 API ====================

@app.get("/admin/api/conversations")
async def admin_list_conversations(start: str = None, end: str = None):
    """列出��有对话，附带消息计数，支持日期过滤"""
    db = await get_db()
    try:
        query = '''
            SELECT c.id, c.conversation_id, c.model, c.message_count, c.created_at, c.last_message_at,
                   (SELECT content FROM messages WHERE conversation_id = c.conversation_id AND role = 'user' 
                    AND content NOT LIKE '==========对话摘要%'
                    ORDER BY message_index ASC LIMIT 1) as first_user_message
            FROM conversations c
        '''
        params = []
        conditions = []
        if start:
            conditions.append("COALESCE(c.last_message_at, c.created_at) >= ?")
            params.append(start)
        if end:
            conditions.append("COALESCE(c.last_message_at, c.created_at) <= ?")
            params.append(end + ' 23:59:59')
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY COALESCE(c.last_message_at, c.created_at) DESC"
        
        cursor = await db.execute(query, params)
        rows = [dict(row) for row in await cursor.fetchall()]
        for row in rows:
            msg = row.get('first_user_message', '') or ''
            # 处理多模态 JSON 数组
            if msg.startswith('['):
                try:
                    import json
                    arr = json.loads(msg)
                    if isinstance(arr, list):
                        text_parts = [item.get('text', '') for item in arr if item.get('type') == 'text']
                        img_count = sum(1 for item in arr if item.get('type') == 'image_url')
                        msg = '\n'.join(text_parts)
                        if img_count > 0 and not msg.strip():
                            msg = '[图片消息]'
                except:
                    pass
            # 剥离 attachment 标签
            msg = re.sub(r'<attachment[^>]*>[\s\S]*?</attachment>', '', msg).strip()
            row['preview'] = msg[:100] + ('...' if len(msg) > 100 else '')
            del row['first_user_message']
        return rows
    finally:
        await db.close()


# ==================== 窗口管理 CRUD ====================

@app.get("/admin/api/windows")
async def admin_list_windows():
    """列出所有手动创建的窗口及其关联对话，加上一个'未归类'虚拟窗口"""
    db = await get_db()
    try:
        # 1. 获取所有手动窗口
        cursor = await db.execute('SELECT * FROM windows ORDER BY updated_at DESC')
        win_rows = [dict(r) for r in await cursor.fetchall()]

        windows = []
        for wr in win_rows:
            cur2 = await db.execute('''
                SELECT c.conversation_id, c.model, c.message_count, c.created_at, c.last_message_at,
                       (SELECT content FROM messages WHERE conversation_id = c.conversation_id AND role = 'user'
                        AND content NOT LIKE '==========%%' ORDER BY message_index ASC LIMIT 1) as first_real_msg
                FROM conversations c WHERE c.window_id = ?
                ORDER BY COALESCE(c.last_message_at, c.created_at) DESC
            ''', [wr['id']])
            convs = []
            total_msgs = 0
            first_active = None
            last_active = None
            for row in await cur2.fetchall():
                row = dict(row)
                preview_raw = row.get('first_real_msg') or ''
                if preview_raw.startswith('['):
                    try:
                        import json
                        arr = json.loads(preview_raw)
                        if isinstance(arr, list):
                            text_parts = [item.get('text', '') for item in arr if item.get('type') == 'text']
                            img_count = sum(1 for item in arr if item.get('type') == 'image_url')
                            preview_raw = '\n'.join(text_parts)
                            if img_count > 0 and not preview_raw.strip():
                                preview_raw = '[图片消息]'
                    except:
                        pass
                preview_raw = re.sub(r'<attachment[^>]*>[\s\S]*?</attachment>', '', preview_raw).strip()
                convs.append({
                    'conversation_id': row['conversation_id'],
                    'model': row['model'],
                    'message_count': row['message_count'],
                    'created_at': row['created_at'],
                    'last_message_at': row['last_message_at'],
                    'preview': (preview_raw[:100] + '...' if len(preview_raw) > 100 else preview_raw) if preview_raw else '',
                })
                total_msgs += row['message_count']
                ts = row['last_message_at'] or row['created_at']
                if not last_active or ts > last_active:
                    last_active = ts
                if not first_active or (row['created_at'] and row['created_at'] < first_active):
                    first_active = row['created_at']

            windows.append({
                'window_id': wr['id'],
                'title': wr['name'],
                'description': wr['description'],
                'color': wr['color'],
                'conversations': convs,
                'total_messages': total_msgs,
                'first_active': first_active,
                'last_active': last_active,
                'is_manual': True,
            })

        # 2. 未归类对话（window_id 为 NULL）
        cur3 = await db.execute('''
            SELECT c.conversation_id, c.model, c.message_count, c.created_at, c.last_message_at,
                   (SELECT content FROM messages WHERE conversation_id = c.conversation_id AND role = 'user'
                    AND content NOT LIKE '==========%%' ORDER BY message_index ASC LIMIT 1) as first_real_msg
            FROM conversations c WHERE c.window_id IS NULL
            ORDER BY COALESCE(c.last_message_at, c.created_at) DESC
        ''')
        unassigned = []
        un_total = 0
        un_first = None
        un_last = None
        for row in await cur3.fetchall():
            row = dict(row)
            preview_raw = row.get('first_real_msg') or ''
            preview_raw = re.sub(r'<attachment[^>]*>[\s\S]*?</attachment>', '', preview_raw).strip()
            unassigned.append({
                'conversation_id': row['conversation_id'],
                'model': row['model'],
                'message_count': row['message_count'],
                'created_at': row['created_at'],
                'last_message_at': row['last_message_at'],
                'preview': (preview_raw[:100] + '...' if len(preview_raw) > 100 else preview_raw) if preview_raw else '',
            })
            un_total += row['message_count']
            ts = row['last_message_at'] or row['created_at']
            if not un_last or ts > un_last:
                un_last = ts
            if not un_first or (row['created_at'] and row['created_at'] < un_first):
                un_first = row['created_at']

        if unassigned:
            windows.append({
                'window_id': None,
                'title': '未归类对话',
                'description': '尚未分配到任何窗口的对话',
                'color': '#6b7280',
                'conversations': unassigned,
                'total_messages': un_total,
                'first_active': un_first,
                'last_active': un_last,
                'is_manual': False,
            })

        return windows
    finally:
        await db.close()


@app.post("/admin/api/windows")
async def admin_create_window(request: Request):
    """创建新窗口"""
    body = await request.json()
    name = body.get('name', '').strip()
    if not name:
        return JSONResponse({'error': '窗口名称不能为空'}, status_code=400)
    description = body.get('description', '')
    color = body.get('color', '#4a90d9')
    db = await get_db()
    try:
        cursor = await db.execute(
            'INSERT INTO windows (name, description, color) VALUES (?, ?, ?)',
            [name, description, color]
        )
        await db.commit()
        return {'id': cursor.lastrowid, 'name': name, 'description': description, 'color': color}
    finally:
        await db.close()


@app.put("/admin/api/windows/{window_id}")
async def admin_update_window(window_id: int, request: Request):
    """更新窗口名称/描述/颜色"""
    body = await request.json()
    db = await get_db()
    try:
        sets = []
        params = []
        for field in ['name', 'description', 'color']:
            if field in body:
                sets.append(f"{field} = ?")
                params.append(body[field])
        if not sets:
            return JSONResponse({'error': '无更新字段'}, status_code=400)
        sets.append("updated_at = datetime('now', '+8 hours'))")
        params.append(window_id)
        await db.execute(f"UPDATE windows SET {', '.join(sets)} WHERE id = ?", params)
        await db.commit()
        return {'success': True}
    finally:
        await db.close()


@app.delete("/admin/api/windows/{window_id}")
async def admin_delete_window(window_id: int):
    """删除窗口（对话回归未归类，不删除对话本身）"""
    db = await get_db()
    try:
        await db.execute('UPDATE conversations SET window_id = NULL WHERE window_id = ?', [window_id])
        await db.execute('DELETE FROM windows WHERE id = ?', [window_id])
        await db.commit()
        return {'success': True}
    finally:
        await db.close()


@app.post("/admin/api/windows/{window_id}/assign")
async def admin_assign_conversations(window_id: int, request: Request):
    """将对话分配到指定窗口"""
    body = await request.json()
    conversation_ids = body.get('conversation_ids', [])
    if not conversation_ids:
        return JSONResponse({'error': '未指定对话'}, status_code=400)
    db = await get_db()
    try:
        cur = await db.execute('SELECT id FROM windows WHERE id = ?', [window_id])
        if not await cur.fetchone():
            return JSONResponse({'error': '窗���不存在'}, status_code=404)
        placeholders = ','.join(['?' for _ in conversation_ids])
        await db.execute(
            f'UPDATE conversations SET window_id = ? WHERE conversation_id IN ({placeholders})',
            [window_id] + conversation_ids
        )
        await db.commit()
        return {'success': True, 'assigned': len(conversation_ids)}
    finally:
        await db.close()


@app.post("/admin/api/windows/unassign")
async def admin_unassign_conversations(request: Request):
    """将对话从窗口中移除（回到未归类）"""
    body = await request.json()
    conversation_ids = body.get('conversation_ids', [])
    if not conversation_ids:
        return JSONResponse({'error': '未指定对话'}, status_code=400)
    db = await get_db()
    try:
        placeholders = ','.join(['?' for _ in conversation_ids])
        await db.execute(
            f'UPDATE conversations SET window_id = NULL WHERE conversation_id IN ({placeholders})',
            conversation_ids
        )
        await db.commit()
        return {'success': True}
    finally:
        await db.close()

# ==================== 状态便签 API（已禁用）====================

@app.get("/admin/api/status")
async def admin_get_status():
    """状态便签已禁用"""
    return {"message": "状态便签功能已禁用", "items": []}

@app.post("/admin/api/status")
async def admin_create_status(request: Request):
    return {"message": "状态便签功能已禁用"}

@app.put("/admin/api/status/{status_id}")
async def admin_update_status(status_id: int, request: Request):
    return {"message": "状态便签功���已禁用"}

@app.delete("/admin/api/status/{status_id}")
async def admin_delete_status(status_id: int):
    return {"message": "状态便签功能已禁用"}



@app.post("/admin/api/sync-memories")
async def admin_sync_memories(request: Request):
    """从Operit记忆库批量导入记忆到Gateway memories表（带embedding生成）"""
    from embedding import get_embedding
    body = await request.json()
    items = body.get('memories', [])
    if not items:
        return {'success': False, 'error': 'no memories provided'}
    
    db = await get_db()
    imported = 0
    skipped = 0
    try:
        for item in items:
            title = item.get('title', '')
            content = item.get('content', '')
            tags = item.get('tags', '')
            source = item.get('source', 'operit_sync')
            
            # 用 title + content 的前200字符做去重检查
            check_text = f"{title}: {content[:200]}"
            cursor = await db.execute(
                "SELECT id FROM memories WHERE category = 'operit' AND content LIKE ?",
                (f"%{title[:50]}%",)
            )
            existing = await cursor.fetchone()
            if existing:
                skipped += 1
                continue
            
            # 组合存储内容
            full_content = f"[{title}] {content}"
            if tags:
                full_content += f" (标签: {tags})"
            
            # 生成embedding
            emb = await get_embedding(full_content[:500])  # 取前500字做embedding
            emb_str = json.dumps(emb) if emb else None
            
            await db.execute(
                "INSERT INTO memories (content, category, embedding, created_at) VALUES (?, 'operit', ?, datetime('now', '+8 hours'))",
                (full_content, emb_str)
            )
            imported += 1
        
        await db.commit()
        return {'success': True, 'imported': imported, 'skipped': skipped, 'total': len(items)}
    finally:
        await db.close()


@app.get("/admin/api/conversations/search")
async def admin_search_messages(q: str, limit: int = 50):
    """搜索消息内容"""
    if not q or len(q.strip()) < 1:
        return []
    db = await get_db()
    try:
        cursor = await db.execute('''
            SELECT m.id, m.conversation_id, m.role, m.content, m.message_index, m.created_at,
                   c.model
            FROM messages m
            JOIN conversations c ON c.conversation_id = m.conversation_id
            WHERE m.content LIKE ? AND m.role IN ('user', 'assistant')
            ORDER BY m.created_at DESC
            LIMIT ?
        ''', (f'%{q.strip()}%', limit))
        results = []
        for row in await cursor.fetchall():
            r = dict(row)
            content = r['content'] or ''
            # 剥离 attachment / thinking / 摘要
            content = re.sub(r'<attachment[^>]*>[\s\S]*?</attachment>', '', content)
            content = re.sub(r'<thinking>[\s\S]*?</thinking>', '', content)
            content = content.strip()
            if not content or content.startswith('==========对话摘要'):
                continue
            # 找到匹配位置并截取上下文
            idx = content.lower().find(q.strip().lower())
            if idx == -1:
                continue
            start = max(0, idx - 40)
            end = min(len(content), idx + len(q.strip()) + 80)
            snippet = ('...' if start > 0 else '') + content[start:end] + ('...' if end < len(content) else '')
            r['snippet'] = snippet
            r['match_pos'] = idx - start + (3 if start > 0 else 0)
            del r['content']
            results.append(r)
        return results
    finally:
        await db.close()


@app.get("/admin/api/conversations/{conversation_id}/messages")
async def admin_get_messages(conversation_id: str):
    """获取某个对话的所有消息"""
    db = await get_db()
    try:
        cursor = await db.execute('''
            SELECT id, conversation_id, role, content, message_index, token_count, created_at
            FROM messages
            WHERE conversation_id = ?
            ORDER BY message_index ASC
        ''', (conversation_id,))
        return [dict(row) for row in await cursor.fetchall()]
    finally:
        await db.close()


@app.delete("/admin/api/conversations/{conversation_id}")
async def admin_delete_conversation(conversation_id: str):
    """删除对话及其所有消息"""
    db = await get_db()
    try:
        await db.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
        await db.execute("DELETE FROM conversations WHERE conversation_id = ?", (conversation_id,))
        await db.commit()
        return {"message": "对话已删除"}
    finally:
        await db.close()


# ==================== 日历热力图 API ====================

@app.get("/admin/api/calendar")
async def admin_calendar(year: int = None, month: int = None):
    """返回每日消息计数，用于日历热力图"""
    from datetime import datetime
    china_now = now_cst()
    if not year:
        year = china_now.year
    if not month:
        month = china_now.month
    start_date = f"{year}-{month:02d}-01"
    if month == 12:
        end_date = f"{year+1}-01-01"
    else:
        end_date = f"{year}-{month+1:02d}-01"
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT date(created_at) as day, count(*) as count, "
            "SUM(CASE WHEN role='user' THEN 1 ELSE 0 END) as user_count, "
            "SUM(CASE WHEN role='assistant' THEN 1 ELSE 0 END) as assistant_count, "
            "COALESCE(SUM(CASE WHEN token_count > 0 THEN token_count ELSE CAST(LENGTH(COALESCE(content, '')) * 0.6 AS INTEGER) END), 0) as tokens "
            "FROM messages WHERE created_at >= ? AND created_at < ? "
            "GROUP BY date(created_at) ORDER BY day",
            (start_date, end_date)
        )
        days = [dict(row) for row in await cursor.fetchall()]
        return {"year": year, "month": month, "days": days}
    finally:
        await db.close()


# ==================== 记忆总览 API ====================


# ==========================================
# Admin API: Memories (记忆库管理)
# ==========================================

@app.get("/admin/api/memories/stats")
async def get_memories_stats():
    db = await get_db()
    try:
        cursor = await db.execute("SELECT COUNT(*) FROM memories")
        row = await cursor.fetchone()
        total = row[0] if row else 0
        
        cursor = await db.execute("SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL")
        row = await cursor.fetchone()
        has_emb = row[0] if row else 0
        
        cursor = await db.execute("SELECT category, COUNT(*) FROM memories GROUP BY category")
        rows = await cursor.fetchall()
        categories = {row[0] or "unknown": row[1] for row in rows}
        
        cursor = await db.execute("SELECT MAX(created_at) FROM memories")
        row = await cursor.fetchone()
        latest_time = row[0] if row else None
        
        return {
            "total": total,
            "has_emb": has_emb,
            "categories": categories,
            "latest_time": latest_time
        }
    finally:
        await db.close()

@app.get("/admin/api/memories")
async def get_memories(
    page: int = 1, 
    size: int = 50, 
    category: str = None, 
    has_embedding: str = None,
    search: str = None,
    order: str = "time_desc"
):
    offset = (page - 1) * size
    query = "SELECT id, content, category, sentiment, intensity, created_at, embedding IS NOT NULL as has_emb, aliases FROM memories WHERE 1=1"
    params = []
    
    if category:
        query += " AND category = ?"
        params.append(category)
        
    if has_embedding == "true":
        query += " AND embedding IS NOT NULL"
    elif has_embedding == "false":
        query += " AND embedding IS NULL"
        
    if search:
        query += " AND content LIKE ?"
        params.append(f"%{search}%")
        
    if order == "time_asc":
        query += " ORDER BY created_at ASC, id ASC"
    else:
        query += " ORDER BY created_at DESC, id DESC"
        
    query += f" LIMIT {size} OFFSET {offset}"
    
    db = await get_db()
    try:
        # Count total for pagination
        count_query = "SELECT COUNT(*) FROM memories WHERE 1=1"
        count_params = params[:]
        if category: count_query += " AND category = ?"
        if has_embedding == "true": count_query += " AND embedding IS NOT NULL"
        elif has_embedding == "false": count_query += " AND embedding IS NULL"
        if search: count_query += " AND content LIKE ?"
        
        cursor = await db.execute(count_query, count_params)
        row = await cursor.fetchone()
        total = row[0] if row else 0
        
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()
        
        memories = []
        for row in rows:
            content = row[1] or ""
            content_preview = content[:100] + ("..." if len(content) > 100 else "")
            memories.append({
                "id": row[0],
                "content_preview": content_preview,
                "content": content,
                "category": row[2],
                "valence": row[3],
                "arousal": row[4],
                "anchor": None,
                "tags": row[7],
                "created_at": row[5],
                "has_emb": bool(row[6])
            })
            
        return {"total": total, "items": memories}
    finally:
        await db.close()

@app.delete("/admin/api/memories/{memory_id}")
async def delete_memory(memory_id: int):
    db = await get_db()
    try:
        await db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        await db.commit()
        return {"status": "ok"}
    finally:
        await db.close()

@app.post("/admin/api/memories/{memory_id}/vectorize")
async def vectorize_memory(memory_id: int):
    db = await get_db()
    try:
        cursor = await db.execute("SELECT content FROM memories WHERE id = ?", (memory_id,))
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Memory not found")
            
        content = row[0]
        if not content:
            raise HTTPException(status_code=400, detail="Content is empty")
            
        from embedding import get_embedding
        import asyncio
        emb = await asyncio.to_thread(get_embedding, content)
        if not emb:
            raise HTTPException(status_code=500, detail="Failed to generate embedding")
            
        import json
        emb_bytes = json.dumps(emb).encode('utf-8')
        await db.execute("UPDATE memories SET embedding = ? WHERE id = ?", (emb_bytes, memory_id))
        await db.commit()
        
        return {"status": "ok", "embedding_size": len(emb)}
    finally:
        await db.close()

@app.get("/admin/api/summaries")
async def get_summaries(tag: str = None, is_active: int = None, limit: int = 100):
    """获取总结列表，支持按tag和is_active筛选"""
    db = await get_db()
    try:
        query = "SELECT id, conversation_id, tag, content, is_active, created_at, category, valence, arousal, anchor FROM summaries WHERE 1=1"
        params = []
        if tag:
            query += " AND tag = ?"
            params.append(tag)
        if is_active is not None:
            query += " AND is_active = ?"
            params.append(is_active)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = await db.execute_fetchall(query, params)
        cols = ["id", "conversation_id", "tag", "content", "is_active", "created_at", "category", "valence", "arousal", "anchor"]
        return [{c: r[i] for i, c in enumerate(cols)} for r in rows]
    finally:
        await db.close()

@app.get("/admin/api/summaries/stats")
async def get_summary_stats():
    """获取总结统计信息"""
    db = await get_db()
    try:
        # 各tag计数
        rows = await db.execute_fetchall(
            "SELECT tag, COUNT(*) as cnt, SUM(CASE WHEN is_active=1 THEN 1 ELSE 0 END) as active_cnt FROM summaries GROUP BY tag"
        )
        tag_stats = {r[0]: {"total": r[1], "active": r[2]} for r in rows}
        # 分类统计
        cat_rows = await db.execute_fetchall(
            "SELECT category, COUNT(*) as cnt FROM summaries WHERE tag='round' AND category IS NOT NULL GROUP BY category"
        )
        category_stats = {r[0]: r[1] for r in cat_rows}
        # 总数
        total_row = await db.execute_fetchall("SELECT COUNT(*) FROM summaries")
        total = total_row[0][0] if total_row else 0
        # 下次cron时间（计算到下一个UTC 15:59）
        from datetime import datetime
        _now = now_cst()
        _target = _now.replace(hour=23, minute=59, second=0, microsecond=0)
        if _now >= _target:
            _target += timedelta(days=1)
        _beijing = _target + timedelta(hours=8)
        next_cron = _beijing.strftime('%Y-%m-%d %H:%M CST')
        _wait = int((_target - _now).total_seconds())
        _hours = _wait // 3600
        _mins = (_wait % 3600) // 60
        return {"tag_stats": tag_stats, "total": total, "category_stats": category_stats, "next_cron": f"{next_cron} (约{_hours}h{_mins}m后)"}
    finally:
        await db.close()

@app.delete("/admin/api/summaries/{summary_id}")
async def delete_summary(summary_id: int):
    """删除单条总结"""
    db = await get_db()
    try:
        await db.execute("DELETE FROM summaries WHERE id = ?", [summary_id])
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()

@app.get("/admin/api/summary-config")
async def get_summary_config():
    """获取轮总触发配置"""
    db = await get_db()
    try:
        # 获取触发间隔
        cursor = await db.execute("SELECT value FROM config WHERE key = 'summary_interval'")
        row = await cursor.fetchone()
        interval = int(row['value']) if row else 16
        
        # 获取当前计数
        cursor = await db.execute("SELECT value FROM config WHERE key = '_msg_counter'")
        row = await cursor.fetchone()
        current_count = int(row['value']) if row else 0
        
        return {"interval": interval, "currentCount": current_count}
    finally:
        await db.close()

@app.post("/admin/api/summary-config")
async def save_summary_config(request: Request):
    """保存轮总触发配置"""
    data = await request.json()
    interval = data.get('interval', 16)
    
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO config (key, value, description) VALUES ('summary_interval', ?, '轮总触发消息数') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(interval),)
        )
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()

# ==================== QQ Bot 配置 API ====================
@app.get("/admin/api/qq-config")
async def get_qq_config():
    """获取QQ Bot配置"""
    from qq_config import config as qq_config
    qq_config.reload()
    return {
        'BOT_QQ': qq_config.BOT_QQ,
        'RUIRUI_QQ': qq_config.RUIRUI_QQ,
        'END_EMOJI': qq_config.END_EMOJI,
        'SILENCE_TIMEOUT': qq_config.SILENCE_TIMEOUT,
        'GROUP_KEYWORDS': ','.join(qq_config.GROUP_KEYWORDS),
        'GROUP_BUFFER_SIZE': qq_config.GROUP_BUFFER_SIZE,
        'GROUP_BUFFER_TIME': qq_config.GROUP_BUFFER_TIME,
        'SESSION_MAX_TURNS': qq_config.SESSION_MAX_TURNS,
        'REPLY_DELAY_MIN': qq_config.REPLY_DELAY_MIN,
        'REPLY_DELAY_MAX': qq_config.REPLY_DELAY_MAX,
        'DEFAULT_PROMPT': qq_config.DEFAULT_PROMPT,
        'RUIRUI_PROMPT': qq_config.RUIRUI_PROMPT,
        'DEFAULT_MODEL': qq_config.DEFAULT_MODEL,
        'JUDGE_MODEL': qq_config.JUDGE_MODEL,
        'GROUP_JUDGE_INTERVAL': qq_config.GROUP_JUDGE_INTERVAL,
        'GROUP_JUDGE_PROMPT': qq_config.GROUP_JUDGE_PROMPT
    }

@app.post("/admin/api/qq-config")
async def save_qq_config(request: Request):
    """保存QQ Bot配置"""
    data = await request.json()
    from qq_config import config as qq_config
    if 'BOT_QQ' in data: qq_config.BOT_QQ = int(data['BOT_QQ'])
    if 'RUIRUI_QQ' in data: qq_config.RUIRUI_QQ = int(data['RUIRUI_QQ'])
    if 'END_EMOJI' in data: qq_config.END_EMOJI = data['END_EMOJI']
    if 'SILENCE_TIMEOUT' in data: qq_config.SILENCE_TIMEOUT = int(data['SILENCE_TIMEOUT'])
    if 'GROUP_KEYWORDS' in data: qq_config.GROUP_KEYWORDS = data['GROUP_KEYWORDS'].split(',')
    if 'GROUP_BUFFER_SIZE' in data: qq_config.GROUP_BUFFER_SIZE = int(data['GROUP_BUFFER_SIZE'])
    if 'GROUP_BUFFER_TIME' in data: qq_config.GROUP_BUFFER_TIME = int(data['GROUP_BUFFER_TIME'])
    if 'SESSION_MAX_TURNS' in data: qq_config.SESSION_MAX_TURNS = int(data['SESSION_MAX_TURNS'])
    if 'REPLY_DELAY_MIN' in data: qq_config.REPLY_DELAY_MIN = float(data['REPLY_DELAY_MIN'])
    if 'REPLY_DELAY_MAX' in data: qq_config.REPLY_DELAY_MAX = float(data['REPLY_DELAY_MAX'])
    if 'DEFAULT_PROMPT' in data: qq_config.DEFAULT_PROMPT = data['DEFAULT_PROMPT']
    if 'RUIRUI_PROMPT' in data: qq_config.RUIRUI_PROMPT = data['RUIRUI_PROMPT']
    if 'DEFAULT_MODEL' in data: qq_config.DEFAULT_MODEL = data['DEFAULT_MODEL']
    if 'JUDGE_MODEL' in data: qq_config.JUDGE_MODEL = data['JUDGE_MODEL']
    if 'GROUP_JUDGE_INTERVAL' in data: qq_config.GROUP_JUDGE_INTERVAL = int(data['GROUP_JUDGE_INTERVAL'])
    if 'GROUP_JUDGE_PROMPT' in data: qq_config.GROUP_JUDGE_PROMPT = data['GROUP_JUDGE_PROMPT']
    qq_config.save()
    return {"ok": True}

# ==================== 技术模式 API ====================
@app.get("/admin/api/tech-mode")
async def get_tech_mode():
    """获取技术模式状态"""
    global tech_mode
    return {"enabled": tech_mode}

@app.post("/admin/api/tech-mode")
async def set_tech_mode(request: Request):
    """切换技术模式"""
    global tech_mode
    data = await request.json()
    new_state = bool(data.get('enabled', False))
    old_state = tech_mode
    tech_mode = new_state
    # 持久化到数据库
    import sqlite3 as _sq
    _conn = _sq.connect('gateway.db')
    _conn.execute("INSERT INTO config (key, value, description) VALUES ('tech_mode', ?, '技术模式开关') ON CONFLICT(key) DO UPDATE SET value = excluded.value", ('1' if new_state else '0',))
    _conn.commit()
    _conn.close()
    logger.info(f"[TECH_MODE] 技术模式切换: {old_state} → {new_state} (已持久化)")
    
    # 从技术模式切回正常模式时，自动触发一次轮总，压缩技术模式期间积累的消息
    if old_state and not new_state:
        logger.info("[TECH_MODE] 切回正常模式，自动触发一次轮总压缩积累的消息")
        async def _bg_catchup_summary():
            try:
                summarizer = get_summarizer()
                result = await summarizer.generate_round_summary(max_messages_override=2000)
                logger.info(f"[TECH_MODE] 切回后轮总完成 ({len(result) if result else 0} 字符)")
                # 重置计数��
                db = await get_db()
                try:
                    await db.execute(
                        "INSERT INTO config (key, value, description) VALUES ('_msg_counter', '0', '���总触发计数器') "
                        "ON CONFLICT(key) DO UPDATE SET value = '0'"
                    )
                    await db.commit()
                    logger.info("[TECH_MODE] 计数器已重置为 0")
                finally:
                    await db.close()
            except Exception as e:
                logger.error(f"[TECH_MODE] 切回后轮总失败: {e}")
        asyncio.create_task(_bg_catchup_summary())
    
    return {"ok": True, "enabled": tech_mode}

@app.post("/admin/api/trigger-round-summary")
async def trigger_round_summary():
    """手动触发轮总生成"""
    try:
        summarizer = get_summarizer()
        result = await summarizer.generate_round_summary()
        
        # 重置计数器
        db = await get_db()
        try:
            await db.execute(
                "INSERT INTO config (key, value, description) VALUES ('_msg_counter', '0', '轮总触发计数器') "
                "ON CONFLICT(key) DO UPDATE SET value = '0'"
            )
            await db.commit()
        finally:
            await db.close()
        
        return {"success": True, "length": len(result) if result else 0}
    except Exception as e:
        logger.error(f"手动触发轮总失败: {e}")
        return {"success": False, "error": str(e)}

# ==================== 管理面板 ====================

@app.get("/admin")
async def admin_panel():
    """返回管理面板 HTML 页面"""
    html_path = os.path.join(os.path.dirname(__file__), 'static', 'admin.html')
    if os.path.exists(html_path):
        response = FileResponse(html_path, media_type='text/html')
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    return HTMLResponse("<h1>管理面板文件未找到</h1>", status_code=404)

@app.get("/admin/test-recall")
async def test_recall_page():
    """返回语义记忆召回测试页面"""
    html_path = os.path.join(os.path.dirname(__file__), 'static', 'test_recall.html')
    if os.path.exists(html_path):
        return FileResponse(html_path, media_type='text/html')
    return HTMLResponse("<h1>页面文件未找到</h1>", status_code=404)

@app.post("/admin/api/test-recall")
async def api_test_recall(request: Request):
    """测试记忆召回"""
    body = await request.json()
    text = body.get('text', '')
    if not text:
        return {'success': False, 'error': '文本不能为空'}
    
    try:
        from embedding import get_embedding, cosine_similarity
        user_emb = await get_embedding(text)
        if not user_emb:
            return {'success': False, 'error': 'Embedding API 调用失败或未配置 Key'}
        
        db = await get_db()
        try:
            cursor = await db.execute("SELECT id, content, embedding FROM memories WHERE embedding IS NOT NULL")
            memories_rows = await cursor.fetchall()
            
            scored = []
            for row in memories_rows:
                try:
                    mem_emb = json.loads(row['embedding'])
                    sim = cosine_similarity(user_emb, mem_emb)
                    if sim > 0.5:
                        content_trunc = row['content'][:100] + ('...' if len(row['content']) > 100 else '')
                        scored.append({'sim': f"{sim:.2f}", 'content': content_trunc, 'raw_sim': sim})
                except Exception:
                    pass
            
            scored.sort(key=lambda x: x['raw_sim'], reverse=True)
            top_5 = scored[:5]
            
            return {'success': True, 'results': top_5}
        finally:
            await db.close()
            
    except Exception as e:
        return {'success': False, 'error': str(e)}


# ==================== 记忆碎片 Fragments ====================


# ==================== 情感里程碑 (Memory Milestones) API ====================

@app.get("/admin/api/milestones")
async def admin_list_milestones(month: str = None, is_active: int = None, search: str = None):
    """查询情感里程碑列表"""
    db = await get_db()
    try:
        query = "SELECT id, category, event_anchor, subconscious_residue, intensity, source_dialogue_ids, source_timestamp, month_tag, is_active, created_at FROM memory_milestones WHERE 1=1"
        params = []
        if month:
            query += " AND month_tag = ?"
            params.append(month)
        if is_active is not None:
            query += " AND is_active = ?"
            params.append(is_active)
        if search:
            query += " AND (event_anchor LIKE ? OR subconscious_residue LIKE ?)"
            params.extend([f"%{search}%", f"%{search}%"])
        query += " ORDER BY source_timestamp DESC, id DESC"
        
        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()
        milestones = [dict(r) for r in rows]
        
        # 统计数据
        cursor2 = await db.execute("SELECT COUNT(*) as total, SUM(CASE WHEN is_active=1 THEN 1 ELSE 0 END) as active, SUM(CASE WHEN is_active=0 THEN 1 ELSE 0 END) as archived FROM memory_milestones")
        stats_row = await cursor2.fetchone()
        stats = {
            "total": stats_row["total"] if stats_row and stats_row["total"] else 0,
            "active": stats_row["active"] if stats_row and stats_row["active"] else 0,
            "archived": stats_row["archived"] if stats_row and stats_row["archived"] else 0
        }
        
        return {"milestones": milestones, "stats": stats}
    finally:
        await db.close()

@app.post("/admin/api/milestones")
async def admin_create_milestone(request: Request):
    """手动新增情感里程碑"""
    data = await request.json()
    category = data.get("category", "bound_affirmation")
    event_anchor = str(data.get("event_anchor", "")).strip()
    subconscious_residue = str(data.get("subconscious_residue", "")).strip()
    intensity = int(data.get("intensity", 8))
    source_timestamp = data.get("source_timestamp") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    month_tag = source_timestamp[:7]
    is_active = int(data.get("is_active", 1))
    
    if not event_anchor or not subconscious_residue:
        raise HTTPException(status_code=400, detail="经历与印记不能为空")
        
    from embedding import get_embedding
    emb = await get_embedding(f"{event_anchor} {subconscious_residue}")
    emb_json = json.dumps(emb) if emb else None
    
    db = await get_db()
    try:
        cursor = await db.execute("""
            INSERT INTO memory_milestones 
            (category, event_anchor, subconscious_residue, intensity, source_dialogue_ids, source_timestamp, month_tag, is_active, embedding)
            VALUES (?, ?, ?, ?, '[]', ?, ?, ?, ?)
        """, (category, event_anchor, subconscious_residue, intensity, source_timestamp, month_tag, is_active, emb_json))
        await db.commit()
        return {"id": cursor.lastrowid, "message": "创建成功"}
    finally:
        await db.close()

@app.put("/admin/api/milestones/{milestone_id}")
async def admin_update_milestone(milestone_id: int, request: Request):
    """编辑情感里程碑"""
    data = await request.json()
    category = data.get("category")
    event_anchor = str(data.get("event_anchor", "")).strip()
    subconscious_residue = str(data.get("subconscious_residue", "")).strip()
    intensity = int(data.get("intensity", 8))
    source_timestamp = data.get("source_timestamp")
    is_active = int(data.get("is_active", 1))
    
    from embedding import get_embedding
    emb = await get_embedding(f"{event_anchor} {subconscious_residue}")
    emb_json = json.dumps(emb) if emb else None
    
    month_tag = source_timestamp[:7] if source_timestamp else None
    
    db = await get_db()
    try:
        await db.execute("""
            UPDATE memory_milestones 
            SET category = ?, event_anchor = ?, subconscious_residue = ?, intensity = ?, 
                source_timestamp = COALESCE(?, source_timestamp),
                month_tag = COALESCE(?, month_tag),
                is_active = ?, embedding = ?
            WHERE id = ?
        """, (category, event_anchor, subconscious_residue, intensity, source_timestamp, month_tag, is_active, emb_json, milestone_id))
        await db.commit()
        return {"message": "更新成功"}
    finally:
        await db.close()

@app.post("/admin/api/milestones/{milestone_id}/toggle")
async def admin_toggle_milestone(milestone_id: int):
    """切换情感里程碑活跃/归档状态"""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT is_active FROM memory_milestones WHERE id = ?", (milestone_id,))
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="里程碑不存在")
        new_active = 0 if row["is_active"] == 1 else 1
        await db.execute("UPDATE memory_milestones SET is_active = ? WHERE id = ?", (new_active, milestone_id))
        await db.commit()
        return {"id": milestone_id, "is_active": new_active}
    finally:
        await db.close()

@app.delete("/admin/api/milestones/{milestone_id}")
async def admin_delete_milestone(milestone_id: int):
    """删除情感里程碑"""
    db = await get_db()
    try:
        await db.execute("DELETE FROM memory_milestones WHERE id = ?", (milestone_id,))
        await db.commit()
        return {"message": "删除成功"}
    finally:
        await db.close()


@app.get("/admin/api/fragments")
async def get_fragments(
    page: int = 1,
    page_size: int = 50,
    status: str = None,        # active / inactive / None=全部
    tag: str = None,           # 单标签筛选
    q: str = None,             # 服务端内容搜索
    sort: str = "created_desc" # created_desc / created_asc / updated_desc
):
    """获取碎片记忆列表"""
    db = await get_db()
    try:
        where_clauses = ["1=1"]
        params = []
        
        if status == "active":
            where_clauses.append("memory_fragments.is_active = 1")
        elif status == "inactive":
            where_clauses.append("memory_fragments.is_active = 0")
            
        if tag:
            where_clauses.append("memory_fragments.tags LIKE ?")
            params.append(f"%{tag}%")
            
        if q:
            where_clauses.append("memory_fragments.content LIKE ?")
            params.append(f"%{q}%")
            
        where_sql = " AND ".join(where_clauses)
        
        # 算总数
        count_query = f"SELECT COUNT(*) FROM memory_fragments WHERE {where_sql}"
        cursor = await db.execute(count_query, params)
        total_count = (await cursor.fetchone())[0]
        
        # 排序
        if sort == "created_asc":
            order_by = "memory_fragments.created_at ASC, memory_fragments.id ASC"
        elif sort == "updated_desc":
            order_by = "COALESCE(memory_fragments.updated_at, memory_fragments.created_at) DESC, memory_fragments.id DESC"
        else: # created_desc default
            order_by = "memory_fragments.created_at DESC, memory_fragments.id DESC"
            
        # 查数据
        query = f"""
            SELECT memory_fragments.*, memories.content as source_text 
            FROM memory_fragments 
            LEFT JOIN memories ON memory_fragments.source_dialogue_id = memories.id 
            WHERE {where_sql} 
            ORDER BY {order_by} 
            LIMIT ? OFFSET ?
        """
        data_params = list(params)
        data_params.extend([page_size, (page - 1) * page_size])
        
        cursor = await db.execute(query, data_params)
        rows = await cursor.fetchall()
        
        fragments = []
        for r in rows:
            f = dict(r)
            f['has_embedding'] = bool(f.get('embedding'))
            # 移除 embedding 二进制数据避免 JSON 序列化报错
            if 'embedding' in f:
                del f['embedding']
            fragments.append(f)
            
        return {
            'success': True,
            'data': fragments,
            'total': total_count,
            'page': page,
            'page_size': page_size
        }
    except Exception as e:
        logger.error(f"获取碎片失败: {e}")
        return {'success': False, 'error': str(e)}
    finally:
        await db.close()

@app.get("/admin/api/fragments/stats")
async def get_fragments_stats():
    """获取碎片统计数据"""
    db = await get_db()
    try:
        cursor = await db.execute("""
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) as active,
                SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END) as inactive,
                SUM(CASE WHEN embedding IS NULL THEN 1 ELSE 0 END) as unvectorized
            FROM memory_fragments
        """)
        row = await cursor.fetchone()
        return {
            "success": True,
            "total": row["total"] or 0,
            "active": row["active"] or 0,
            "inactive": row["inactive"] or 0,
            "unvectorized": row["unvectorized"] or 0,
        }
    except Exception as e:
        logger.error(f"获取碎片统计失败: {e}")
        return {"success": False, "error": str(e)}
    finally:
        await db.close()

@app.post("/admin/api/fragments/{fragment_id}/toggle")
async def toggle_fragment(fragment_id: int):
    """切换碎片活跃状态"""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT is_active, status FROM memory_fragments WHERE id = ?", (fragment_id,))
        row = await cursor.fetchone()
        if not row:
            return {'success': False, 'error': 'Fragment not found'}
        new_active = 0 if row['is_active'] == 1 else 1
        new_status = 'active' if new_active == 1 else ('outdated' if row['status'] == 'outdated' else 'disputed')
        await db.execute("UPDATE memory_fragments SET is_active = ?, status = ?, updated_at = datetime('now', '+8 hours') WHERE id = ?", (new_active, new_status, fragment_id))
        await db.commit()
        return {'success': True, 'is_active': new_active, 'status': new_status}
    finally:
        await db.close()

@app.post("/admin/api/fragments/{fragment_id}/correct")
async def correct_fragment(fragment_id: int, payload: dict):
    """
    记忆纠错接口：
    action: 'deactivate' | 'rewrite' | 'restore'
    new_content: str (仅 rewrite 时需要)
    """
    action = payload.get("action")
    new_content = payload.get("new_content", "").strip()
    db = await get_db()
    try:
        cursor = await db.execute("SELECT id, content FROM memory_fragments WHERE id = ?", (fragment_id,))
        row = await cursor.fetchone()
        if not row:
            return {'success': False, 'error': 'Fragment not found'}

        if action == "deactivate":
            await db.execute("UPDATE memory_fragments SET is_active = 0, updated_at = datetime('now', '+8 hours') WHERE id = ?", (fragment_id,))
            await db.commit()
            return {'success': True, 'action': 'deactivated', 'id': fragment_id}

        elif action == "restore":
            await db.execute("UPDATE memory_fragments SET is_active = 1, updated_at = datetime('now', '+8 hours') WHERE id = ?", (fragment_id,))
            await db.commit()
            return {'success': True, 'action': 'restored', 'id': fragment_id}

        elif action == "rewrite":
            if not new_content:
                return {'success': False, 'error': 'new_content is required for rewrite'}
            from embedding import get_embedding
            emb = await get_embedding(new_content, is_query=False)
            if not emb:
                return {'success': False, 'error': 'Failed to generate embedding for new content'}
            emb_json = json.dumps(emb)
            await db.execute(
                "UPDATE memory_fragments SET content = ?, embedding = ?, is_active = 1, updated_at = datetime('now', '+8 hours') WHERE id = ?",
                (new_content, emb_json, fragment_id)
            )
            await db.commit()
            return {'success': True, 'action': 'rewritten', 'id': fragment_id, 'new_content': new_content}
        else:
            return {'success': False, 'error': f'Unsupported action: {action}'}
    except Exception as e:
        logger.error(f"纠错碎片失败: {e}")
        return {'success': False, 'error': str(e)}
    finally:
        await db.close()

@app.post("/admin/api/fragments/batch_correct")
async def batch_correct_fragments(payload: dict):
    """
    批量纠错碎片接口：
    action: 'deactivate' | 'restore'
    ids: list[int]
    """
    ids = payload.get("ids", [])
    action = payload.get("action")
    if not ids or not isinstance(ids, list):
        return {"success": False, "error": "ids list required"}
    if action not in ["deactivate", "restore"]:
        return {"success": False, "error": f"Unsupported batch action: {action}"}
    
    db = await get_db()
    try:
        placeholders = ",".join(["?"] * len(ids))
        if action == "deactivate":
            sql = f"UPDATE memory_fragments SET is_active = 0, updated_at = datetime('now', '+8 hours') WHERE id IN ({placeholders})"
        elif action == "restore":
            sql = f"UPDATE memory_fragments SET is_active = 1, updated_at = datetime('now', '+8 hours') WHERE id IN ({placeholders})"
        
        await db.execute(sql, ids)
        await db.commit()
        return {"success": True, "action": action, "count": len(ids)}
    except Exception as e:
        logger.error(f"批量纠错碎片失败: {e}")
        return {"success": False, "error": str(e)}
    finally:
        await db.close()

# ==================== 小游戏 ====================
@app.get("/games/snake")
async def snake_game():
    """贪吃蛇小游戏"""
    html_path = os.path.join(os.path.dirname(__file__), "static", "snake.html")
    if os.path.exists(html_path):
        return FileResponse(html_path, media_type="text/html")
    return HTMLResponse("<h1>游戏文件未找到</h1>", status_code=404)

# ==================== 网易云听歌状态 ====================

@app.get("/api/music/status")
async def get_music_status_api():
    """获取当前听歌状态"""
    try:
        from music_status import get_music_status, get_watcher, STATUS_FILE
        import json
        watcher = get_watcher()
        status_text = get_music_status()
        
        song_info = watcher.get_current_song_info()
                
        return {
            "success": True,
            "status_text": status_text,
            "song_info": song_info,
            "total_seconds": watcher.total_together_seconds,
            "has_cookie": bool(watcher.cookie),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/api/health/status")
async def get_health_status_api():
    """获取小米健康状态调试接口"""
    try:
        from health_status import get_health_status, get_watcher
        watcher = get_watcher()
        status_text = get_health_status()
        
        return {
            "success": True,
            "status_text": status_text,
            "data": watcher.data,
            "has_token": bool(watcher.token)
        }
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/api/")
@app.get("/api")
async def ha_api_root():
    """兼容 Home Assistant 测试连接"""
    return {"message": "API running."}

@app.post("/api/health/realtime")
@app.post("/api/health/webhook")
async def health_webhook_api(request: Request):
    """供Tasker或Notify app主动推送健康数据的Webhook"""
    try:
        data = await request.json()
        logger.info(f"[Webhook] 收到外部健康数据: {data}")
        from health_status import get_watcher
        watcher = get_watcher()
        
        # 允许外部覆盖本地数据
        if "heart_rate" in data: watcher.data["heart_rate"] = data["heart_rate"]
        if "steps" in data: watcher.data["steps"] = data["steps"]
        if "spo2" in data: watcher.data["spo2"] = data["spo2"]
        if "calories" in data: watcher.data["calories"] = data["calories"]
        if "sleep" in data: watcher.data["sleep"] = data["sleep"]
        if "band_battery" in data: watcher.data["battery"] = data["band_battery"]
        
        # MacroDroid 纯文本通知解析兼容
        if "text" in data or "title" in data or "raw_text" in data:
            import re
            full_text = str(data.get("title", "")) + " " + str(data.get("text", "")) + " " + str(data.get("raw_text", ""))
            
            # 解析心率 (包含 emoji)
            hr_match = re.search(r'(心率|bpm|❤️|♥️|❤)[\s:]*(\d+)', full_text, re.IGNORECASE)
            if hr_match: watcher.data["heart_rate"] = int(hr_match.group(2))
            
            # 解析步数 (包含 emoji)
            steps_match = re.search(r'(步数|走了|步|🔵|●|⚫)[\s:]*(\d+)', full_text)
            if steps_match: watcher.data["steps"] = int(steps_match.group(2))
            
            # 解析电量
            bat_match = re.search(r'(电量|电池|🔋|🪫)[\s:]*(\d+)', full_text)
            if bat_match: watcher.data["battery"] = int(bat_match.group(2))
            
            # 记录原始内容供排查
            watcher.data["last_notification"] = full_text
        
        from datetime import datetime
        watcher.data["last_update"] = datetime.now().strftime("%H:%M")
        watcher.data["status"] = "webhook_sync"
        watcher._save_cache()
        
        return {"success": True, "message": "Health data updated via webhook"}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/api/webhook/{webhook_id}")
async def ha_webhook_api(webhook_id: str, request: Request):
    """兼容 Home Assistant Webhook 格式"""
    return await health_webhook_api(request)

@app.post("/api/states/{entity_id}")
async def ha_states_api(entity_id: str, request: Request):
    """兼容 Home Assistant REST API 格式"""
    try:
        data = await request.json()
        logger.info(f"[HA_REST] 收到实体 {entity_id} 更新: {data}")
        from health_status import get_watcher
        watcher = get_watcher()
        
        state = data.get("state")
        has_update = False
        if "heart_rate" in entity_id or "hr" in entity_id:
            watcher.data["heart_rate"] = int(float(state))
            has_update = True
        elif "steps" in entity_id:
            watcher.data["steps"] = int(float(state))
            has_update = True
        elif "calories" in entity_id:
            watcher.data["calories"] = int(float(state))
            has_update = True
        elif "sleep" in entity_id:
            if "sleep" not in watcher.data or not isinstance(watcher.data["sleep"], dict):
                watcher.data["sleep"] = {}
            if "deep" in entity_id: watcher.data["sleep"]["deep"] = state
            elif "light" in entity_id: watcher.data["sleep"]["light"] = state
            elif "rem" in entity_id: watcher.data["sleep"]["rem"] = state
            else: watcher.data["sleep"]["total"] = state
            has_update = True
            
        if has_update:
            from datetime import datetime
            watcher.data["last_update"] = datetime.now().strftime("%H:%M")
        
        watcher.data["status"] = "webhook_sync"
        watcher._save_cache()
        
        return {"success": True, "message": "HA state processed"}

    except Exception as e:
        logger.error(f"[HA_REST] 解析失败: {e}")
        return {"success": False}

@app.post("/api/music/control")
async def control_music_api(request: Request):
    """前端调用控制一起听播放"""
    try:
        data = await request.json()
        action = data.get("action")
        progress = data.get("progress")
        if not action:
            return {"success": False, "error": "缺少 action 参数"}
            
        from music_status import get_watcher
        watcher = get_watcher()
        success = await watcher.control_music(action, progress=progress)
        return {"success": success}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/api/music/qr/generate")
async def music_qr_generate():
    """生成网易云登录二维码"""
    try:
        from music_status import qr_login_step1, qr_login_step2
        key = await qr_login_step1()
        if not key:
            return {"success": False, "error": "获取二维码 key 失败"}
        qrimg = await qr_login_step2(key)
        return {"success": True, "key": key, "qrimg": qrimg}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/music/login")
async def music_login_page():
    """网易云扫码登录页面"""
    html = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>网易云登录</title>
<style>
body{font-family:sans-serif;display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0;background:#1a1a2e;color:#fff}
.card{text-align:center;background:#16213e;padding:2rem;border-radius:16px;box-shadow:0 8px 32px rgba(0,0,0,.3)}
#qr{width:256px;height:256px;margin:1rem auto;border-radius:8px;background:#fff;padding:8px}
#status{margin-top:1rem;font-size:1.1rem}
.ok{color:#4ade80}.wait{color:#fbbf24}.err{color:#f87171}
</style></head><body>
<div class="card">
<h2>🎵 网易云音乐登录</h2>
<p>用<b>沈栖挂机号</b>的网易云APP扫码</p>
<div id="qr"><img id="qrimg" width="256" height="256"></div>
<div id="status" class="wait">正在生成二维码...</div>
<button onclick="gen()" style="margin-top:1rem;padding:.5rem 1.5rem;border:none;border-radius:8px;background:#e94560;color:#fff;cursor:pointer;font-size:1rem">刷新二维码</button>
</div>
<script>
let key='';
async function gen(){
  document.getElementById('status').textContent='正在生成二维码...';
  document.getElementById('status').className='wait';
  const r=await fetch('/api/music/qr/generate');const d=await r.json();
  if(d.success){key=d.key;document.getElementById('qrimg').src=d.qrimg;
  document.getElementById('status').textContent='请用网易云APP扫码';document.getElementById('status').className='wait';poll()}
  else{document.getElementById('status').textContent='生成失败: '+d.error;document.getElementById('status').className='err'}}
async function poll(){if(!key)return;
  const r=await fetch('/api/music/qr/check?key='+key);const d=await r.json();
  if(d.code===803){document.getElementById('status').textContent='✅ 登录成功！页面将自动关闭...';document.getElementById('status').className='ok';return}
  if(d.code===800){document.getElementById('status').textContent='二维码已过期，请点击刷新';document.getElementById('status').className='err';return}
  if(d.code===802){document.getElementById('status').textContent='已扫码，请在手机上确认...';document.getElementById('status').className='wait'}
  else{document.getElementById('status').textContent='等待扫码...';document.getElementById('status').className='wait'}
  setTimeout(poll,2000)}
gen();
</script></body></html>"""
    return HTMLResponse(html)

@app.get("/api/music/qr/check")
async def music_qr_check(key: str):
    """检查二维码扫码状态"""
    try:
        from music_status import qr_login_step3, get_watcher
        code, result = await qr_login_step3(key)
        if code == 803:
            # 登录成功，保存 cookie
            watcher = get_watcher()
            watcher._save_cookie(result)
            return {"success": True, "code": 803, "message": "登录成功！"}
        return {"success": True, "code": code, "message": result}
    except Exception as e:
        return {"success": False, "error": str(e)}

# ==================== 启动入口 ====================

if __name__ == "__main__":
    port = int(os.getenv("PORT", 8080))
    logger.info(f"启动服务器: 0.0.0.0:{port}")
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=False,
        log_level="info"
    )
# ==================== Proactive 模块 Admin APIs ====================
from proactive import get_last_ruirui_msg_time, get_next_trigger_time_cst, get_last_proactive_sent_time, get_time_multiplier
from datetime import datetime

@app.get("/admin/api/proactive/status")
async def get_proactive_status():
    from utils import now_cst
    from config import get_config
    
    last_msg = await get_last_ruirui_msg_time()
    last_sent = await get_last_proactive_sent_time()
    now = now_cst()
    
    # Calculate deltas in minutes
    delta_minutes = (now.replace(tzinfo=None) - last_msg.replace(tzinfo=None)).total_seconds() / 60.0
    cooldown_minutes = (now.replace(tzinfo=None) - last_sent.replace(tzinfo=None)).total_seconds() / 60.0
    
    next_trigger = await get_next_trigger_time_cst()
    
    # Calculate seconds until next trigger
    if next_trigger:
        seconds_until = (next_trigger.replace(tzinfo=None) - now.replace(tzinfo=None)).total_seconds()
        if seconds_until < 0:
            seconds_until = 0
    else:
        seconds_until = None
        
    current_time_mult = get_time_multiplier(now)
    current_level = await get_config('proactive_level', 'high')
        
    return {
        "last_message_time": last_msg.isoformat(),
        "last_sent_time": last_sent.isoformat(),
        "delta_minutes": delta_minutes,
        "cooldown_minutes": cooldown_minutes,
        "current_time_mult": current_time_mult,
        "current_level": current_level,
        "next_trigger_time": next_trigger.isoformat() if next_trigger else None,
        "seconds_until_trigger": seconds_until
    }


@app.get("/admin/api/proactive/logs")
async def get_proactive_logs(page: int = 1, limit: int = 20, filter_type: str = 'all'):
    from database import get_db
    db = await get_db()
    try:
        offset = (page - 1) * limit
        
        where_clause = ""
        params = []
        if filter_type == 'sent':
            where_clause = "WHERE event_type = 'sent'"
        elif filter_type == 'blocked':
            where_clause = "WHERE event_type = 'blocked'"
            
        cursor = await db.execute(f"SELECT COUNT(*) as total FROM proactive_logs {where_clause}", params)
        total_row = await cursor.fetchone()
        total = total_row['total']
        
        cursor = await db.execute(f"SELECT * FROM proactive_logs {where_clause} ORDER BY created_at DESC LIMIT ? OFFSET ?", params + [limit, offset])
        rows = await cursor.fetchall()
        
        return {
            "total": total,
            "page": page,
            "limit": limit,
            "logs": [dict(r) for r in rows]
        }
    finally:
        await db.close()

# ==================== Life Hub API 转发路由 ====================
@app.post("/api/life-hub/{method}")
@app.post("/admin/api/life-hub/{method}")
async def proxy_life_hub_endpoint(method: str, request: Request):
    """
    转发 Life Hub 请求至 127.0.0.1:8081/api/{method}
    """
    import httpx
    try:
        body = await request.json()
    except Exception:
        body = {}
    
    target_url = f"http://127.0.0.1:8081/api/{method}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(target_url, json=body)
            try:
                data = resp.json()
                return JSONResponse(status_code=resp.status_code, content=data)
            except Exception:
                return JSONResponse(status_code=resp.status_code, content={"ok": False, "msg": resp.text})
    except Exception as e:
        logger.error(f"[LIFE_HUB_PROXY] 转发失败 ({method}): {e}")
        return JSONResponse(status_code=502, content={"ok": False, "msg": f"Life Hub 服务连接失败: {str(e)}"})


@app.get("/debug_memory")
async def debug_memory():
    import gc, sys
    objs = gc.get_objects()
    type_counts = {}
    type_sizes = {}
    for obj in objs:
        t = type(obj).__name__
        type_counts[t] = type_counts.get(t, 0) + 1
        try:
            s = sys.getsizeof(obj)
            type_sizes[t] = type_sizes.get(t, 0) + s
        except Exception:
            pass
    
    sorted_sizes = sorted(type_sizes.items(), key=lambda x: x[1], reverse=True)[:20]
    sorted_counts = sorted(type_counts.items(), key=lambda x: x[1], reverse=True)[:20]
    return {
        "total_objects": len(objs),
        "top_sizes_mb": {k: round(v / (1024*1024), 2) for k, v in sorted_sizes},
        "top_counts": dict(sorted_counts)
    }
