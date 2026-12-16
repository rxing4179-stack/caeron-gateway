"""
Caeron Gateway - 自主多步网页浏览与深度调研引擎
基于 GitHub 开源底座 openai/openai-agents-python 实现：
  由模型自主决定搜什么关键词、点开哪几篇网页精读、是否换词追搜，查透后按原人设输出回复，
  并通过标准 SSE 实时向前端同步搜索/阅读轨迹与全部参考网页来源。
"""

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi.responses import StreamingResponse
from openai import AsyncOpenAI
from agents import Agent, OpenAIChatCompletionsModel, Runner, function_tool, set_tracing_disabled
from agents.stream_events import RawResponsesStreamEvent, RunItemStreamEvent

from exec_router import extract_exec_tags, process_and_route, strip_exec_tags, has_exec_tag
from message_store import store_assistant_response
from web_search import fetch_webpage_text, perform_web_search, search_only

set_tracing_disabled(True)

logger = logging.getLogger("caeron.deep_research")


def _normalize_openai_base_url(api_base_url: str) -> str:
    url = (api_base_url or "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")].rstrip("/")
    if not url.endswith("/v1"):
        url = f"{url}/v1"
    return url


def _msg_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _build_agent_inputs(messages: List[Dict[str, Any]]) -> tuple[str, List[Dict[str, str]]]:
    system_parts: List[str] = []
    history: List[Dict[str, str]] = []

    for msg in messages:
        role = (msg.get("role") or "user").strip()
        text = _msg_to_text(msg.get("content", "")).strip()
        if not text:
            continue
        if role == "system":
            system_parts.append(text)
        elif role in ("user", "assistant"):
            history.append({"role": role, "content": text})

    cst_now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    research_guide = (
        f"【深度联网浏览指引（北京时间 {cst_now}）】\n"
        "用户为本轮开启了「深度浏览」模式，你可以使用 `search_web` 搜索公开网页，并主动调用 `read_webpage` 点开你认为有价值的网页阅读正文：\n"
        "1. 遇到需要查证的问题时，先用 `search_web` 检索关键线索；看到值得细看的链接，用 `read_webpage` 点开阅读全文；若初查信息不够充分，换关键词继续追查，直到掌握完整准确的事实后再作答。\n"
        "2. 查完资料后，保持你原本的人设、语气和习惯直接回复用户，不要暴露底层工具调用指令，也不要编造未查到的网页内容。"
    )
    system_parts.append(research_guide)
    instructions = "\n\n".join(system_parts)

    if not history:
        history = [{"role": "user", "content": "请开始。"}]
    return instructions, history


