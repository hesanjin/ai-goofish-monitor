"""
AI 选品拓词服务：
按闲鱼二手套利标品原则（高标准化、明确单规格、易验货、散户吃灰率高），
借助已配置的 OpenAI 兼容模型批量生成精确候选词，不触发任何闲鱼抓取。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Optional

from src.infrastructure.external.ai_client import AIClient
from src.infrastructure.persistence.storage_names import normalize_keyword_slug

DEFAULT_EXPAND_MIN_PRICE = 400
DEFAULT_EXPAND_MAX_PRICE = 3000
DEFAULT_EXPAND_COUNT = 12
MIN_EXPAND_COUNT = 3
MAX_EXPAND_COUNT = 20
EXPANDER_MAX_OUTPUT_TOKENS = 4096

_THINK_BLOCK_RE = re.compile(
    r"<(?:think|thinking)>.*?</(?:think|thinking)>",
    re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_THINK_RE = re.compile(r"<(?:think|thinking)>", re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.IGNORECASE | re.DOTALL)

LlmCaller = Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class ExpandedKeywordItem:
    keyword: str
    category: str
    reason: str
    estimated_price_range: str
    already_exists: bool = False


def build_keyword_expansion_prompt(
    direction: str,
    *,
    min_price: int = DEFAULT_EXPAND_MIN_PRICE,
    max_price: int = DEFAULT_EXPAND_MAX_PRICE,
    exclude_hints: str = "",
    count: int = DEFAULT_EXPAND_COUNT,
    existing_keywords: Iterable[str] = (),
) -> str:
    """构造强约束 JSON 选品拓词 Prompt。"""
    clean_direction = str(direction or "").strip()
    clean_exclude = str(exclude_hints or "").strip()
    existing_list = [str(k).strip() for k in existing_keywords if str(k).strip()][:40]
    existing_text = "、".join(existing_list) if existing_list else "无"

    exclude_block = f"\n- 避开方向：{clean_exclude}" if clean_exclude else ""
    return f"""你是精通中国闲鱼二手实物套利（低买高卖）的选品分析师。
请根据用户需求，推荐 {count} 个适合在闲鱼做「个人闲置捡漏」的精确标准品搜索关键词。

### 选品需求
- 探索方向：{clean_direction}
- 目标二手价位带：¥{min_price} ~ ¥{max_price}{exclude_block}
- 用户选品池中已有的词（尽量避免重复）：{existing_text}

### 必须严格遵守的硬性规则
1. **精确到单规格型号**：必须包含具体型号（以及手机/平板/电纸书/掌机等品类的明确容量或版本），例如 `佳明 255`、`文石 leaf3`、`适马 30 1.4 索尼`、`kindle oasis 3 32g`。严禁输出泛词（如“运动手表”“降噪耳机”“单反相机”）。
2. **偏次红海、高散户**：优先挑选个人买后容易吃灰、换代抛售多、验货简单、职业贩子相对不那么垄断的标准品。
3. **贴合闲鱼搜索习惯**：关键词简短自然（2~5 个词，空格分隔），不要带营销词或标点符号。
4. **严格 JSON 输出**：只输出一个合法 JSON 数组，不要输出任何额外解释文字。每个对象必须包含字段：
   - `keyword`: 字符串，闲鱼搜索词
   - `category`: 字符串，归属子品类短标签（2~8字）
   - `reason`: 字符串，30字以内说明为何散户多/易验货
   - `estimated_price_range`: 字符串，预估二手价位带（如 `¥1200~1600`）
