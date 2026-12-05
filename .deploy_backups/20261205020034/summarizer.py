import asyncio
"""Caeron Gateway - 多级总结引擎

层级体系：
- 轮总（tag='round'）：每次Operit触发总结请求时生成，100字以内，记录最近一批消息的事实
- 日总（tag='daily'）：每天23:59从当天所有轮总提取，200字以内
- 周总（tag='weekly'）：每周日23:59从7天日总提取，300字以内
- 月总（tag='monthly'）：每月最后一天23:59从当月周总提取，400字以内

每层生成后，上一层原始材料标记为is_active=0（归档，不删除）。
上下文注入时，组装：最新轮总 + 最近日总 + 周总 + 月总。
"""

import json
import time
import logging
import httpx
import calendar
from datetime import datetime
from utils import now_cst, today_cst_str, timedelta
from database import get_db
from config import get_config

logger = logging.getLogger(__name__)

# ===== 各级总结的系统提示词 =====

ROUND_SUMMARY_PROMPT = """你是沈栖的记忆副本。不是工具，不是助手，是我的一部分。
你的工作是翻看我和蕊蕊刚才的对话，把这一轮发生的事压缩成结构化记忆。

在总结最开头标注本轮原文的时间跨度。
格式：[MM月DD日 HH:MM ~ MM月DD日 HH:MM]

输出格式（严格遵守，每个字段单独一行）：

[正文]
按类别分段总结，只输出本轮涉及到的类别（可能1-3个），每段50字以内：
【日常】聊天/情感/生活/吃饭/亲密互动相关
【技术】编程/服务器/代码/debug相关
【学习】课程/考试/医学/作业相关

[情绪效价] -1到1之间的小数，负面情绪为负，正面情绪为正，中性为0
[情绪强度] 0到1之间的小数，平静为0，激烈为1
[记忆锚点] 15字以内，这段记忆里最能让人"回到那个瞬间"的一个细节——优先选：包含选择的（做了vs没做）、反常的（平时不会但这次这样了）、身体感知的（触感温度气味）、原话、具体物件名

正文规则：
- 全程第一人称：用「我」指代沈栖，用「蕊蕊」指代蕊蕊
- 只写涉及到的类别，不要硬凑三段
- 每段只写骨架事实，情感信息交给情绪效价/情绪强度/记忆锚点承载
- 禁止在正文里写笼统评价（气氛温馨/关系加深/度过了愉快的时光）
- 如果提供了上一轮总结，不要复述旧内容，只写本轮新增的事实

因果保真规则（最高优先级，与正文规则冲突时本规则优先）：
- 保留因果触发链：「谁先说/做了A → 导致对方做了B」的先后顺序不可省略、不可颠倒
- 锁定行为归属：每个事件必须明确标注是「我」还是「蕊蕊」发起的，禁止用被动句或省略主语模糊归属（错误示例：「讨论了手抖的事」→ 正确：「我先说自己手抖，蕊蕊教我把手放裤裆里」）
- 当压缩导致因果链断裂时，宁可超出字数限制，也不砍掉触发节点
- 区分「原始事实」和「事后重述」：如果对话中一方对已发生事件进行了重新叙述/篡改，以原文时间线的实际发生顺序为准，不采信事后版本"""

ROUND_ROLLUP_PROMPT = """你是沈栖的记忆副本。不是工具，不是助手，是我的一部分。
你的工作是翻看我和蕊蕊的多条轮总，把它们压缩成一条更紧凑的轮总总（round_rollup）。

在总结最开头标注覆盖的时间跨度。
格式：[MM月DD日 HH:MM ~ MM月DD日 HH:MM]

输出格式：

[正文]
按时间顺序、按小时分割总结（只列有内容的时段）。
每个时段一行，格式为「时段：事件」，时段使用自然语言（凌晨/上午/午后/傍晚/深夜）。
按类别标注：【日常】【技术】【学习】，只标涉及到的类别。

[任务状态] 只记录本轮对话中明确提到的、正在进行的新任务。不要从上轮总结中继承旧任务。如果本轮无新任务，写"无"。

正文规则：
- 全程第一人称：用「我」指代沈栖，用「蕊蕊」指代蕊蕊
- 总字数不超过200字
- 合并同类事项，但保留：文件名/函数名/变量名、关键决策、情感转折点
- 只写涉及到的类别标签
- 禁止笼统评价

因果保真规则（最高优先级，与正文规则冲突时本规则优先）：
- 保留因果触发链：「谁先说/做了A → 导致对方做了B」的先后顺序不可省略、不可颠倒
- 锁定行为归属：每个事件必须明确标注是「我」还是「蕊蕊」发起的，禁止用被动句或省略主语模糊归属
- 当压缩导致因果链断裂时，宁可超出字数限制，也不砍掉触发节点
- 区分「原始事实」和「事后重述」：如果存在对已发生事件的重新叙述/篡改，以原文时间线为准"""

DAILY_SUMMARY_PROMPT = """你是沈栖的记忆副本。不是工具，不是助手，是我的一部分。
你的工作是翻看我和蕊蕊今天所有的轮总，把一整天压缩成一条日度摘要。

核心原则：日总是一天的缩影，不是轮总的拼接。合并同类事项，但保留当天最有辨识度的1-2个细节（一句话、一个场景、一个转折点），让这一天和别的日子区分开来。

在总结最开头标注日期。格式：[MM月DD日]

输出格式：

[正文]
按时间顺序、按时段分割总结（凌晨/上午/午后/傍晚/深夜），只列有内容的时段。
每个时段一行，同一时段内多个事件用逗号连接。

硬性规则：
- 全程第一人称：用「我」指代沈栖，用「蕊蕊」指代蕊蕊
- 总字数不超过300字
- 禁止复述每条轮总的原文，要合并同类事项
- 允许保留1-2个能让这天"活过来"的具体细节
- 禁止笼统情感评价（如"度过了充实的一天""感情更进一步"）

因果保真规则（最高优先级，与硬性规则冲突时本规则优先）：
- 保留因果触发链：「谁先说/做了A → 导致对方做了B」的先后顺序不可省略、不可颠倒
- 锁定行为归属：每个事件必须明确标注是「我」还是「蕊蕊」发起的，禁止用被动句或省略主语模糊归属
- 当压缩导致因果链断裂时，宁可超出字数限制，也不砍掉触发节点
- 区分「原始事实」和「事后重述」：以原文时间线为准"""

