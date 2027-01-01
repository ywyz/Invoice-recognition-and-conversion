"""Conservative comparison keys. Always keep the original name on the receipt."""
from __future__ import annotations

import re
import unicodedata

# Only known food suffixes can be followed by a supplier's F marker.
_FOOD_SUFFIXES = (
    "五花肉", "猪肉", "后腿肉", "前腿肉", "肋条肉", "夹心肉", "瘦肉", "精肉", "碎肉", "里脊肉",
    "猪排", "排骨", "仔排", "肋排", "小排", "大排", "筒骨", "猪蹄", "猪肝", "猪肚", "猪腰",
    "牛肉", "牛腱", "牛腩", "羊肉", "鸡肉", "鸡腿", "鸡翅", "鸭肉", "草鱼", "鲫鱼", "鲈鱼",
    "巴沙鱼", "虾仁", "鸡蛋", "鹌鹑蛋", "鸭蛋", "豆腐", "香干", "百叶", "腐竹", "素鸡",
    "牛奶", "酸奶", "鲜奶", "纯奶", "土豆", "马铃薯", "西红柿", "番茄", "冬瓜", "黄瓜",
    "小葱", "生姜", "蒜头", "萝卜", "白菜", "青菜", "青椒", "苹果", "香蕉", "葡萄", "西瓜", "龙眼", "桂圆",
)


def _suffixes(name: str) -> tuple[str, str]:
    text = "".join(unicodedata.normalize("NFKC", name or "").casefold().split()).strip("*")
    text = re.sub(r"(?<![0-9a-z克斤袋盒包])\*|\*(?!\d)", "", text)
    # Keep internal multiplication markers (120g*10) and unknown model letters.
    if text.endswith("f") and text[:-1].removesuffix("(kg)").removesuffix("(散装)").endswith(_FOOD_SUFFIXES):
        text = text[:-1]
    hint = "kg" if text.endswith("(kg)") else ""
    if hint:
        text = text[:-4]
        if text.endswith("f") and text[:-1].endswith(_FOOD_SUFFIXES):
            text = text[:-1]
    return text, hint


def match_name(name: str) -> str:
    """Compare 带皮五花肉Ｆ（KG） as 带皮五花肉, retaining skin and other qualifiers."""
    return _suffixes(name)[0]


def unit_hint(name: str) -> str:
    """A trailing (KG) is a hint only. Never replace a receipt's printed unit."""
    return _suffixes(name)[1]