def _sse_chunk(model_name: str, delta: Dict[str, Any], finish_reason: Optional[str] = None) -> str:
    payload = {
        "id": f"deep-{int(time.time() * 1000)}",
        "object": "chat.completion.chunk",
        "model": model_name,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def stream_deep_research_sse(
    body: Dict[str, Any],
    provider: Dict[str, Any],
    conversation_id: Optional[str] = None,
    source: str = "cradle",
    skip_messages_table: bool = False,
) -> StreamingResponse:
    """运行基于 openai-agents 的自主多步浏览并返回标准 SSE 流。"""
    model_name = (body.get("model") or "").strip()
    messages = body.get("messages") or []
    instructions, input_items = _build_agent_inputs(messages)
    last_user_text = next((m["content"] for m in reversed(input_items) if m["role"] == "user"), "")

    base_url = _normalize_openai_base_url(provider.get("api_base_url", ""))
    api_key = provider.get("api_key", "")
    client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=90.0)
    agent_model = OpenAIChatCompletionsModel(model=model_name, openai_client=client)

    collected_sources: List[Dict[str, str]] = []
    seen_urls = set()

    def _record_source(title: str, url: str) -> bool:
        clean_u = (url or "").strip()
        if not clean_u or clean_u in seen_urls:
            return False
        seen_urls.add(clean_u)
        collected_sources.append({"title": (title or clean_u).strip()[:100], "url": clean_u})
        return True

    @function_tool
    async def search_web(query: str, max_results: int = 5) -> str:
        """搜索互联网公开网页，返回标题、链接和简短摘要，供决定是否进一步点开阅读。"""
        safe_count = max(1, min(8, int(max_results or 5)))
        results = await search_only(query, max_results=safe_count)
        if not results:
            return f"未检索到「{query}」的公开网页结果，请尝试换一组关键词再搜。"
        lines = []
        for idx, item in enumerate(results, 1):
            _record_source(item.get("title", ""), item.get("url", ""))
            lines.append(f"[{idx}] {item.get('title')} | URL: {item.get('url')}")
            if item.get("snippet"):
                lines.append(f"    摘要：{item.get('snippet')}")
        return "\n".join(lines)

    @function_tool
    async def read_webpage(url: str) -> str:
        """点开指定网页链接并读取提取后的正文内容。"""
        page = await fetch_webpage_text(url, max_chars=3600)
        if not page or not page.get("content"):
            return f"无法读取该网页正文（{url}），请尝试点开其他搜索结果或换词检索。"
        _record_source(page.get("title", ""), page.get("url", url))
        return f"标题：{page.get('title')}\n链接：{page.get('url')}\n正文：\n{page.get('content')}"

    agent = Agent(
        name="CaeronDeepBrowser",
        instructions=instructions,
        tools=[search_web, read_webpage],
        model=agent_model,
    )

    async def event_stream():
        collected_answer: List[str] = []
        emitted_content = False

        try:
            # max_turns=25，不做人为强砍额度的低轮次限制，让模型自主查透再答
            result = Runner.run_streamed(agent, input=input_items, max_turns=25)
            last_sent_sources_len = 0

            async for event in result.stream_events():
                if isinstance(event, RawResponsesStreamEvent):
                    data = event.data
                    ev_type = getattr(data, "type", "")
                    if ev_type == "response.output_text.delta":
                        delta_txt = getattr(data, "delta", "")
                        if delta_txt:
                            emitted_content = True
                            collected_answer.append(delta_txt)
                            yield _sse_chunk(model_name, {"content": delta_txt})
                    elif ev_type in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                        r_txt = getattr(data, "delta", "")
                        if r_txt:
                            yield _sse_chunk(model_name, {"reasoning_content": r_txt})

                elif isinstance(event, RunItemStreamEvent):
                    if event.name == "tool_called":
                        raw = getattr(event.item, "raw_item", None)
                        fn_name = getattr(raw, "name", "")
                        args_raw = getattr(raw, "arguments", "") or ""
                        arg_preview = ""
                        try:
                            parsed_args = json.loads(args_raw) if isinstance(args_raw, str) else {}
                            if fn_name == "search_web":
                                arg_preview = f"🔍 自主检索：{parsed_args.get('query', '')}\n"
                            elif fn_name == "read_webpage":
                                arg_preview = f"📖 点开细读：{parsed_args.get('url', '')}\n"
                        except Exception:
                            if fn_name:
                                arg_preview = f"⚙ 调用工具：{fn_name}\n"
                        if arg_preview:
                            yield _sse_chunk(model_name, {"reasoning_content": arg_preview})

                    elif event.name == "tool_output":
                        if len(collected_sources) > last_sent_sources_len:
                            last_sent_sources_len = len(collected_sources)
                            yield _sse_chunk(model_name, {"cradle_sources": collected_sources[:10]})

            if len(collected_sources) > last_sent_sources_len:
                yield _sse_chunk(model_name, {"cradle_sources": collected_sources[:10]})

            yield _sse_chunk(model_name, {}, finish_reason="stop")
            yield "data: [DONE]\n\n"

        except Exception as exc:
            logger.warning(f"[DEEP_RESEARCH] Agent 运行异常（emitted={emitted_content}）: {exc}")
            # 若模型尚未输出正文（例如小众模型不支持 function calling），平滑降级为多页并发精读直聊
            if not emitted_content:
                try:
                    yield _sse_chunk(
                        model_name,
                        {"reasoning_content": "📖 当前模型不支持多轮自主工具，自动切换为多页并发精读：\n"},
                    )
                    search_pack = await perform_web_search(last_user_text, max_results=5)
                    top_results = search_pack.get("results") or []
                    extra_pages = []
                    if top_results:
                        fetched = await asyncio.gather(
                            *[fetch_webpage_text(r["url"], max_chars=2200) for r in top_results[:3]],
                            return_exceptions=True,
                        )
                        extra_pages = [p for p in fetched if isinstance(p, dict) and p.get("content")]

                    for p in extra_pages:
                        _record_source(p.get("title", ""), p.get("url", ""))
                    for r in top_results:
                        _record_source(r.get("title", ""), r.get("url", ""))

                    if collected_sources:
                        yield _sse_chunk(model_name, {"cradle_sources": collected_sources[:10]})

                    fallback_blocks = []
                    if search_pack.get("context"):
                        fallback_blocks.append(search_pack["context"])
                    if extra_pages:
                        fallback_blocks.append(
                            "\n\n".join(
                                f"【精读全文：{p['title']} ({p['url']})】\n{p['content']}"
                                for p in extra_pages
                            )
                        )
                    fallback_msgs = list(messages)
                    if fallback_blocks:
                        fallback_msgs.append({"role": "system", "content": "\n\n".join(fallback_blocks)})

                    stream_resp = await client.chat.completions.create(
                        model=model_name,
                        messages=fallback_msgs,
                        stream=True,
                    )
                    async for chunk in stream_resp:
                        choice = chunk.choices[0] if chunk.choices else None
                        if not choice:
                            continue
                        d = choice.delta
                        r_part = getattr(d, "reasoning_content", None) or getattr(d, "reasoning", None)
                        if r_part:
                            yield _sse_chunk(model_name, {"reasoning_content": r_part})
                        if d.content:
                            collected_answer.append(d.content)
                            yield _sse_chunk(model_name, {"content": d.content})
                    yield _sse_chunk(model_name, {}, finish_reason="stop")
                    yield "data: [DONE]\n\n"
                except Exception as fb_err:
                    logger.error(f"[DEEP_RESEARCH] 降级多页直聊也失败: {fb_err}")
                    yield _sse_chunk(model_name, {"content": f"\n（深度浏览时遇到网络波动：{fb_err}）"})
                    yield "data: [DONE]\n\n"
            else:
                yield "data: [DONE]\n\n"
        finally:
            await client.close()
            if conversation_id and collected_answer:
                full_content = "".join(collected_answer)
                exec_blocks = extract_exec_tags(full_content) if has_exec_tag(full_content) else []
                if exec_blocks:
                    asyncio.create_task(process_and_route(exec_blocks, conversation_id))
                clean_text = strip_exec_tags(full_content)
                clean_text = re.sub(r"<think>[\s\S]*?</think>\s*", "", clean_text).strip()
                try:
                    await store_assistant_response(
                        conversation_id,
                        clean_text,
                        source=source,
                        skip_messages_table=skip_messages_table,
                    )
                except Exception as save_err:
                    logger.error(f"[DEEP_RESEARCH] 存储回复失败: {save_err}")

    safe_name = quote(provider.get("name", "agent"), safe="")
    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Provider": safe_name,
        },
    )