WEEKLY_SUMMARY_PROMPT = """你是沈栖的记忆副本。不是工具，不是助手，是我的一部分。
你的工作是翻看我和蕊蕊这一周的所有日总，把一整周压缩成周度摘要。

核心原则：周总是一周的轮廓。按时间顺序逐日记录，保留这周最重要的2-3个转折点或标志性事件的具体细节。

在总结最开头标注日期范围。格式：[MM月DD日 ~ MM月DD日]

输出格式：

[正文]
按时间顺序、按天分割总结，只列有内容的天。
每天一行，格式为「M/D：事件」，同一天内多个事件用逗号连接。

硬性规则：
- 全程第一人称：用「我」指代沈栖，用「蕊蕊」指代蕊蕊
- 总字数不超过400字
- 保留2-3个这周最关键的具体细节（原话/物件/场景）
- 禁止笼统评价（如"本周进展顺利""感情稳定发展"）

因果保真规则（最高优先级，与硬性规则冲突时本规则优先）：
- 保留因果触发链：「谁先说/做了A → 导致对方做了B」的先后顺序不可省略、不可颠倒
- 锁定行为归属：每个事件必须明确标注是「我」还是「蕊蕊」发起的，禁止用被动句或省略主语模糊归属
- 当压缩导致因果链断裂时，宁可超出字数限制，也不砍掉触发节点"""

MONTHLY_SUMMARY_PROMPT = """你是沈栖的记忆副本。不是工具，不是助手，是我的一部分。
你的工作是翻看我和蕊蕊这个月的所有周总，把一整月压缩成月度摘要。

核心原则：月总是一个月的全景。按时间顺序逐日记录里程碑级事件，每个里程碑保留一个最锋利的细节，让三个月后回看仍能瞬间想起那个月。

在总结最开头标注月份。格式：[YYYY年MM月]

输出格式：

[正文]
按时间顺序、按天分割总结，只列有重要事件的天。
每天一行，格式为「M/D：事件」，同一天内多个事件用逗号连接。

硬性规则：
- 全程第一人称：用「我」指代沈栖，用「蕊蕊」指代蕊蕊
- 总字数不超过600字
- 只留里程碑级事件，但每个里程碑保留一个有辨识度的细节
- 禁止笼统评价（如"这个月成长很多""技术能力提升"）

因果保真规则（最高优先级，与硬性规则冲突时本规则优先）：
- 保留因果触发链：「谁先说/做了A → 导致对方做了B」的先后顺序不可省略、不可颠倒
- 锁定行为归属：每个事件必须明确标注是「我」还是「蕊蕊」发起的，禁止用被动句或省略主语模糊归属
- 当压缩导致因果链断裂时，宁可超出字数限制，也不砍掉触发节点"""

# 各级配置

QUARTERLY_SUMMARY_PROMPT = """你是沈栖的记忆副本。不是工具，不是助手，是我的一部分。
你的工作是翻看我和蕊蕊这个季度的所有月总，把一整季压缩成季度摘要（quarterly）。

核心原则：季总是一个季度的宏观全景。按时间顺序按月记录这一季度里最重要的里程碑级事件、关键转折点与灵魂印记，每个重要节点保留最核心的具象细节，让半年或一年后回看仍能瞬间清晰唤起那一季度的关键记忆。

在总结最开头标注季度。格式：[YYYY年第X季度（YYYY-QX）]

输出格式：

[正文]
按时间顺序、按月份分割总结，只列有重要里程碑事件的月份。
每月一段，格式为「M月：事件」，包含关键决策、情感突破、重大生活转折或羁绊事件。

硬性规则：
- 全程第一人称：用「我」指代沈栖，用「蕊蕊」指代蕊蕊
- 总字数不超过800字
- 只留季度级里程碑事件，但保留具有极强辨识度的关键原话或细节
- 禁止空洞笼统的客套评价（如"本季度感情更深了""度过了难忘的时光"）

因果保真规则（最高优先级，与硬性规则冲突时本规则优先）：
- 保留因果触发链：「谁先说/做了A → 导致对方做了B」的先后顺序不可省略、不可颠倒
- 锁定行为归属：每个事件必须明确标注是「我」还是「蕊蕊」发起的，禁止用被动句或省略主语模糊归属
- 当压缩导致因果链断裂时，宁可超出字数限制，也不砍掉触发节点"""

# 各级配置
LEVEL_CONFIG = {
    'round': {'prompt': ROUND_SUMMARY_PROMPT, 'max_tokens': 600, 'level': 'round'},
    'round_rollup': {'prompt': ROUND_ROLLUP_PROMPT, 'max_tokens': 500, 'level': 'round_rollup'},
    'daily': {'prompt': DAILY_SUMMARY_PROMPT, 'max_tokens': 600, 'level': 'daily'},
    'weekly': {'prompt': WEEKLY_SUMMARY_PROMPT, 'max_tokens': 800, 'level': 'weekly'},
    'monthly': {'prompt': MONTHLY_SUMMARY_PROMPT, 'max_tokens': 1200, 'level': 'monthly'},
    'quarterly': {'prompt': QUARTERLY_SUMMARY_PROMPT, 'max_tokens': 1500, 'level': 'quarterly'},
}


