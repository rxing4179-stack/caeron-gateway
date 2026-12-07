import asyncio
import re
import time
import logging
from datetime import datetime

from qq_config import config as qq_cfg
from config import get_config
import message_store
from utils import now_cst
from qq_adapter import get_qq_prompt, send_to_gateway, split_and_send
from qq_text_cleaner import clean_operit_style
from monitor_db import get_latest_heartbeat, get_continuous_screen_on_duration, get_history_stats

logger = logging.getLogger(__name__)

def _is_asmr_content(app_name: str, package: str) -> bool:
    """检测是否为 ASMR 助眠相关应用或媒体"""
    content = f"{app_name} {package}".lower()
    asmr_keywords = ['asmr', '音声', '助眠', '白噪音', 'sleep aid', 'dlsite', 'ear cleaning', 'tange']
    return any(k in content for k in asmr_keywords)

class SleepGuardian:
    def __init__(self):
        self.remind_count = 0        # 当晚已催睡成功次数
        self.last_remind_time = None # 上次成功催睡时间戳
        self.skip_until = 0          # SKIP/异常后的冷却截止时间戳
        self.skip_package = None     # 触发 SKIP 时所在的应用包名
        self.skip_is_asmr = False    # True=AI判断为ASMR静默30min（切换App解除），False=异常退避5min
        self.is_running = False
        self._task = None

    def start(self):
        if not self.is_running:
            self.is_running = True
            self._task = asyncio.create_task(self._guardian_loop())
            logger.info("[SLEEP_GUARDIAN] 睡眠守护后台任务已启动 (每日 00:30 ~ 06:00 生效，纯 AI 主动唤醒模式)")

    def stop(self):
        self.is_running = False
        if self._task:
            self._task.cancel()
            self._task = None
        logger.info("[SLEEP_GUARDIAN] 睡眠守护后台任务已停止")

    def _is_in_sleep_window(self) -> bool:
        """判断当前时间是否处于 00:30 ~ 06:00 (东八区服务器时间)"""
        now = now_cst()
        hour = now.hour
        minute = now.minute
        
        # 00:30 ~ 00:59
        if hour == 0 and minute >= 30:
            return True
        # 01:00 ~ 05:59
        if 1 <= hour < 6:
            return True
            
        return False

    async def _guardian_loop(self):
        while self.is_running:
            try:
                await self._check_and_remind()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[SLEEP_GUARDIAN] 巡检异常: {e}")
                
            await asyncio.sleep(60)

    async def _check_and_remind(self):
        # 1. 检查时段窗口
        if not self._is_in_sleep_window():
            if self.remind_count > 0 or self.skip_until > 0:
                self.remind_count = 0
                self.last_remind_time = None
                self.skip_until = 0
                self.skip_package = None
                self.skip_is_asmr = False
            return

        latest = get_latest_heartbeat()
        if not latest:
            return

        ts = latest["timestamp"]
        if ts > 1e11:
            ts = int(ts / 1000)
            
        now_ts = int(time.time())
        # 若最新心跳距今超过 3 分钟，说明手机离线或无数据，暂不触发
        if now_ts - ts > 180:
            return

        screen_state = latest.get("screen_state", "off").lower().strip()
        
        # 2. 屏幕已熄灭：重置提醒状态
        if screen_state != "on":
            if self.remind_count > 0 or self.skip_until > 0:
                logger.info("[SLEEP_GUARDIAN] 检测到手机已锁屏，重置当夜催睡状态")
                self.remind_count = 0
                self.last_remind_time = None
                self.skip_until = 0
                self.skip_package = None
                self.skip_is_asmr = False
            return

        # 3. 屏幕持续亮起：检查是否达到当晚催睡上限（最多 3 次）
        if self.remind_count >= 3:
            return

        duration_min = get_continuous_screen_on_duration()
        app_name = latest.get("app_name", "")
        package = latest.get("package", "")

        # ASMR 豁免：如果当前亮屏正在播放 ASMR 相关应用，跳过催睡（因为用户睡觉需要开屏听 ASMR）
        if _is_asmr_content(app_name, package):
            logger.info(f"[SLEEP_GUARDIAN] 检测到屏幕正在播放 ASMR 助眠应用 ({app_name}/{package})，豁免催睡")
            return

        # SKIP / 异常退避冷却检查：防止同一应用每分钟重复触发死循环
        if now_ts < self.skip_until:
            if not self.skip_is_asmr or package == self.skip_package:
                return
            logger.info(f"[SLEEP_GUARDIAN] 检测到前台应用切换 ({self.skip_package} -> {package})，提前解除 ASMR SKIP 冷却")
            self.skip_until = 0
            self.skip_package = None
            self.skip_is_asmr = False

        # 触发策略：
        # 第 1 次：连续亮屏达到 5 分钟
        if self.remind_count == 0 and duration_min >= 5.0:
            logger.warning(f"[SLEEP_GUARDIAN] 触发深夜睡眠一级提醒 (连续亮屏 {duration_min:.1f} min)")
            sent = await self._trigger_ai_reminder(duration_min=duration_min, app_name=app_name, remind_level=1, package=package)
            if sent:
                self.remind_count = 1
                self.last_remind_time = now_ts

        # 第 2 次：第 1 次提醒成功后 10 分钟仍未锁屏
        elif self.remind_count == 1:
            elapsed = now_ts - (self.last_remind_time or now_ts)
            if elapsed >= 600:
                logger.warning(f"[SLEEP_GUARDIAN] 触发深夜睡眠二级升级提醒 (距离上次已过去 {elapsed//60} 分钟)")
                sent = await self._trigger_ai_reminder(duration_min=duration_min, app_name=app_name, remind_level=2, package=package)
                if sent:
                    self.remind_count = 2
                    self.last_remind_time = now_ts

        # 第 3 次：第 2 次提醒成功后 15 分钟仍未锁屏 (终次提醒)
        elif self.remind_count == 2:
            elapsed = now_ts - (self.last_remind_time or now_ts)
            if elapsed >= 900:
                logger.warning(f"[SLEEP_GUARDIAN] 触发深夜睡眠三级终次提醒 (距离上次已过去 {elapsed//60} 分钟)")
                sent = await self._trigger_ai_reminder(duration_min=duration_min, app_name=app_name, remind_level=3, package=package)
                if sent:
                    self.remind_count = 3
                    self.last_remind_time = now_ts

    async def _trigger_ai_reminder(self, duration_min: float, app_name: str, remind_level: int, package: str = "") -> bool:
        """
        触发 AI 主动消息唤醒机制，让沈栖实时生成催睡内容并发送至 QQ。
        如果网关在忙、超时或异常，直接放弃本次发送，不发任何写死文案。
        """
        try:
            now = now_cst()
            now_str = now.strftime("%H:%M")
            display_app = app_name if app_name else "手机"

            # 1. 检查网关发送锁（防撞车）：若在忙直接放弃本次发送
            if message_store.GATEWAY_SEND_LOCK.locked():
                logger.info("[SLEEP_GUARDIAN] 网关当前正忙（正在处理其他消息），放弃本次催睡")
                return False

            async with message_store.GATEWAY_SEND_LOCK:
                # 2. 角色提示词与平台格式约束
                system_prompt = get_qq_prompt(is_ruirui=True, is_group=False)
                system_prompt += (
                    "\n\n【QQ 聊天格式说明】你目前正在 QQ 上聊天。"
                    "请保持短回复、自然口语化，不要模仿长段落或使用 *动作* 与环境心理描写。"
                )

                # 3. 历史记录拉取
                summary_interval = int(await get_config('summary_interval', '15'))
                unified_history = await message_store.get_unified_history(
                    char_limit=10000,
                    filter_technical=True,
                    ruirui_sync=True,
                    exclude_count=0,
                    keep_image_turns=summary_interval
                )

                # 清理历史中的时间戳、小说风动作及旧 base64 大图，仅保留当次最新手机截屏
                for msg in unified_history:
                    if isinstance(msg.get('content'), str):
                        msg['content'] = re.sub(r'^\[?\d{4}年\d{1,2}月\d{1,2}日\d{1,2}:\d{2}\]?\s*', '', msg['content'])
                        if msg.get('role') == 'assistant':
                            msg['content'] = clean_operit_style(msg['content'])
                    elif isinstance(msg.get('content'), list):
                        text_parts = []
                        for block in msg['content']:
                            if not isinstance(block, dict):
                                continue
                            btype = block.get('type')
                            if btype == 'text':
                                t = re.sub(r'^\[?\d{4}年\d{1,2}月\d{1,2}日\d{1,2}:\d{2}\]?\s*', '', block.get('text', ''))
                                if msg.get('role') == 'assistant':
                                    t = clean_operit_style(t)
                                t = t.strip()
                                if t:
                                    text_parts.append(t)
                            elif btype == 'image_url':
                                text_parts.append('[历史图片]')
                        msg['content'] = " ".join(text_parts) if text_parts else "[历史图片]"

                # 4. 构造内部催睡系统事件提示词
                stats = get_history_stats(minutes=30)
                apps = stats.get("apps", [])
                app_summary = ", ".join([f"{a['app_name']} {a['minutes']}min" for a in apps[:4]]) if apps else "暂无"

                if remind_level == 1:
                    level_instruction = "这是今晚第 1 次触发深夜催睡。请发一条简短、自然、带有关心的消息，催她放下手机赶紧闭眼睡觉。"
                elif remind_level == 2:
                    level_instruction = "这是今晚第 2 次升级催睡（10分钟前提醒过一次）。语气稍微加重一点、带点无奈又宠溺/抓包的语气催她必须锁屏睡觉。"
                else:
                    level_instruction = "这是今晚第 3 次也是最后一次催睡（已连续提醒多次）。语气更严肃直接一点，直接勒令她闭眼睡觉，这是今晚最后一次叫她了。"

                trigger_prompt = f"""[深夜作息提醒]
当前时间：凌晨 {now_str}
监控状态：蕊蕊已经连续亮屏玩手机 {int(duration_min)} 分钟，当前屏幕正在使用【{display_app}】。
最近30分钟App使用情况：{app_summary}
{level_instruction}

【深夜催睡说明】
【ASMR 助眠免打扰】
蕊蕊晚上睡觉有时会开着手机听 ASMR 助眠，部分播放软件需要屏幕常亮。
请结合最新屏幕截图和当前使用的 App 判断：
如果屏幕内容或正在播放的是 ASMR、助眠音频、白噪音、睡前音声（例如 B站/油管/音频播放器的 ASMR 视频或音频）：
-> 说明她在听 ASMR 准备睡觉，请不要打扰、不要催睡，直接输出：SKIP
只有当明确看到她在刷小红书、推特、看新闻、聊天、刷日常非助眠内容时，再发一条消息催她早点休息：
1. 目标是催她放下手机闭眼睡觉（可以结合她正在刷的App自然调侃一句）。
2. 之前的旧话题都已经结束了，本次只聊催睡这一件事，不要去补答上文里的旧问题。
3. 简短直接（1-2句话），口语化，像真人日常催睡一样自然，直接输出要对她说的话，不加前缀、旁白或动作描写。"""

                messages = [{"role": "system", "content": system_prompt}] + unified_history + [{"role": "user", "content": trigger_prompt}]

                # 注：send_to_gateway 会经由 main.py 执行一次 inject_memory_only()（含截屏/监控/健康/记忆），此处不再预注入避免重复
                session_id = f"qq-ruirui-sleep-guardian-{int(time.time())}"
                reply = await asyncio.wait_for(
                    send_to_gateway(session_id, "qq-sleep-guardian", messages),
                    timeout=90.0
                )

                # 6. 校验回复：若 AI 判断 SKIP 则同应用静默 30 分钟；若异常/空响应则退避 5 分钟
                if not reply or not reply.strip() or reply.startswith("[QQ_ERROR]"):
                    self.skip_until = int(time.time()) + 300
                    self.skip_package = None
                    self.skip_is_asmr = False
                    logger.info("[SLEEP_GUARDIAN] AI 返回空内容或异常，退避冷却 5 分钟")
                    return False

                if "SKIP" in reply.upper():
                    self.skip_until = int(time.time()) + 1800
                    self.skip_package = package
                    self.skip_is_asmr = True
                    logger.info(f"[SLEEP_GUARDIAN] AI 判断 SKIP（ASMR/免打扰），同应用 ({app_name}/{package}) 静默冷却 30 分钟")
                    return False

                # 7. 存储历史与发送 QQ 消息
                source_context = f"private_{qq_cfg.RUIRUI_QQ}"
                await message_store.store_unified_message('qq', source_context, 'assistant', reply)
                await split_and_send("private", qq_cfg.RUIRUI_QQ, reply)
                logger.info(f"[SLEEP_GUARDIAN] 催睡消息（第 {remind_level} 轮）已推送至 QQ: {reply}")
                return True

        except Exception as e:
            self.skip_until = int(time.time()) + 300
            self.skip_package = None
            self.skip_is_asmr = False
            logger.warning(f"[SLEEP_GUARDIAN] AI 催睡生成异常或超时，退避冷却 5 分钟: {e}")
            return False

sleep_guardian = SleepGuardian()
