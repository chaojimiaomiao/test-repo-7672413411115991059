#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 行业日报 CodeAct 脚本（HTML模板版）。

每天定时推送 AI 行业日报，按 6 大板块分类展示。

设计要点：
- 6 组搜索关键词覆盖 6 大板块
- LLM 筛选去重、抽取核心事实（Pydantic 结构化输出）
- LLM 按 6 大板块分类生成日报
- HTML 模板渲染 + wkhtmltoimage 生成 PNG
- SQLite 状态库去重
- 输出 computer:// 协议图片链接
"""

import asyncio
import os
import re
import sqlite3
import subprocess
import sys
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional

from codeact_sdk import CodeActSDK
from pydantic import BaseModel, Field

# ===== SDK 工具版本 =====
TOOL_SCHEMA_VERSIONS = {
    "codeact_search_web": "v1_5ac1b0eba8c26f2a",
    "codeact_fetch_web": "v1_2c8d0580b3f93a58",
}

# ===== 常量 =====
TZ = timezone(timedelta(hours=8))
OUTPUT_DIR = "./codeact/output"
STATE_DB = os.path.join(OUTPUT_DIR, "ai_daily_state.db")
LOOKBACK_DAYS = 2
SEARCH_CONCURRENCY = 3
FETCH_CONCURRENCY = 3
LLM_CONCURRENCY = 3
MAX_FETCH_PAGES = 15
FETCH_CONTENT_CHARS = 10000

# HTML 模板
TEMPLATE_PATH = os.path.join(OUTPUT_DIR, "ai_daily_template.html")

# 6 大板块定义
SECTIONS = [
    {"key": "large_model", "title": "大模型动态", "search": "AI大模型 LLM 最新发布 GPT Claude Gemini Llama 2026"},
    {"key": "competition", "title": "比赛/赛事", "search": "AI竞赛 AI比赛 黑客松 AI挑战 Hackathon 2026"},
    {"key": "product", "title": "特别项目/产品", "search": "AI产品发布 AI应用 AI工具 新产品 新平台 2026"},
    {"key": "hardware", "title": "硬核硬件/开发板", "search": "AI芯片 GPU 算力 服务器 硬件 开发板 国产芯片 2026"},
    {"key": "finance", "title": "融资/上市", "search": "AI融资 AI投资 IPO AI公司 上市 2026"},
    {"key": "other", "title": "其他要闻", "search": "AI政策 监管 AI教育 AI医疗 人工智能 行业 2026"},
]


# ===== Pydantic 结构化输出模型 =====

class NewsItem(BaseModel):
    """从搜索结果中抽取的单条新闻候选。"""
    title: str = ""
    summary: str = ""
    source_url: str = ""
    publish_date: str = ""
    category: str = ""


class FilteredNews(BaseModel):
    """LLM 筛选去重后的新闻列表。"""
    items: list[NewsItem] = Field(default_factory=list)
    reason: str = ""


class ExtractedFact(BaseModel):
    """从网页正文中抽取的原子事实。"""
    title: str = ""
    content: str = ""
    source_url: str = ""
    publish_date: str = ""
    category: str = ""


class ExtractedFacts(BaseModel):
    """单页抽取结果。"""
    facts: list[ExtractedFact] = Field(default_factory=list)
    has_new_info: bool = False


class SectionItems(BaseModel):
    """单个板块的新闻条目。"""
    title: str = ""
    summary: str = ""


class DailyReport(BaseModel):
    """LLM 生成的日报结构（按 6 大板块分类）。"""
    sections: dict[str, list[SectionItems]] = Field(default_factory=dict)
    """key 为板块标识（large_model/competition/product/hardware/finance/other）"""


# ===== 工具函数 =====

def build_publish_time_window(lookback_days: int) -> dict:
    """构造 codeact_search_web 的 publish_time 窗口（RFC3339 带时区）。"""
    end = datetime.now(TZ)
    start = end - timedelta(days=lookback_days)
    return {
        "start": start.isoformat(timespec="seconds"),
        "end": end.isoformat(timespec="seconds"),
    }


def norm_url(url: str) -> str:
    """规范化 URL 用于去重。"""
    return (url or "").split("#", 1)[0].split("?", 1)[0].rstrip("/")


def parse_date_str(date_str: str) -> Optional[datetime]:
    """解析多种日期格式。"""
    raw = (date_str or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        pass
    normalized = re.sub(r"([+-]\d{2}:?\d{2})$", "", raw.replace("T", " ")).strip()
    for fmt in [
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
        "%Y年%m月%d日", "%Y/%m/%d", "%Y.%m.%d",
    ]:
        try:
            return datetime.strptime(normalized[: len(datetime.now().strftime(fmt))], fmt)
        except Exception:
            continue
    return None


def truncate_text(text: str, limit: int = 240) -> str:
    """截断过长文本。"""
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[:limit] + "..."


# ===== 状态库 =====

def init_db():
    """初始化 SQLite 状态库。"""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    conn = sqlite3.connect(STATE_DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_sources (
            url TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT NOT NULL,
            is_baseline INTEGER NOT NULL DEFAULT 0,
            items_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def get_seen_urls() -> set:
    """读取已见 URL 集合。"""
    conn = sqlite3.connect(STATE_DB)
    rows = conn.execute("SELECT url FROM seen_sources").fetchall()
    conn.close()
    return {row[0] for row in rows}


def is_baseline() -> bool:
    """判断是否首次运行（baseline 模式）。"""
    conn = sqlite3.connect(STATE_DB)
    row = conn.execute("SELECT COUNT(*) FROM runs").fetchone()
    conn.close()
    return row[0] == 0


def save_seen_urls(items: list[dict]):
    """保存新见 URL 到状态库。"""
    if not items:
        return
    now = datetime.now(TZ).isoformat(timespec="seconds")
    conn = sqlite3.connect(STATE_DB)
    conn.executemany(
        "INSERT OR IGNORE INTO seen_sources (url, title, created_at) VALUES (?, ?, ?)",
        [(item["url"], item.get("title", ""), now) for item in items],
    )
    conn.commit()
    conn.close()


def save_run(is_baseline_run: bool, items_count: int):
    """记录本次运行。"""
    now = datetime.now(TZ).isoformat(timespec="seconds")
    conn = sqlite3.connect(STATE_DB)
    conn.execute(
        "INSERT INTO runs (run_at, is_baseline, items_count) VALUES (?, ?, ?)",
        (now, 1 if is_baseline_run else 0, items_count),
    )
    conn.commit()
    conn.close()


# ===== 搜索阶段 =====

async def search_one(sdk: CodeActSDK, query: str, time_window: dict, sem: asyncio.Semaphore) -> list[dict]:
    """执行单次搜索，返回候选结果列表。"""
    async with sem:
        print(f"[搜索] {query}")
        try:
            result = await sdk.call_tool(
                "codeact_search_web",
                {
                    "query": query,
                    "publish_time": time_window,
                    "response_length": "long",
                },
                schema_version=TOOL_SCHEMA_VERSIONS["codeact_search_web"],
            )
            if not result.get("is_success"):
                print(f"[搜索失败] {query}: {result.get('error', '未知错误')}")
                return []
            # 优先使用结构化 results
            if result.get("results"):
                return [
                    {
                        "title": r.get("title", ""),
                        "url": r.get("url", ""),
                        "snippet": r.get("snippet", ""),
                        "publish_time": r.get("publish_time", ""),
                    }
                    for r in result["results"]
                    if r.get("url")
                ]
            return []
        except Exception as e:
            print(f"[搜索异常] {query}: {e}")
            return []


async def search_all(sdk: CodeActSDK) -> list[dict]:
    """按 6 大板块关键词并发搜索，合并去重。"""
    time_window = build_publish_time_window(LOOKBACK_DAYS)
    sem = asyncio.Semaphore(SEARCH_CONCURRENCY)

    tasks = [search_one(sdk, sec["search"], time_window, sem) for sec in SECTIONS]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    all_items = []
    seen = set()
    for r in results:
        if isinstance(r, Exception):
            print(f"[搜索组异常] {r}")
            continue
        for item in r:
            nurl = norm_url(item["url"])
            if nurl not in seen:
                seen.add(nurl)
                all_items.append(item)

    print(f"[搜索] 合计去重后候选 {len(all_items)} 条")
    return all_items


# ===== 筛选阶段 =====

async def filter_candidates(sdk: CodeActSDK, candidates: list[dict], seen_urls: set) -> list[dict]:
    """用 LLM 从搜索结果中筛选值得 fetch 的新闻，同时去重已见 URL。"""
    # 先排除已见 URL
    new_candidates = [c for c in candidates if norm_url(c.get("url", "")) not in seen_urls]
    print(f"[筛选] 排除已见后剩余 {len(new_candidates)} 条")

    if not new_candidates:
        return []

    # 分批交给 LLM 筛选
    batch_size = 12
    batches = [new_candidates[i : i + batch_size] for i in range(0, len(new_candidates), batch_size)]
    sem = asyncio.Semaphore(LLM_CONCURRENCY)

    async def filter_batch(batch: list[dict], sem: asyncio.Semaphore) -> list[dict]:
        prompt_lines = []
        for i, item in enumerate(batch, 1):
            prompt_lines.append(
                f"{i}. 标题：{item.get('title', '')}\n"
                f"   URL：{item.get('url', '')}\n"
                f"   发布时间：{item.get('publish_time', '') or '未提供'}\n"
                f"   摘要：{truncate_text(item.get('snippet', ''), 200)}"
            )
        prompt = (
            "你是一位 AI 行业分析师。从以下搜索结果中，筛选出与 AI 行业相关的、有实质内容的新闻（排除纯广告、无关内容）。\n"
            "返回筛选后的新闻列表，每条包含 title/summary/source_url/publish_date/category。\n"
            "category 可选：large_model（大模型动态）、competition（比赛/赛事）、product（特别项目/产品）、hardware（硬核硬件/开发板）、finance（融资/上市）、other（其他要闻）。\n"
            "summary 为一句话摘要（30字以内）。\n\n"
            + "\n\n".join(prompt_lines)
        )
        async with sem:
            try:
                filtered = await sdk.call_llm(
                    messages=[{"role": "user", "content": prompt}],
                    response_format=FilteredNews,
                    model="kimi-128k",
                )
                # 把 LLM 返回的 URL 映射回原始候选
                selected_urls = {norm_url(item.source_url) for item in filtered.items if item.source_url}
                return [c for c in batch if norm_url(c.get("url", "")) in selected_urls]
            except Exception as e:
                print(f"[筛选异常] {e}")
                # 筛选失败时返回整批作为降级
                return batch

    batch_results = await asyncio.gather(
        *(filter_batch(b, sem) for b in batches),
        return_exceptions=True,
    )

    selected = []
    for r in batch_results:
        if isinstance(r, Exception):
            continue
        selected.extend(r)

    print(f"[筛选] LLM 筛选后 {len(selected)} 条")
    return selected


# ===== 抓取阶段 =====

async def fetch_page(sdk: CodeActSDK, item: dict, sem: asyncio.Semaphore) -> Optional[dict]:
    """抓取单个页面正文。"""
    url = item.get("url", "")
    async with sem:
        try:
            result = await sdk.call_tool(
                "codeact_fetch_web",
                {"url": url},
                schema_version=TOOL_SCHEMA_VERSIONS["codeact_fetch_web"],
            )
            if result.get("is_success") and result.get("content"):
                content = result["content"][:FETCH_CONTENT_CHARS]
                return {
                    "title": item.get("title", "") or result.get("title", ""),
                    "url": url,
                    "snippet": item.get("snippet", ""),
                    "publish_time": item.get("publish_time", ""),
                    "content": content,
                }
            else:
                print(f"[抓取失败] {url}: {result.get('error', '无内容')}")
                return None
        except Exception as e:
            print(f"[抓取异常] {url}: {e}")
            return None


async def fetch_all(sdk: CodeActSDK, candidates: list[dict]) -> list[dict]:
    """并发抓取所有候选页面。"""
    sem = asyncio.Semaphore(FETCH_CONCURRENCY)
    # 限制抓取数量
    to_fetch = candidates[:MAX_FETCH_PAGES]
    print(f"[抓取] 开始抓取 {len(to_fetch)} 个页面")

    tasks = [fetch_page(sdk, item, sem) for item in to_fetch]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    pages = []
    for r in results:
        if isinstance(r, Exception) or r is None:
            continue
        pages.append(r)

    print(f"[抓取] 成功 {len(pages)} 个页面")
    return pages


# ===== 事实抽取阶段 =====

async def extract_facts_from_page(sdk: CodeActSDK, page: dict, sem: asyncio.Semaphore) -> list[ExtractedFact]:
    """从单个页面正文中抽取原子事实。"""
    content = page.get("content", "")
    if not content:
        return []

    prompt = (
        "你是一位 AI 行业分析师。从以下网页正文中抽取与 AI 行业相关的核心事实。\n"
        "每条事实包含：title（标题）、content（一句话核心事实，50字以内）、"
        "source_url（来源URL）、publish_date（发布日期，如能从正文判断）、"
        "category（分类：large_model/competition/product/hardware/finance/other）。\n"
        "如果该页面无 AI 相关实质内容，设置 has_new_info=false。\n\n"
        f"来源URL：{page.get('url', '')}\n"
        f"页面标题：{page.get('title', '')}\n\n"
        f"正文：\n{content[:6000]}"
    )

    async with sem:
        try:
            result = await sdk.call_llm(
                messages=[{"role": "user", "content": prompt}],
                response_format=ExtractedFacts,
                model="kimi-128k",
            )
            if result.has_new_info and result.facts:
                # 确保 source_url 有值
                for fact in result.facts:
                    if not fact.source_url:
                        fact.source_url = page.get("url", "")
                return result.facts
            return []
        except Exception as e:
            print(f"[抽取异常] {page.get('url', '')}: {e}")
            return []


async def extract_all_facts(sdk: CodeActSDK, pages: list[dict]) -> list[ExtractedFact]:
    """并发从所有页面抽取事实。"""
    sem = asyncio.Semaphore(LLM_CONCURRENCY)
    tasks = [extract_facts_from_page(sdk, page, sem) for page in pages]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    all_facts = []
    for r in results:
        if isinstance(r, Exception):
            continue
        all_facts.extend(r)

    print(f"[抽取] 合计抽取 {len(all_facts)} 条事实")
    return all_facts


# ===== 日报生成阶段 =====

async def generate_report(sdk: CodeActSDK, facts: list[ExtractedFact], is_baseline_run: bool) -> DailyReport:
    """基于核验事实生成按 6 大板块分类的日报。"""
    today = datetime.now(TZ).strftime("%Y年%m月%d日")

    facts_text = ""
    for i, fact in enumerate(facts, 1):
        facts_text += (
            f"{i}. [{fact.category}] {fact.title}\n"
            f"   摘要：{fact.content}\n"
            f"   来源：{fact.source_url}\n"
            f"   日期：{fact.publish_date}\n\n"
        )

    section_keys = "large_model, competition, product, hardware, finance, other"
    baseline_note = "\n注意：本次为首次运行（baseline模式），部分新闻可能非当日新增。\n" if is_baseline_run else ""

    prompt = (
        f"你是一位 AI 行业日报编辑。请基于以下已核验的 AI 行业事实，生成一份按 6 大板块分类的日报。\n\n"
        f"日期：{today}\n"
        f"{baseline_note}\n"
        f"板块分类（key）：{section_keys}\n"
        f"  - large_model: 大模型动态（LLM、GPT、Claude、Gemini等模型发布/更新）\n"
        f"  - competition: 比赛/赛事（AI竞赛、黑客松等）\n"
        f"  - product: 特别项目/产品（AI产品发布、新应用、新平台）\n"
        f"  - hardware: 硬核硬件/开发板（AI芯片、GPU、算力、服务器）\n"
        f"  - finance: 融资/上市（AI公司融资、IPO、投资）\n"
        f"  - other: 其他要闻（政策、监管、教育、医疗等）\n\n"
        f"要求：\n"
        f"1. 将每条事实归入最匹配的板块\n"
        f"2. 每个板块 2-4 条，按重要性排序\n"
        f"3. 如果某个板块没有相关新闻，该板块返回空列表\n"
        f"4. title 控制在 20 字以内，summary 一句话 30 字以内\n"
        f"5. 只能基于以下事实生成，不得编造\n\n"
        f"以下为核验事实：\n\n{facts_text}"
    )

    try:
        report = await sdk.call_llm(
            messages=[{"role": "user", "content": prompt}],
            response_format=DailyReport,
            model="kimi-128k",
        )
        return report
    except Exception as e:
        print(f"[报告生成异常] {e}")
        # 降级：按 category 字段手动分类
        sections: dict[str, list[SectionItems]] = {}
        for fact in facts[:20]:
            key = fact.category or "other"
            if key not in ("large_model", "competition", "product", "hardware", "finance", "other"):
                key = "other"
            sections.setdefault(key, []).append(SectionItems(
                title=fact.title,
                summary=fact.content,
            ))
        return DailyReport(sections=sections)


def _fallback_report() -> DailyReport:
    """无事实时的兜底日报结构。"""
    return DailyReport(sections={"other": [SectionItems(title="今日暂无新闻", summary="未检索到新的 AI 行业动态")]})


# ===== 图片生成（HTML 模板 + wkhtmltoimage） =====

def _build_section_html(section_def: dict, items: list[SectionItems]) -> str:
    """生成单个板块的 HTML。如果没有条目返回空字符串（省略该板块）。"""
    if not items:
        return ""
    items_html = ""
    for item in items:
        title = item.title or "新闻"
        summary = item.summary or ""
        display = title if not summary else f"{title}：{summary}"
        # HTML 转义
        display = display.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        items_html += f'    <div class="news-item"><span class="dot">·</span>{display}</div>\n'

    section_title = section_def["title"]
    return f"""  <div class="section">
    <div class="section-header">{section_title}</div>
    <div class="section-body">
{items_html}    </div>
  </div>"""


def _crop_bottom_whitespace(png_path: str) -> str:
    """裁切图片底部空白区域，返回裁切后的路径"""
    try:
        from PIL import Image
        import numpy as np
    except ImportError:
        return png_path

    img = Image.open(png_path)
    arr = np.array(img.convert("RGB"))
    is_content = np.any(arr < 252, axis=2)
    row_has_content = is_content.any(axis=1)
    content_rows = np.where(row_has_content)[0]
    if len(content_rows) == 0:
        return png_path

    bottom = content_rows[-1]
    # 保留 24px 底部余量避免裁掉内容
    crop_bottom = min(bottom + 24, img.height)
    if img.height - crop_bottom < 30:
        # 空白不到 30px，无需裁切
        return png_path

    cropped = img.crop((0, 0, img.width, crop_bottom))
    # 优化压缩保存
    cropped.save(png_path, optimize=True)
    print(f"[裁切] {img.height}px → {crop_bottom}px，节省 {img.height - crop_bottom}px 空白")
    return png_path



def _generate_summary_text(report: "DailyReport") -> str:
    """生成4行版今日导读（贴图号正文用）"""
    EMOJI_MAP = {
        "large_model": "🤖",
        "competition": "🏆",
        "product": "🚀",
        "hardware": "🔧",
        "finance": "💰",
        "other": "💬",
    }
    SHORT_NAME_MAP = {
        "large_model": "大模型",
        "competition": "AI赛",
        "product": "产品",
        "hardware": "硬件",
        "finance": "融资",
        "other": "其它",
    }

    lines = ["今日导读："]

    # 按板块顺序，每个板块取 1 条，凑够 4 条为止
    picked = 0
    for sec in SECTIONS:
        if picked >= 4:
            break
        key = sec["key"]
        items = report.sections.get(key, [])
        if not items:
            continue
        item = items[0]
        title = item.title.strip()
        emoji = EMOJI_MAP.get(key, "📌")
        short_name = SHORT_NAME_MAP.get(key, sec["title"])
        lines.append(f"{emoji} {short_name}：{title}")
        picked += 1

    # 用 \n 分隔（每行只 1 个换行，避免前端 fetch+解析后行间出现空行）
    return "\n".join(lines)


def _save_summary_file(summary_text: str) -> str:
    """保存文字摘要为HTML文件（带UTF-8编码声明），用于固定URL

    设计：极简 HTML，无 JS/无按钮。摘要文本由调用方保证每行用 \\n\\n 分隔
    （由 _generate_summary_text 控制），前端 fetch+解析后每行自然带换行。
    """
    latest_path = os.path.join(OUTPUT_DIR, "ai_daily_summary.html")

    from html import escape as _html_escape
    safe_text = _html_escape(summary_text)

    html_content = (
        "<!DOCTYPE html>\n"
        "<html lang='zh-CN'>\n"
        "<head>\n"
        "<meta charset='UTF-8'>\n"
        "<meta http-equiv='Content-Type' content='text/html; charset=UTF-8'>\n"
        "<title>AI日报摘要</title>\n"
        "</head>\n"
        "<body>\n"
        f"<pre style='font-family:sans-serif;font-size:15px;line-height:1.8;color:#333;'>{safe_text}</pre>\n"
        "</body>\n"
        "</html>"
    )
    with open(latest_path, "w", encoding="utf-8") as f:
        f.write(html_content)
    print(f"[文字摘要] 已保存: {latest_path} ({len(summary_text)}字)")
    return latest_path


def generate_image(report: DailyReport) -> str:
    """根据 DailyReport 通过 HTML 模板生成日报图片，返回保存路径。"""
    # 1. 读取模板
    if not os.path.exists(TEMPLATE_PATH):
        raise FileNotFoundError(f"HTML 模板不存在: {TEMPLATE_PATH}")
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    # 2. 填充日期
    now = datetime.now(TZ)
    weekday_names = ["日", "一", "二", "三", "四", "五", "六"]
    date_str = f"{now.year}年{now.month}月{now.day}日 星期{weekday_names[now.weekday()]}"
    html = html.replace("{date}", date_str)

    # 3. 填充 6 大板块
    for sec in SECTIONS:
        key = sec["key"]
        items = report.sections.get(key, [])
        # 每个板块最多 4 条
        items = items[:4]
        section_html = _build_section_html(sec, items)
        html = html.replace(f"{{section_{SECTIONS.index(sec) + 1}}}", section_html)

    # 4. 写入临时 HTML 文件
    date_tag = now.strftime("%Y%m%d")
    tmp_html = os.path.join(OUTPUT_DIR, f"ai_daily_{date_tag}.html")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    with open(tmp_html, "w", encoding="utf-8") as f:
        f.write(html)

    # 5. 用 wkhtmltoimage 转 PNG
    png_path = os.path.join(OUTPUT_DIR, f"ai_daily_{date_tag}.png")
    cmd = [
        "wkhtmltoimage",
        "--width", "1080",
        "--encoding", "utf-8",
        "--enable-local-file-access",
        tmp_html,
        png_path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            print(f"[wkhtmltoimage 错误] {result.stderr}")
            raise RuntimeError(f"wkhtmltoimage 失败: {result.stderr[:200]}")
    except FileNotFoundError:
        raise RuntimeError("wkhtmltoimage 未安装，无法生成图片")

    # 6. 裁切底部空白
    png_path = _crop_bottom_whitespace(png_path)

    # 7. 同步到固定文件名，生成可复用的固定 URL
    latest_path = os.path.join(OUTPUT_DIR, "ai_daily_latest.png")
    import shutil
    shutil.copy2(png_path, latest_path)
    print(f"[固定URL] 已同步到: {latest_path}")

    print(f"[图片] 已保存: {png_path}")
    return png_path


# ===== 主流程 =====

async def main():
    result_mode = sys.argv[1] if len(sys.argv) > 1 else "notify"

    print(f"[参数] result_mode={result_mode}")

    sdk = CodeActSDK()

    try:
        # 初始化状态库
        init_db()
        seen_urls = get_seen_urls()
        baseline_run = is_baseline()
        print(f"[状态] 已见URL数={len(seen_urls)}, baseline={baseline_run}")

        # 1. 搜索
        candidates = await search_all(sdk)
        if not candidates:
            report = _fallback_report()
            img_path = generate_image(report)
            abs_path = os.path.abspath(img_path)
            today = datetime.now(TZ).strftime("%Y年%m月%d日")
            await sdk.submit_result(
                result_mode="notify",
                status="success",
                message=f"[AI日报](computer://{abs_path})\n\n{today} 未检索到新的 AI 行业动态。",
            )
            return

        # 2. 筛选去重
        filtered = await filter_candidates(sdk, candidates, seen_urls)
        if not filtered:
            report = _fallback_report()
            img_path = generate_image(report)
            abs_path = os.path.abspath(img_path)
            today = datetime.now(TZ).strftime("%Y年%m月%d日")
            await sdk.submit_result(
                result_mode="notify",
                status="success",
                message=f"[AI日报](computer://{abs_path})\n\n{today} 未发现新的 AI 行业动态（所有结果均为已报道内容）。",
            )
            return

        # 3. 抓取正文
        pages = await fetch_all(sdk, filtered)
        items_count = 0

        if not pages:
            # 降级：用搜索摘要生成日报
            print("[降级] 无成功抓取页面，使用搜索摘要生成日报")
            simple_facts = []
            for item in filtered[:8]:
                simple_facts.append(ExtractedFact(
                    title=item.get("title", ""),
                    content=truncate_text(item.get("snippet", ""), 50),
                    source_url=item.get("url", ""),
                    publish_date=item.get("publish_time", ""),
                    category="other",
                ))
            report = await generate_report(sdk, simple_facts, baseline_run)
            items_count = len(simple_facts)
        else:
            # 4. 抽取事实
            facts = await extract_all_facts(sdk, pages)
            if not facts:
                # 降级：用搜索摘要
                print("[降级] 未抽取到事实，使用搜索摘要")
                facts = []
                for item in filtered[:8]:
                    facts.append(ExtractedFact(
                        title=item.get("title", ""),
                        content=truncate_text(item.get("snippet", ""), 50),
                        source_url=item.get("url", ""),
                        publish_date=item.get("publish_time", ""),
                        category="other",
                    ))

            # 5. 生成日报
            report = await generate_report(sdk, facts, baseline_run)
            items_count = len(facts)

        # 6. 写入状态（成功后）
        new_items = [
            {"url": page.get("url", ""), "title": page.get("title", "")}
            for page in pages
        ]
        for item in filtered:
            nurl = norm_url(item.get("url", ""))
            if nurl not in {norm_url(p.get("url", "")) for p in pages}:
                new_items.append({"url": item.get("url", ""), "title": item.get("title", "")})

        save_seen_urls(new_items)
        save_run(baseline_run, items_count)

        # 7. 生成图片
        img_path = generate_image(report)
        abs_path = os.path.abspath(img_path)

        # 8. 生成文字摘要并保存到固定文件
        summary_text = _generate_summary_text(report)
        summary_path = _save_summary_file(summary_text)

        # 9. 提交结果
        n_news = sum(len(v) for v in report.sections.values())
        section_summary = []
        for sec in SECTIONS:
            items = report.sections.get(sec["key"], [])
            if items:
                section_summary.append(f"{sec['title']}: {len(items)}条")

        summary_lines = [f"[AI日报](computer://{abs_path})", ""]
        summary_lines.append(" | ".join(section_summary) if section_summary else "今日暂无新闻")
        summary_lines.append("")
        summary_lines.append(f"共收录 {n_news} 条 AI 行业新闻")

        actual_mode = result_mode if result_mode != "auto" else "notify"
        await sdk.submit_result(
            result_mode=actual_mode,
            status="success",
            message="\n".join(summary_lines),
            data={
                "image_path": abs_path,
                "items_count": n_news,
                "is_baseline": baseline_run,
            },
        )

    except Exception as e:
        traceback.print_exc()
        await sdk.submit_result(
            result_mode="notify",
            status="error",
            message=f"AI 日报生成失败：{e}",
            data={"error_type": type(e).__name__},
        )


if __name__ == "__main__":
    asyncio.run(main())


# ===== 主流程 =====