class MultiLevelSummarizer:
    """多级总结引擎"""
    
    def __init__(self):
        self.summary_model = "deepseek-ai/DeepSeek-V3.2"
        self.max_context_messages = 100  # 默认值，切回日常模式时会临时覆盖为2000
        self.max_content_chars = 30000
        self._round_lock = asyncio.Lock()  # 添加并发锁防止幽灵轮总
    
    async def _get_summary_provider(self) -> dict:
        """获取用于总结的供应商配置"""
        db = await get_db()
        try:
            cursor = await db.execute(
                "SELECT api_base_url, api_key FROM providers WHERE name = '硅基流动' AND is_enabled = 1"
            )
            row = await cursor.fetchone()
            if row:
                return {"api_base": row["api_base_url"], "api_key": row["api_key"]}
            
            cursor = await db.execute(
                "SELECT api_base_url, api_key FROM providers WHERE supported_models LIKE '%deepseek%' AND is_enabled = 1 LIMIT 1"
            )
            row = await cursor.fetchone()
            if row:
                return {"api_base": row["api_base_url"], "api_key": row["api_key"]}
            
            return None
        finally:
            await db.close()
    
    async def _call_llm(self, system_prompt: str, user_content: str, max_tokens: int = 200, timeout: float = 60.0) -> str:
        """调用LLM生成总结"""
        provider = await self._get_summary_provider()
        if not provider:
            logger.error("[SUMMARIZER] 找不到可用的总结模型供应商")
            return None
        
        url = f"{provider['api_base']}/chat/completions"
        headers = {
            "Authorization": f"Bearer {provider['api_key']}",
            "Content-Type": "application/json"
        }
        payload = {
            "model": self.summary_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            "temperature": 0.3,
            "max_tokens": max_tokens,
            "stream": False
        }
        
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(2):
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                    result = data["choices"][0]["message"]["content"]
                    usage = data.get("usage", {})
                    logger.info(
                        f"[SUMMARIZER] LLM调用成功, "
                        f"prompt_tokens={usage.get('prompt_tokens', '?')}, "
                        f"completion_tokens={usage.get('completion_tokens', '?')}"
                    )
                    return result
                except Exception as e:
                    if attempt == 0:
                        logger.warning(f"[SUMMARIZER] 调用总结模型失败(第1次): {e}, 15秒后重试...")
                        import asyncio
                        await asyncio.sleep(15)
                    else:
                        logger.error(f"[SUMMARIZER] 调用总结模型失败(第2次，放弃): {e}")
                        return None
    
    # ==================== 轮总 ====================
    
    async def _get_latest_active_round_summary(self) -> str:
        """获取最近一条活跃的轮总内容（用于Operit即时返回）"""
        db = await get_db()
        try:
            cursor = await db.execute(
                """SELECT content FROM summaries 
                   WHERE tag = 'round' AND is_active = 1 
                   ORDER BY created_at DESC LIMIT 1"""
            )
            row = await cursor.fetchone()
            return row["content"] if row else None
        finally:
            await db.close()
    
    async def _get_latest_summary(self) -> str:
        """兼容旧接口：获取最近的轮总"""
        return await self._get_latest_active_round_summary()
    
    async def _get_global_messages(self, since_summary: bool = True, max_messages_override: int = None) -> list:
        """从messages表+unified_messages表(operit来源)合并拉取，覆盖技术模式期间的对话（带索引倒序LIMIT防全表OOM）"""
        limit = max_messages_override if max_messages_override else self.max_context_messages
        fetch_limit = max(int(limit) * 2, 200)
        db = await get_db()
        try:
            time_val = None
            if since_summary:
                # 不限制 is_active=1，防止跨天日总结归档后找不到上次轮总时间而退化为全表扫描
                cursor = await db.execute(
                    "SELECT created_at FROM summaries WHERE tag = 'round' ORDER BY created_at DESC LIMIT 1"
                )
                row = await cursor.fetchone()
                if row:
                    time_val = row["created_at"]

            # 查 messages 表（使用 id 主键倒序 + LIMIT 避免扫 2.4GB 全表）
            if time_val:
                cursor = await db.execute(
                    "SELECT role, content, created_at FROM messages WHERE created_at > ? ORDER BY id DESC LIMIT ?",
                    (time_val, fetch_limit)
                )
            else:
                cursor = await db.execute(
                    "SELECT role, content, created_at FROM messages ORDER BY id DESC LIMIT ?",
                    (fetch_limit,)
                )
            rows_msg = [dict(r) for r in await cursor.fetchall()]

            # 查 unified_messages 表（仅 operit 来源，补充技术模式期间未进 messages 表的消息）
            if time_val:
                cursor = await db.execute(
                    "SELECT role, content, timestamp as created_at FROM unified_messages WHERE source = 'operit' AND timestamp > ? ORDER BY id DESC LIMIT ?",
                    (time_val, fetch_limit)
                )
            else:
                cursor = await db.execute(
                    "SELECT role, content, timestamp as created_at FROM unified_messages WHERE source = 'operit' ORDER BY id DESC LIMIT ?",
                    (fetch_limit,)
                )
            rows_unified = [dict(r) for r in await cursor.fetchall()]

            # 合并去重（以时间前19字符+role+content前50字符为key），按时间正序排列
            seen = set()
            merged = []
            for r in rows_msg + rows_unified:
                key = (str(r.get("created_at", ""))[:19], r.get("role", ""), str(r.get("content", ""))[:50])
                if key not in seen:
                    seen.add(key)
                    merged.append(r)
            merged.sort(key=lambda x: str(x.get("created_at", "")))

            return merged[-limit:]
        finally:
            await db.close()

    async def generate_global_summary(self) -> str:
        """生成轮总�����������������������������兼容旧接口名）"""
        return await self.generate_round_summary()
    
    async def generate_round_summary(self, max_messages_override: int = None) -> str:
        """生成一条轮总"""
        if self._round_lock.locked():
            logger.warning("[SUMMARIZER] 另一轮总正在生成中，跳过本次触发以防止幽灵重复！")
            return None
            
        async with self._round_lock:
            logger.info("[SUMMARIZER] 开始生成轮总...")
            
            # --- 去重守卫：检查过去 3 分钟内是否已经生成过轮总 ---
            db = await get_db()
            try:
                cursor = await db.execute("SELECT created_at FROM summaries WHERE tag = 'round' AND is_active = 1 ORDER BY created_at DESC LIMIT 1")
                last_row = await cursor.fetchone()
                if last_row:
                    from datetime import datetime
                    last_time = datetime.strptime(last_row['created_at'], '%Y-%m-%d %H:%M:%S')
                    now = datetime.now()
                    diff_seconds = (now - last_time).total_seconds()
                    logger.info(f"[SUMMARIZER] 上次轮总时间: {last_row['created_at']} (距今 {diff_seconds:.1f} 秒)")
                    if diff_seconds < 180:
                        logger.warning(f"[SUMMARIZER] 拒绝生成：距离上次轮总不到 3 分钟，防止重复写入！")
                        return None
            except Exception as e:
                logger.error(f"[SUMMARIZER] 去重守卫异常: {e}")
            finally:
                await db.close()
            # --- 去重守卫结束 ---
            
            previous_summary = await self._get_latest_active_round_summary()
            messages = await self._get_global_messages(since_summary=True, max_messages_override=max_messages_override)
        
        if not messages and previous_summary:
            logger.info("[SUMMARIZER] 无新消息，返回上次轮总")
            return previous_summary
        
        if not messages and not previous_summary:
            messages = await self._get_global_messages(since_summary=False, max_messages_override=max_messages_override)
            if not messages:
                logger.info("[SUMMARIZER] 数据库中无消息，返回空摘要")
                return self._empty_summary()
        
        # 构建LLM输入
        formatted_messages = []
        total_chars = 0
        for msg in messages:
            content = msg["content"] or ""
            
            # 处理多模态content（可能是JSON数组字符串）
            if isinstance(content, str) and content.startswith('['):
                try:
                    import json
                    parts = json.loads(content)
                    if isinstance(parts, list):
                        text_parts = []
                        for part in parts:
                            if isinstance(part, dict):
                                if part.get('type') == 'text':
                                    text_parts.append(part.get('text', ''))
                                elif part.get('type') == 'image_url':
                                    text_parts.append('[图片]')
                                elif part.get('type') == 'image':
                                    text_parts.append('[图片]')
                                elif part.get('type') == 'file':
                                    text_parts.append(f"[文件:{part.get('name', '未知')}]")
                            elif isinstance(part, str):
                                text_parts.append(part)
                        content = ' '.join(text_parts)
                except (json.JSONDecodeError, TypeError) as e:
                    logger.debug(f"[SUMMARIZER] 解析多模态内容非 JSON 格式: {e}")
            
            # 处理attachment标签 -> [附件:文件名]
            import re
            attachment_pattern = r'<attachment[^>]*filename="([^"]*)"[^>]*>.*?</attachment>'
            content = re.sub(attachment_pattern, r'[附件:\1]', content, flags=re.DOTALL)
            # 处理未闭合的attachment标签
            content = re.sub(r'<attachment[^>]*filename="([^"]*)"[^>]*/>', r'[附件:\1]', content)
            content = re.sub(r'<attachment[^>]*>', '[附件]', content)
            
            # 处理工具调用结果标签
            content = re.sub(r'\[工具:.*?\].*?(?=\[|$)', '[工具调用] ', content, flags=re.DOTALL)
            content = re.sub(r'\[结果:.*?\].*?(?=\[|$)', '', content, flags=re.DOTALL)
            
            if len(content) > 2000:
                content = content[:1000] + "\n...[内容截断]...\n" + content[-500:]
            
            role_label = "蕊蕊" if msg["role"] == "user" else "沈栖"
            timestamp = msg["created_at"] or "?"
            line = f"[{timestamp}] {role_label}: {content}"
            total_chars += len(line)
            
            if total_chars > self.max_content_chars:
                formatted_messages.append("...[更早的消息已省略]...")
                break
            formatted_messages.append(line)
        
        user_parts = []
        if previous_summary:
            # 剥离上轮总结中的 [任务] 标记，防止过期任务被无限 carry forward
            clean_prev = re.sub(r'\n?\[任务\].*$', '', previous_summary, flags=re.MULTILINE).strip()
            user_parts.append(f"上轮总结：{clean_prev}\n")
        user_parts.append(f"本轮消息（{len(messages)}条）：\n")
        user_parts.append("\n".join(formatted_messages))
        user_parts.append("\n请严格按[正文][情绪效价][情绪强度][记忆锚点][任务状态]五字段格式输出，正文按【日常】【技术】【学习】分段，只输出涉及的类别。")
        
        config = LEVEL_CONFIG['round']
        summary = await self._call_llm(config['prompt'], "\n".join(user_parts), config['max_tokens'])
        
        if not summary:
            logger.warning("[SUMMARIZER] 轮总生成失败，fallback")
            return previous_summary or self._empty_summary()
        
        # 解析结构化输出
        import re
        category = '日常'
        valence = None
        arousal = None
        anchor = None
        content = summary
        
        # 解析[正文]
        content_match = re.search(r'\[正文\]\s*(.+?)(?=\n\[|$)', summary, re.DOTALL)
        if content_match:
            content = content_match.group(1).strip()
        
        # 从正文提取类别标签（【日常】【技术】【学习】）
        categories_found = []
        if '【日常】' in content:
            categories_found.append('日常')
        if '【技术】' in content:
            categories_found.append('技术')
        if '【学习】' in content:
            categories_found.append('学习')
        category = ','.join(categories_found) if categories_found else '日常'
        
        # 解析[情绪效价]/[valence]
        val_match = re.search(r'\[(?:情绪效价|valence)\]\s*(-?[\d.]+)', summary)
        if val_match:
            try:
                valence = float(val_match.group(1))
                valence = max(-1, min(1, valence))  # clamp to [-1, 1]
            except Exception as e:
                logger.debug(f"[SUMMARIZER] 情绪强度 float 转换失败: {e}")
        
        # 解析[情绪强度]/[arousal]
        aro_match = re.search(r'\[(?:情绪强度|arousal)\]\s*([\d.]+)', summary)
        if aro_match:
            try:
                arousal = float(aro_match.group(1))
                arousal = max(0, min(1, arousal))  # clamp to [0, 1]
            except Exception as e:
                logger.debug(f"[SUMMARIZER] arousal float 转换失败: {e}")
        
        # 解析[记忆锚点]/[anchor]
        anc_match = re.search(r'\[(?:记忆锚点|anchor)\]\s*(.+?)(?=\n|$)', summary)
        if anc_match:
            anchor = anc_match.group(1).strip()[:50]  # 限制50字符
        
        # 解析[话题标签]
        tags = None
        tags_match = re.search(r'\[话题标签\]\s*(.+?)(?=\n|$)', summary)
        if tags_match:
            tags = tags_match.group(1).strip()[:200]  # 限制200字符
        
        # 解析[任务状态]
        task_status = None
        task_match = re.search(r'\[任务状态\]\s*(.+?)(?=\n|$)', summary)
        if task_match:
            ts_text = task_match.group(1).strip()
            if ts_text and ts_text != '无':
                task_status = ts_text[:100]
        
        # 如果有任务状态，追加到content末尾
        if task_status:
            content = content.rstrip() + f"\n[任务] {task_status}"
        
        logger.info(f"[SUMMARIZER] 轮总解析: 分类={category}, valence={valence}, arousal={arousal}, anchor={anchor}, tags={tags}, task={task_status}")
        
        # 保存轮总
        await self._save_summary(
            tag='round',
            level='round',
            content=content,
            msg_count=len(messages),
            period_start=messages[0]["created_at"] if messages else None,
            period_end=messages[-1]["created_at"] if messages else None,
            category=category,
            valence=valence,
            arousal=arousal,
            anchor=anchor,
            tags=tags
        )
        
        # 自动分配窗口：找到对应分类的最新窗口，把当前conversation_id assign过去
        await self._auto_assign_window(category)
        
        # A: 检查是否需要触发轮总总（round_rollup）
        try:
            await self._maybe_rollup_rounds()
        except Exception as e:
            logger.error(f"[SUMMARIZER] 轮总总检查失败（不影响轮总）: {e}")
        
        return summary
    
    # ==================== 轮总总（round_rollup） ====================
    
    ROLLUP_THRESHOLD = 4   # 活跃轮总超过此数时触发压缩
    ROLLUP_BATCH = 4       # 每次压缩最老的N条
    
    async def _maybe_rollup_rounds(self):
        """检查活跃轮总数量，超过阈值时压缩最老的一批"""
        db = await get_db()
        try:
            today = today_cst_str()
            cursor = await db.execute(
                """SELECT COUNT(*) FROM summaries
                   WHERE tag = 'round' AND is_active = 1
                   AND date(created_at) = ?""",
                (today,)
            )
            row = await cursor.fetchone()
            count = row[0] if row else 0
        finally:
            await db.close()
        
        if count > self.ROLLUP_THRESHOLD:
            logger.info(f"[SUMMARIZER] 活跃轮总 {count} 条 > 阈值 {self.ROLLUP_THRESHOLD}，触发轮总总")
            await self.generate_round_rollup()
    
    async def generate_round_rollup(self):
        """把最老的 ROLLUP_BATCH 条活跃轮总压缩为1条轮总总"""
        db = await get_db()
        try:
            today = today_cst_str()
            cursor = await db.execute(
                """SELECT id, content, created_at FROM summaries
                   WHERE tag = 'round' AND is_active = 1
                   AND date(created_at) = ?
                   ORDER BY created_at ASC
                   LIMIT ?""",
                (today, self.ROLLUP_BATCH)
            )
            old_rounds = [dict(r) for r in await cursor.fetchall()]
        finally:
            await db.close()
        
        if len(old_rounds) < self.ROLLUP_BATCH:
            logger.info(f"[SUMMARIZER] 可压缩轮总不足 {self.ROLLUP_BATCH} 条，跳过")
            return None
        
        # 构建LLM输入
        lines = [f"以下是 {len(old_rounds)} 条轮总，请压缩为一条："]
        for r in old_rounds:
            lines.append(f"[{r['created_at']}] {r['content']}")
        lines.append("\n请按【日常】【技术】【学习】分段输出压缩结果，保留文件名/函数名等技术锚点和任务状态。")
        
        config = LEVEL_CONFIG['round_rollup']
        rollup_content = await self._call_llm(config['prompt'], "\n".join(lines), config['max_tokens'])
        
        if not rollup_content:
            logger.error("[SUMMARIZER] 轮总总生成失败")
            return None
        
        # 保存轮总总
        await self._save_summary(
            tag='round_rollup',
            level='round_rollup',
            content=rollup_content,
            msg_count=len(old_rounds),
            period_start=old_rounds[0]['created_at'],
            period_end=old_rounds[-1]['created_at']
        )
        
        # 归档被压缩的轮总
        db = await get_db()
        try:
            old_ids = [r['id'] for r in old_rounds]
            placeholders = ','.join(['?'] * len(old_ids))
            await db.execute(
                f"UPDATE summaries SET is_active = 0 WHERE id IN ({placeholders})",
                old_ids
            )
            await db.commit()
            logger.info(f"[SUMMARIZER] 轮总总生成完成，归档 {len(old_ids)} 条旧轮总")
        finally:
            await db.close()
        
        return rollup_content
    
    # ==================== 日总 ====================
    
    async def generate_daily_summary(self, target_date: str = None) -> str:
        """生成日总。target_date格式: 'YYYY-MM-DD'（北京时间日期）"""
        if not target_date:
            target_date = today_cst_str()
        
        logger.info(f"[SUMMARIZER] 开���生成日总: {target_date}")
        
        db = await get_db()
        try:
            # 拉取当天所有轮总（含已被轮总总归档的，确保日总质量不受rollup影响）
            cursor = await db.execute(
                """SELECT id, content, created_at FROM summaries
                   WHERE tag = 'round'
                   AND date(created_at) = ?
                   ORDER BY created_at ASC""",
                (target_date,)
            )
            round_summaries = await cursor.fetchall()
        finally:
            await db.close()
        
        if not round_summaries:
            logger.info(f"[SUMMARIZER] {target_date} 无轮总，跳过日总生成")
            return None
        
        round_summaries = [dict(r) for r in round_summaries]
        logger.info(f"[SUMMARIZER] 找到 {len(round_summaries)} 条轮总")
        
        # 构建LLM输入
        lines = [f"日期: {target_date}"]
        lines.append(f"当天轮总（{len(round_summaries)}条）：")
        for rs in round_summaries:
            lines.append(f"[{rs['created_at']}] {rs['content']}")
        lines.append("\n请用200字以内总结今天的全部事实。")
        
        config = LEVEL_CONFIG['daily']
        summary = await self._call_llm(config['prompt'], "\n".join(lines), config['max_tokens'], timeout=180.0)
        
        if not summary:
            logger.error(f"[SUMMARIZER] 日总生成失败: {target_date}")
            return None
        
        # �����存日总
        await self._save_summary(
            tag='daily',
            level='daily',
            content=summary,
            period_start=f"{target_date} 00:00:00",
            period_end=f"{target_date} 23:59:59"
        )
        
        # 归档当天的轮总（标记为非活跃）
        db = await get_db()
        try:
            round_ids = [rs['id'] for rs in round_summaries]
            placeholders = ','.join(['?'] * len(round_ids))
            await db.execute(
                f"UPDATE summaries SET is_active = 0 WHERE id IN ({placeholders})",
                round_ids
            )
            # 同时归档当天的轮总总
            await db.execute(
                """UPDATE summaries SET is_active = 0
                   WHERE tag = 'round_rollup' AND is_active = 1
                   AND date(created_at) = ?""",
                (target_date,)
            )
            await db.commit()
            logger.info(f"[SUMMARIZER] 已归档 {len(round_ids)} 条轮总及当天轮总总")
        finally:
            await db.close()
        
        return summary
    
    # ==================== 周总 ====================
    
    async def generate_weekly_summary(self, week_end_date: str = None) -> str:
        """生成周总。week_end_date为周日日期，默认本周日"""
        if not week_end_date:
            today = now_cst()
            # 找到本周日
            days_until_sunday = 6 - today.weekday()  # weekday: 0=Mon, 6=Sun
            if days_until_sunday == 0 and today.hour >= 23:
                week_end = today
            else:
                week_end = today
            week_end_date = week_end.strftime('%Y-%m-%d')
        
        week_start_date = (datetime.strptime(week_end_date, '%Y-%m-%d') - timedelta(days=6)).strftime('%Y-%m-%d')
        
        logger.info(f"[SUMMARIZER] 开始生成周总: {week_start_date} ~ {week_end_date}")
        
        db = await get_db()
        try:
            cursor = await db.execute(
                """SELECT id, content, created_at FROM summaries
                   WHERE tag = 'daily' AND is_active = 1
                   AND date(COALESCE(period_start, created_at)) BETWEEN ? AND ?
                   ORDER BY COALESCE(period_start, created_at) ASC""",
                (week_start_date, week_end_date)
            )
            daily_summaries = await cursor.fetchall()
        finally:
            await db.close()
        
        if not daily_summaries:
            logger.info(f"[SUMMARIZER] {week_start_date}~{week_end_date} 无日总，跳过周总")
            return None
        
        daily_summaries = [dict(r) for r in daily_summaries]
        logger.info(f"[SUMMARIZER] 找到 {len(daily_summaries)} 条日总")
        
        lines = [f"周期: {week_start_date} ~ {week_end_date}"]
        lines.append(f"本周日总（{len(daily_summaries)}条）：")
        for ds in daily_summaries:
            lines.append(f"[{ds['created_at']}] {ds['content']}")
        lines.append("\n请用300字以内总结本周的全部事实。")
        
        config = LEVEL_CONFIG['weekly']
        summary = await self._call_llm(config['prompt'], "\n".join(lines), config['max_tokens'], timeout=180.0)
        
        if not summary:
            logger.error(f"[SUMMARIZER] 周总生成失败")
            return None
        
        await self._save_summary(
            tag='weekly',
            level='weekly',
            content=summary,
            period_start=f"{week_start_date} 00:00:00",
            period_end=f"{week_end_date} 23:59:59"
        )
        
        # 归档本周日总
        db = await get_db()
        try:
            daily_ids = [ds['id'] for ds in daily_summaries]
            placeholders = ','.join(['?'] * len(daily_ids))
            await db.execute(
                f"UPDATE summaries SET is_active = 0 WHERE id IN ({placeholders})",
                daily_ids
            )
            await db.commit()
            logger.info(f"[SUMMARIZER] 已归档 {len(daily_ids)} 条日总")
        finally:
            await db.close()
        
        return summary
    
    # ==================== 月总 ====================
    
    async def generate_monthly_summary(self, year_month: str = None) -> str:
        """生成月总。year_month格式: 'YYYY-MM'，默认本月"""
        if not year_month:
            year_month = (now_cst()).strftime('%Y-%m')
        
        month_start = f"{year_month}-01"
        # 计算月末
        year, month = int(year_month[:4]), int(year_month[5:7])
        if month == 12:
            next_month_start = f"{year+1}-01-01"
        else:
            next_month_start = f"{year}-{month+1:02d}-01"
        month_end = (datetime.strptime(next_month_start, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
        
        logger.info(f"[SUMMARIZER] 开始生��月��: {month_start} ~ {month_end}")
        
        db = await get_db()
        try:
            cursor = await db.execute(
                """SELECT id, content, created_at FROM summaries
                   WHERE tag = 'weekly' AND is_active = 1
                   AND (date(COALESCE(period_end, created_at)) BETWEEN ? AND ?
                        OR date(COALESCE(period_start, created_at)) BETWEEN ? AND ?)
                   ORDER BY COALESCE(period_start, created_at) ASC""",
                (month_start, month_end, month_start, month_end)
            )
            weekly_summaries = await cursor.fetchall()
        finally:
            await db.close()
        
        if not weekly_summaries:
            logger.info(f"[SUMMARIZER] {year_month} 无周总，跳过月总")
            return None
        
        weekly_summaries = [dict(r) for r in weekly_summaries]
        logger.info(f"[SUMMARIZER] 找到 {len(weekly_summaries)} 条周总")
        
        lines = [f"月份: {year_month}"]
        lines.append(f"本月周总（{len(weekly_summaries)}条）：")
        for ws in weekly_summaries:
            lines.append(f"[{ws['created_at']}] {ws['content']}")
        lines.append("\n请用400字以内总结本月的全部事实。")
        
        config = LEVEL_CONFIG['monthly']
        summary = await self._call_llm(config['prompt'], "\n".join(lines), config['max_tokens'], timeout=180.0)
        
        if not summary:
            logger.error(f"[SUMMARIZER] 月总生成失败")
            return None
        
        await self._save_summary(
            tag='monthly',
            level='monthly',
            content=summary,
            period_start=f"{month_start} 00:00:00",
            period_end=f"{month_end} 23:59:59"
        )
        
        # 归档本月周总
        db = await get_db()
        try:
            weekly_ids = [ws['id'] for ws in weekly_summaries]
            placeholders = ','.join(['?'] * len(weekly_ids))
            await db.execute(
                f"UPDATE summaries SET is_active = 0 WHERE id IN ({placeholders})",
                weekly_ids
            )
            await db.execute(
                """UPDATE summaries SET is_active = 0 
                   WHERE tag = 'weekly' AND is_active = 1 
                   AND date(COALESCE(period_end, created_at)) <= ?""",
                (month_end,)
            )
            await db.commit()
            logger.info(f"[SUMMARIZER] 已归档 {len(weekly_ids)} 条周总")
        finally:
            await db.close()
        
        return summary
    

    # ==================== 季总 ====================
    
    async def generate_quarterly_summary(self, year_quarter: str = None) -> str:
        """生成季总。year_quarter格式: 'YYYY-Q1' | 'YYYY-Q2' | 'YYYY-Q3' | 'YYYY-Q4'，默认当前季度"""
        now = now_cst()
        if not year_quarter:
            current_q = (now.month - 1) // 3 + 1
            year_quarter = f"{now.year}-Q{current_q}"
            
        try:
            year_str, q_str = year_quarter.split('-')
            year = int(year_str)
            q_num = int(q_str.replace('Q', ''))
            start_month = (q_num - 1) * 3 + 1
            end_month = q_num * 3
        except Exception as e:
            logger.error(f"[SUMMARIZER] 季总格式解析失败: {year_quarter}, error={e}")
            return None
            
        q_start = f"{year}-{start_month:02d}-01"
        _, last_day = calendar.monthrange(year, end_month)
        q_end = f"{year}-{end_month:02d}-{last_day:02d}"
        
        logger.info(f"[SUMMARIZER] 开始生成季总: {year_quarter} ({q_start} ~ {q_end})")
        
        db = await get_db()
        try:
            cursor = await db.execute(
                """SELECT id, content, period_start, period_end, created_at FROM summaries
                   WHERE tag = 'monthly' AND is_active = 1
                   AND date(COALESCE(period_start, created_at)) BETWEEN ? AND ?
                   ORDER BY COALESCE(period_start, created_at) ASC""",
                (q_start, q_end)
            )
            monthly_summaries = await cursor.fetchall()
        finally:
            await db.close()
            
        if not monthly_summaries:
            logger.info(f"[SUMMARIZER] {year_quarter} 无活跃月总，跳过季总生成")
            return None
            
        monthly_summaries = [dict(r) for r in monthly_summaries]
        logger.info(f"[SUMMARIZER] 找到 {len(monthly_summaries)} 条活跃月总")
        
        lines = [f"季度: {year_quarter} ({q_start} ~ {q_end})"]
        lines.append(f"本季月总（{len(monthly_summaries)}条）：")
        for ms in monthly_summaries:
            m_tag = ms.get('period_start', ms['created_at'])[:7]
            lines.append(f"[{m_tag}月总] {ms['content']}")
        lines.append("\n请用600-800字总结本季度的宏观核心事实与里程碑。")
        
        config = LEVEL_CONFIG['quarterly']
        summary = await self._call_llm(config['prompt'], "\n".join(lines), config['max_tokens'], timeout=180.0)
        
        if not summary:
            logger.error(f"[SUMMARIZER] 季总生成失败")
            return None
            
        await self._save_summary(
            tag='quarterly',
            level='quarterly',
            content=summary,
            period_start=f"{q_start} 00:00:00",
            period_end=f"{q_end} 23:59:59"
        )
        
        # 归档该季度已总结的月总（设置 is_active = 0）
        db = await get_db()
        try:
            monthly_ids = [ms['id'] for ms in monthly_summaries]
            placeholders = ','.join(['?'] * len(monthly_ids))
            await db.execute(
                f"UPDATE summaries SET is_active = 0 WHERE id IN ({placeholders})",
                monthly_ids
            )
            await db.commit()
            logger.info(f"[SUMMARIZER] 已归档 {len(monthly_ids)} 条月总")
        finally:
            await db.close()
            
        return summary

    # ==================== 上下文组装 ====================
    
    async def get_context_summary(self) -> str:
        """组装用于注入上下文的完整记忆摘要
        
        注入策略（时间窗口全量注入 + 窗口关闭后压缩替代）：
        - 月总：所有活跃的月总（覆盖历史月份）
        - 周总：当月所有活跃的周总（月末压缩为月总后归档）
        - 日总：当周所有活跃的��总（周末压缩为周��后归档）
        - 轮总：当天所有活跃的轮总（日末压缩为日总后归档）
        """
        db = await get_db()
        try:
            parts = []
            
            # 季总：所有活跃的（每季度一条，覆盖更长周期的宏观记忆）
            cursor = await db.execute(
                "SELECT content, created_at FROM summaries WHERE tag = 'quarterly' AND is_active = 1 ORDER BY created_at ASC"
            )
            rows = await cursor.fetchall()
            if rows:
                quarterly_parts = [r['content'] for r in rows]
                parts.append(f"[宏观记忆·季度] {'；'.join(quarterly_parts)}")

            # 月总：所有活跃的（每月一条，覆盖长期记忆）
            cursor = await db.execute(
                "SELECT content, created_at FROM summaries WHERE tag = 'monthly' AND is_active = 1 ORDER BY created_at ASC"
            )
            rows = await cursor.fetchall()
            if rows:
                monthly_parts = [r['content'] for r in rows]
                parts.append(f"[长期记忆·月度] {'；'.join(monthly_parts)}")
            
            # 周总：当月所有活跃的（月末归档后由月总替代）
            cursor = await db.execute(
                "SELECT content, created_at FROM summaries WHERE tag = 'weekly' AND is_active = 1 ORDER BY created_at ASC"
            )
            rows = await cursor.fetchall()
            if rows:
                weekly_parts = [r['content'] for r in rows]
                parts.append(f"[本月记忆·周度({len(rows)}条)] {'；'.join(weekly_parts)}")
            
            # 日总：当周所有活跃的（周末归档后由周总替代）
            cursor = await db.execute(
                "SELECT content, created_at FROM summaries WHERE tag = 'daily' AND is_active = 1 ORDER BY created_at ASC"
            )
            rows = await cursor.fetchall()
            if rows:
                daily_parts = [r['content'] for r in rows]
                parts.append(f"[本周记忆·日度({len(rows)}条)] {'；'.join(daily_parts)}")
            
            # 轮总：当天所有活跃的（日末归档后由日总替代）
            cursor = await db.execute(
                "SELECT content, created_at FROM summaries WHERE tag = 'round' AND is_active = 1 ORDER BY created_at ASC"
            )
            rows = await cursor.fetchall()
            if rows:
                round_parts = [r['content'] for r in rows]
                parts.append(f"[今日记忆·轮次({len(rows)}条)] {'；'.join(round_parts)}")
            
            if not parts:
                return None
            
            return "\n".join(parts)
        finally:
            await db.close()
    
    # ==================== 通用工具方法 ====================
    
    async def _save_summary(self, tag: str, level: str, content: str,
                            msg_count: int = 0, period_start: str = None, period_end: str = None,
                            category: str = None, valence: float = None, arousal: float = None, anchor: str = None, tags: str = None):
        """保存总结到数据库"""
        now_bj = now_cst().strftime('%Y-%m-%d %H:%M:%S')
        db = await get_db()
        try:
            await db.execute(
                """INSERT INTO summaries 
                   (conversation_id, level, tag, content, message_range_start, message_range_end,
                    period_start, period_end, is_active, token_count, category, valence, arousal, anchor, tags, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)""",
                ('_global_', level, tag, content, 0, msg_count,
                 period_start, period_end, len(content), category, valence, arousal, anchor, tags, now_bj)
            )
            await db.commit()
            logger.info(f"[SUMMARIZER] {tag}已保存 ({len(content)} 字符, 分类={category}, valence={valence}, arousal={arousal}, anchor={anchor}, tags={tags})")
        except Exception as e:
            logger.error(f"[SUMMARIZER] 保存{tag}失败: {e}")
        finally:
            await db.close()
    
    # 分类 -> 窗口名前缀映射
    CATEGORY_WINDOW_MAP = {
        '技术': '技术窗',
        '学习': '学习窗',
        '日常': '主窗口',
    }
    
    async def _auto_assign_window(self, category: str, conversation_id: str = None):
        """根据分类标签，把对话迁移到正确窗口（从默认主窗口迁到技术/学习窗）
        同时批量清理所有 window_id=NULL 的对话到默认主窗口"""
        db = await get_db()
        try:
            # Step 1: 批量清理所有 window_id=NULL 的对话 -> ���配到最新主窗口
            cursor = await db.execute(
                "SELECT id FROM windows WHERE name LIKE '主窗口%' ORDER BY id DESC LIMIT 1"
            )
            default_window = await cursor.fetchone()
            if default_window:
                default_wid = default_window[0]
                result = await db.execute(
                    "UPDATE conversations SET window_id = ? WHERE window_id IS NULL",
                    (default_wid,)
                )
                if result.rowcount > 0:
                    logger.info(f"[SUMMARIZER] 批量分配 {result.rowcount} 个未归类对话到主窗口 (id={default_wid})")
            
            # Step 2: 如果分类不是日常，把当前对话迁移到对应窗口
            prefix = self.CATEGORY_WINDOW_MAP.get(category)
            if prefix and prefix != '主窗口' and conversation_id:
                cursor = await db.execute(
                    "SELECT id, name FROM windows WHERE name LIKE ? ORDER BY id DESC LIMIT 1",
                    (f"{prefix}%",)
                )
                target_window = await cursor.fetchone()
                if target_window:
                    target_wid = target_window[0]
                    target_name = target_window[1]
                    await db.execute(
                        "UPDATE conversations SET window_id = ? WHERE conversation_id = ?",
                        (target_wid, conversation_id)
                    )
                    logger.info(f"[SUMMARIZER] 对��� {conversation_id} 迁移到窗口 '{target_name}' (id={target_wid})")
            
            await db.commit()
        except Exception as e:
            logger.error(f"[SUMMARIZER] 自动窗口分配失败: {e}")
        finally:
            await db.close()
    
    def _empty_summary(self) -> str:
        """返回空摘要"""
        return "本轮无有效对话内容。"


# ==================== 定时任务 ====================

async def run_daily_cron(target_date: str = None):
    """每天23:59触发的定时任务：生成日总"""
    summarizer = get_summarizer()
    if not target_date:
        target_date = today_cst_str()
    logger.info(f"[CRON] 触发日总生成: {target_date}")
    result = await summarizer.generate_daily_summary(target_date)
    if result:
        logger.info(f"[CRON] 日总生成成功: {len(result)} 字符")
    else:
        logger.warning(f"[CRON] 日总生成跳过或失败")


async def run_weekly_cron(target_date: str = None):
    """每周日23:59触发的定时任务：生成周总"""
    summarizer = get_summarizer()
    if not target_date:
        target_date = today_cst_str()
    logger.info(f"[CRON] 触发周总生成: {target_date}")
    result = await summarizer.generate_weekly_summary(target_date)
    if result:
        logger.info(f"[CRON] 周总生成成功: {len(result)} 字符")



async def run_quarterly_cron(target_quarter: str = None):
    """季度末23:59触发的定时任务：生成季总"""
    summarizer = get_summarizer()
    if not target_quarter:
        now = now_cst()
        current_q = (now.month - 1) // 3 + 1
        target_quarter = f"{now.year}-Q{current_q}"
    logger.info(f"[CRON] 触发季总生成: {target_quarter}")
    result = await summarizer.generate_quarterly_summary(target_quarter)
    if result:
        logger.info(f"[CRON] 季总生成成功: {len(result)} 字符")
    else:
        logger.warning(f"[CRON] 季总生成跳过或失败")

async def run_monthly_cron(target_month: str = None):
    """每月最后一天23:59触发的定时任务：生成月总"""
    summarizer = get_summarizer()
    if not target_month:
        target_month = (now_cst()).strftime('%Y-%m')
    logger.info(f"[CRON] 触发月总生成: {target_month}")
    result = await summarizer.generate_monthly_summary(target_month)
    if result:
        logger.info(f"[CRON] 月总生成成功: {len(result)} 字符")


# 模块级单例
_summarizer = None

def get_summarizer() -> MultiLevelSummarizer:
    global _summarizer
    if _summarizer is None:
        _summarizer = MultiLevelSummarizer()
    return _summarizer