"""


def _strip_reasoning_and_extract_json(raw_text: str) -> Any:
    text = str(raw_text or "").strip()
    stripped = _THINK_BLOCK_RE.sub("", text).strip()
    if _UNCLOSED_THINK_RE.search(stripped):
        raise ValueError("AI 思考过程过长导致 JSON 被截断，请重试或调小生成数量。")
    if not stripped:
        raise ValueError("AI 未返回任何候选词内容。")

    fenced = _FENCED_JSON_RE.search(stripped)
    candidate = fenced.group(1).strip() if fenced else stripped

    for attempt_text in (candidate,):
        try:
            return json.loads(attempt_text)
        except json.JSONDecodeError:
            pass

    # 兜底截取首个 [...] 数组片段
    arr_start = candidate.find("[")
    arr_end = candidate.rfind("]")
    if arr_start != -1 and arr_end > arr_start:
        try:
            return json.loads(candidate[arr_start : arr_end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"AI 返回的候选词 JSON 解析失败：{exc}") from exc

    raise ValueError("AI 返回格式不是有效的 JSON 数组，请重试。")


def parse_expanded_keywords_response(
    raw_text: str,
    *,
    existing_slugs: Iterable[str] = (),
    max_count: int = DEFAULT_EXPAND_COUNT,
) -> list[ExpandedKeywordItem]:
    """解析 AI 返回的候选词 JSON，自动去重、清洗并标记是否已在选品池。"""
    parsed = _strip_reasoning_and_extract_json(raw_text)
    if isinstance(parsed, dict):
        for key in ("items", "keywords", "data", "results"):
            if isinstance(parsed.get(key), list):
                parsed = parsed[key]
                break

    if not isinstance(parsed, list):
        raise ValueError("AI 返回的候选词结构无效（期望 JSON 数组）。")

    existing_set = {
        normalize_keyword_slug(str(s))
        for s in existing_slugs
        if str(s or "").strip()
    }
    seen_slugs: set[str] = set()
    items: list[ExpandedKeywordItem] = []

    for entry in parsed:
        if len(items) >= max_count:
            break
        if isinstance(entry, str):
            raw_kw = entry
            category = "AI 推荐"
            reason = "标准品型号"
            price_range = ""
        elif isinstance(entry, dict):
            raw_kw = str(entry.get("keyword") or entry.get("name") or "")
            category = str(entry.get("category") or "AI 推荐").strip() or "AI 推荐"
            reason = str(entry.get("reason") or "").strip()
            price_range = str(
                entry.get("estimated_price_range") or entry.get("price_range") or ""
            ).strip()
        else:
            continue

        clean_kw = " ".join(raw_kw.strip().split())
        if len(clean_kw) < 2 or any(ch in clean_kw for ch in ("*", "?", "\n", "\r")):
            continue
        slug = normalize_keyword_slug(clean_kw)
        if not slug or slug in seen_slugs:
            continue
        seen_slugs.add(slug)

        items.append(
            ExpandedKeywordItem(
                keyword=clean_kw,
                category=category[:20],
                reason=reason[:80],
                estimated_price_range=price_range[:30],
                already_exists=slug in existing_set,
            )
        )

    if not items:
        raise ValueError("AI 未生成有效的候选关键词，请调整方向描述后重试。")
    return items


async def _default_llm_caller(prompt: str) -> str:
    ai_client = AIClient()
    if not ai_client.is_available():
        raise RuntimeError(
            "未配置可用的 AI 模型，请先在「系统设置 → AI 模型」中配置 API Key 与模型名称。"
        )
    try:
        return await ai_client._call_ai(
            [{"role": "user", "content": prompt}],
            temperature=0.6,
            max_output_tokens=EXPANDER_MAX_OUTPUT_TOKENS,
            enable_json_output=False,
        )
    finally:
        await ai_client.close()


async def expand_arbitrage_keywords(
    direction: str,
    *,
    min_price: int = DEFAULT_EXPAND_MIN_PRICE,
    max_price: int = DEFAULT_EXPAND_MAX_PRICE,
    exclude_hints: str = "",
    count: int = DEFAULT_EXPAND_COUNT,
    existing_keywords: Iterable[str] = (),
    llm_caller: Optional[LlmCaller] = None,
) -> list[ExpandedKeywordItem]:
    """端到端校验参数、调用 AI 生成候选词并解析去重。"""
    clean_direction = str(direction or "").strip()
    if not clean_direction:
        raise ValueError("请输入选品探索方向。")
    if min_price < 0 or max_price <= 0 or min_price >= max_price:
        raise ValueError("目标价位带无效（需满足 0 ≤ 最低价 < 最高价）。")
    if not (MIN_EXPAND_COUNT <= int(count) <= MAX_EXPAND_COUNT):
        raise ValueError(
            f"生成数量须在 {MIN_EXPAND_COUNT}~{MAX_EXPAND_COUNT} 之间。"
        )

    existing_list = [str(k).strip() for k in existing_keywords if str(k).strip()]
    prompt = build_keyword_expansion_prompt(
        clean_direction,
        min_price=int(min_price),
        max_price=int(max_price),
        exclude_hints=exclude_hints,
        count=int(count),
        existing_keywords=existing_list,
    )
    caller = llm_caller or _default_llm_caller
    raw_response = await caller(prompt)
    return parse_expanded_keywords_response(
        raw_response,
        existing_slugs=existing_list,
        max_count=int(count),
    )
