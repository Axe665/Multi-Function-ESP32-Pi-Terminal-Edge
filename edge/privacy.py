"""文本脱敏：建议文案进库前先过一遍。

方案 8.2 要求「建议文案不含姓名、地名、设备序列号；生成后跑正则 + 词典二次过滤」。
正则处理号码类，词典处理姓名/地名。命中次数进 counters，审计页可查。
"""
from __future__ import annotations

import re
from typing import Iterable

# 号码类：先匹配更长的结构化实体（证件、邮箱、设备序列号），最后匹配手机号，
# 避免 11 位手机号规则把 18 位身份证等长实体截成半截。
# 中文/英文标签混排时不使用 \b：Python 的 \w 包含汉字，`\b序列号` 会在
# 「设备序列号」这类无空格中文上下文里失效。
PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),
     "[证件号]", "id_card"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[邮箱]", "email"),
    (re.compile(r"(?<![A-Za-z0-9])(?:设备序列号|设备号|序列号|SNR|SN)[:：]?\s*[A-Z0-9][A-Z0-9-]{5,}(?![A-Za-z0-9-])"),
     "[设备号]", "serial"),
    (re.compile(r"(?<![A-Za-z0-9])(?:mt|orpi)-[a-z0-9-]{3,}(?![A-Za-z0-9-])", re.I),
     "[设备号]", "device_id"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[手机号]", "phone"),
]

# 词典：姓氏 + 常见地名后缀。命中即替换，不做 NER。
SURNAMES = "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄和穆萧尹"
HONORIFICS = ["先生", "女士", "老师", "阿姨", "叔叔", "大爷", "大妈", "医生", "护士"]
PLACES = ["北京市", "上海市", "广州市", "深圳市", "杭州市", "成都市", "武汉市", "西安市",
          "朝阳区", "海淀区", "浦东新区", "天河区", "西湖区", "高新区", "开发区"]


def _extra_terms() -> Iterable[str]:
    """部署方可以往 data/blocklist.txt 里加自己的词（一行一个）。"""
    from . import config
    path = config.DATA_DIR / "blocklist.txt"
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")]


def scrub(text: str) -> tuple[str, dict[str, int]]:
    """返回 (清洗后的文本, {规则: 命中次数})。没有命中就是原样返回。"""
    hits: dict[str, int] = {}
    out = text
    for pattern, replacement, tag in PATTERNS:
        out, n = pattern.subn(replacement, out)
        if n:
            hits[tag] = hits.get(tag, 0) + n

    # 姓氏 + 敬称：只处理「张先生」「李女士」这种明确指人的写法
    for h in HONORIFICS:
        pattern = re.compile(rf"[{SURNAMES}]{{1,2}}{h}")
        out, n = pattern.subn("[姓名]", out)
        if n:
            hits["name"] = hits.get("name", 0) + n

    for place in PLACES:
        if place in out:
            hits["place"] = hits.get("place", 0) + out.count(place)
            out = out.replace(place, "[地名]")

    for term in _extra_terms():
        if term in out:
            hits["blocklist"] = hits.get("blocklist", 0) + out.count(term)
            out = out.replace(term, "[已屏蔽]")

    return out, hits
