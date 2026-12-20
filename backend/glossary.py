"""Domain glossary → Whisper decoding hints.

Built-in trilingual term lists (glossary/*.txt, "中文 | 日本語 | English" per line) plus a user glossary
(data/custom_glossary.txt) are turned into:
- hotwords: a token-budgeted term list passed to faster-whisper `hotwords=` (biases spelling of kanji,
  katakana and English acronyms);
- initial_prompt: a short style seed or the previous sentence (keeps context and mixed-script style);
- post-correction rules: user lines "wrong => right".

Terms the lecturer actually used recently are promoted so the limited prompt budget goes where it matters.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from .config import CUSTOM_GLOSSARY_PATH, GLOSSARY_DIR

logger = logging.getLogger("classscribe.glossary")

DOMAIN_ORDER = ["classroom", "politics", "china_politics", "law", "micro", "macro", "econometrics", "finance", "business"]

# Keywords in a note's title / course tag that say which subject glossaries matter most.
DOMAIN_KEYWORDS = {
    "politics": ["政治", "思想", "政策", "行政", "議会", "议会", "選挙", "选举", "国際関係", "国际关系", "politic", "government"],
    "china_politics": ["中国", "中華", "中华", "台湾", "china", "chinese"],
    "law": ["法", "憲", "宪", "刑", "訴訟", "诉讼", "契約", "合同", "law", "legal", "constitution"],
    "micro": ["ミクロ", "微观", "micro", "経済", "经济", "econ"],
    "macro": ["マクロ", "宏观", "macro", "経済", "经济", "econ", "金融政策"],
    "econometrics": ["計量", "计量", "統計", "统计", "econometric", "statistic"],
    "finance": ["金融", "ファイナンス", "投資", "投资", "finance", "invest"],
    "business": ["経営", "经营", "会計", "会计", "商", "マーケ", "营销", "business", "account", "management"],
}

# Prompt prefix naming the lecture topic: strongest cue for choosing between homophones
# (e.g. 国王/国語, 政党/正当, 講義/抗議) without inventing content the lecturer never said.
TOPIC_PROMPT = {
    "ja": "「{topic}」の講義。",
    "zh": "《{topic}》课程。",
    "en": "Lecture: {topic}.",
}
_DEFAULT_TITLE_RE = re.compile(r"^(课堂笔记|講義ノート|Lecture notes|Lecture)\s*[\d\-: ]*$", re.I)


def clean_topic(title: str, course: str = "") -> str:
    """Session title + course tag, minus auto-generated default titles."""
    parts = []
    for p in (course, title):
        p = (p or "").strip()
        if p and not _DEFAULT_TITLE_RE.match(p) and p not in parts:
            parts.append(p)
    return " / ".join(parts)[:60]


def domains_for_topic(topic: str, domains: list[str]) -> list[str]:
    low = (topic or "").lower()
    return [d for d in domains if any(k.lower() in low for k in DOMAIN_KEYWORDS.get(d, []))]

_FULLWIDTH_ALNUM = {c: c - 0xFEE0 for c in list(range(0xFF10, 0xFF1A)) + list(range(0xFF21, 0xFF3B)) + list(range(0xFF41, 0xFF5B))}
_CJK_TERM_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff々・ー]+")
_HIRAGANA_RE = re.compile(r"[\u3040-\u309f]")
_KATAKANA_RE = re.compile(r"[\u30a0-\u30ff]")
_KANJI_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff々]")
_NOT_TERM_RE = re.compile(r"[\s、。，,.!?！？「」『』（）()]")
_ACRONYM_RE = re.compile(r"\(([A-Za-z0-9&/\-\.]{2,10})\)")


@dataclass
class Term:
    zh: str
    ja: str
    en: str

    def for_lang(self, lang: str) -> list[str]:
        acr = _ACRONYM_RE.search(self.en)
        acronym = acr.group(1) if acr else ""
        en_clean = _ACRONYM_RE.sub("", self.en).strip()
        if lang == "ja":
            out = [self.ja]
        elif lang == "zh":
            out = [self.zh]
        else:
            out = [en_clean]
        if acronym and acronym not in out[0]:
            out.append(acronym)
        return [x for x in out if x]

    def all_forms(self) -> list[str]:
        return [x for x in {self.zh, self.ja, _ACRONYM_RE.sub("", self.en).strip()} if x]


def _parse_term_line(line: str) -> Term | None:
    parts = [p.strip() for p in line.split("|")]
    if len(parts) == 1 and parts[0]:
        return Term(parts[0], parts[0], parts[0])
    if len(parts) >= 3:
        return Term(parts[0], parts[1], parts[2])
    if len(parts) == 2:  # "CJK form | English form"
        return Term(parts[0], parts[0], parts[1])
    return None


def parse_glossary_text(text: str) -> tuple[list[Term], list[tuple[str, str]]]:
    terms: list[Term] = []
    rules: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        if "=>" in line:
            wrong, right = (x.strip() for x in line.split("=>", 1))
            if wrong and right:
                rules.append((wrong, right))
                terms.append(Term(right, right, right))
            continue
        # also accept CSV / tab separated
        if "|" not in line and ("\t" in line or "," in line):
            line = line.replace("\t", "|").replace(",", "|")
        t = _parse_term_line(line)
        if t:
            terms.append(t)
    return terms, rules


class Glossary:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._domains: dict[str, list[Term]] = {}
        self._custom_terms: list[Term] = []
        self._rules: list[tuple[str, str]] = []
        self._recent: OrderedDict[str, None] = OrderedDict()  # recently heard terms (any language form)
        self._load_domains()
        self.reload_custom()

    def _load_domains(self) -> None:
        for path in sorted(GLOSSARY_DIR.glob("*.txt")):
            terms, _ = parse_glossary_text(path.read_text(encoding="utf-8"))
            self._domains[path.stem] = terms

    def domains(self) -> list[dict]:
        ids = [d for d in DOMAIN_ORDER if d in self._domains] + [d for d in self._domains if d not in DOMAIN_ORDER]
        return [{"id": d, "count": len(self._domains[d])} for d in ids]

    def domain_terms(self, domain: str) -> list[Term]:
        return list(self._domains.get(domain, []))

    # ---- custom glossary
    def custom_text(self) -> str:
        if CUSTOM_GLOSSARY_PATH.exists():
            return CUSTOM_GLOSSARY_PATH.read_text(encoding="utf-8")
        return ""

    def save_custom(self, text: str) -> dict:
        CUSTOM_GLOSSARY_PATH.write_text(text.replace("\r\n", "\n"), encoding="utf-8")
        return self.reload_custom()

    def reload_custom(self) -> dict:
        terms, rules = parse_glossary_text(self.custom_text())
        with self._lock:
            self._custom_terms = terms
            self._rules = rules
            self._fuzzy_cache = None  # edited terms must take effect even when their number is unchanged
        return {"terms": len(terms), "rules": len(rules)}

    # ---- usage tracking
    def observe(self, text: str, domains: list[str]) -> None:
        """Remember glossary terms that actually appeared in recognised text."""
        if not text:
            return
        with self._lock:
            pool = self._custom_terms + [t for d in domains for t in self._domains.get(d, [])]
            for term in pool:
                for form in term.all_forms():
                    if len(form) >= 2 and form in text:
                        key = term.en or term.ja
                        self._recent.pop(key, None)
                        self._recent[key] = None
                        break
            while len(self._recent) > 60:
                self._recent.popitem(last=False)

    # ---- prompt building
    def build_hotwords(
        self,
        lang: str,
        domains: list[str],
        count_tokens: Callable[[str], int] | None = None,
        budget_tokens: int = 90,
        topic: str = "",
    ) -> str:
        lang = lang if lang in ("ja", "zh", "en") else "en"
        sep = ", " if lang == "en" else "、"

        def round_robin(ids: list[str]) -> list[Term]:
            lists = [self._domains.get(d, []) for d in ids]
            return [lst[i] for i in range(max((len(x) for x in lists), default=0)) for lst in lists if i < len(lst)]

        with self._lock:
            ordered: list[Term] = list(self._custom_terms)
            # subjects matching the lecture title first, then the other selected subjects, classroom words last
            focus = domains_for_topic(topic, domains)
            others = [d for d in domains if d not in focus and d != "classroom"]
            domain_terms = round_robin(focus) + round_robin(others)
            if "classroom" in domains:
                domain_terms += self._domains.get("classroom", [])
            recent_keys = list(reversed(self._recent.keys()))
            by_key = {(t.en or t.ja): t for t in domain_terms}
            ordered += [by_key[k] for k in recent_keys if k in by_key]
            ordered += domain_terms
        seen: set[str] = set()
        words: list[str] = []
        used = 0
        for term in ordered:
            for w in term.for_lang(lang):
                if w in seen:
                    continue
                cost = count_tokens(w + sep) if count_tokens else max(1, int(len(w.encode("utf-8")) / 2.2))
                if used + cost > budget_tokens:
                    return sep.join(words)
                seen.add(w)
                words.append(w)
                used += cost
        return sep.join(words)

    def build_prompt(self, lang: str, previous_text: str = "", topic: str = "") -> str:
        """Topic line + the last sentences actually spoken. Never a canned example sentence:
        Whisper sometimes echoes its prompt verbatim on unclear audio."""
        prev = (previous_text or "").strip()
        limit = 300 if lang == "en" else 120
        head = TOPIC_PROMPT.get(lang, TOPIC_PROMPT["en"]).format(topic=topic) if topic else ""
        return (head + prev[-limit:]).strip()

    # ---- fuzzy term repair
    def _fuzzy_forms(self, domains: list[str], lang: str) -> list[tuple[str, bool]]:
        key = (tuple(domains), len(self._custom_terms), lang)
        cached = getattr(self, "_fuzzy_cache", None)
        if cached and cached[0] == key:
            return cached[1]
        forms: dict[str, bool] = {}
        for d in domains:
            for t in self._domains.get(d, []):
                f = t.zh if lang == "zh" else t.ja
                if f and _CJK_TERM_RE.fullmatch(f):
                    forms.setdefault(f, False)
        for t in self._custom_terms:
            for f in ((t.zh,) if lang == "zh" else (t.ja,)):
                if f and _CJK_TERM_RE.fullmatch(f):
                    forms[f] = True
        out = sorted(forms.items(), key=lambda x: -len(x[0]))
        self._fuzzy_cache = (key, out)
        return out

    def fuzzy_fix(self, text: str, domains: list[str], lang: str = "ja") -> str:
        """Repair glossary terms the recogniser got one character wrong — 「発展途両国」→「発展途上国」,
        「文化財革命」→「文化大革命」. Only long terms (≥5 chars; ≥3 for the user's own terms, so adding
        「人民公社」 to 我的词汇 also repairs 「人金公社」), one wrong character (two for ≥7 chars), never
        a particle in the middle, and never when the text already is another known term. Shorter
        built-in terms are left alone: 4-character words collide with real words (国会主権/国民主権)."""
        if not text or lang not in ("ja", "zh") or (not domains and not self._custom_terms):
            return text
        with self._lock:
            forms = self._fuzzy_forms(list(domains or []), lang)
        known = {f for f, _ in forms}
        chars = set(text)
        for form, custom in forms:
            n = len(form)
            if n < (3 if custom else 5) or form in text:
                continue
            maxd = 2 if n >= 7 else 1
            if sum(1 for c in form if c in chars) < n - maxd:
                continue
            i = 0
            while i + n <= len(text):
                w = text[i:i + n]
                d = sum(1 for a, b in zip(w, form) if a != b)
                if 0 < d <= maxd and w not in known and not _NOT_TERM_RE.search(w) and self._fuzzy_ok(w, form, custom, text, i):
                    text = text[:i] + form + text[i + n:]
                    chars = set(text)
                    i += n
                    continue
                i += 1
        return text

    @staticmethod
    def _fuzzy_ok(w: str, form: str, custom: bool, text: str, i: int) -> bool:
        n = len(form)
        diff = [k for k in range(n) if w[k] != form[k]]
        if w[0] != form[0] and w[-1] != form[-1]:
            return False  # both ends wrong: a different word, not a misheard term
        if custom:
            return True  # the user's own terms: trust them a little more
        if _HIRAGANA_RE.search(form):
            return False  # phrase-like terms (中国の夢) would match 「中国の＋anything」
        if any(_HIRAGANA_RE.match(w[k]) for k in diff):
            return False  # a particle where the term has a kanji: different words (国民の権利 ≠ 国民主権)
        if len(_KATAKANA_RE.findall(form)) * 2 >= n and len(diff) > 1:
            return False  # loanwords share endings (〜ーション): one wrong sound at most
        if len(diff) > 1 and (w[0] != form[0] or w[-1] != form[-1]):
            return False
        if diff[0] == 0:
            return False  # a wrong first character usually means the window started mid-word
        if diff[-1] == n - 1:
            nxt = text[i + n:i + n + 1]
            if n < 5 or (nxt and _KANJI_RE.match(nxt)):
                return False  # 4-char words differing at the end are usually other real words (政治学科/政治学史)
        return True

    # ---- post-correction
    def apply_rules(self, text: str) -> str:
        if not text:
            return text
        text = text.translate(_FULLWIDTH_ALNUM)
        with self._lock:
            rules = list(self._rules)
        for wrong, right in rules:
            text = text.replace(wrong, right)
        return text


glossary = Glossary()
