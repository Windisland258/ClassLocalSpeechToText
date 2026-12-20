"""Spoken-lecture text clean-up: fillers, stutters, stray punctuation, sentence-end detection.

Lecturers say 「えーと」「あのー」「まあ」, repeat words while thinking and pause in the middle of
sentences. Like Word dictation, the transcript keeps the content and drops the hesitation noise.
All rules are conservative: when a pattern could also be a real word it is left alone.
"""

from __future__ import annotations

import re

KANJI = r"一-鿿㐀-䶿々"
HIRA = r"ぁ-ゟ"
KATA = r"゠-ヿｦ-ﾟ"
PUNCT = "、。，,.!?！？…・"

# ---------------------------------------------------------------- Japanese fillers
# えーと / えっと / ええと / えと — removed unless glued to a kanji (考えと, 支えと are real words)
_JA_ETO = re.compile(rf"(?<![{KANJI}])(?:えー+っと|えーと|えっと|ええと|えと)(?:ー+)?[、,]?\s*")
# lengthened hesitation sounds that are never words in a lecture
_JA_LONG = re.compile(r"(?:えー+|あー+|うー+ん|うーん|んー+|あのー+|あのう|そのー+|まー+)[、,]?\s*")
# 「え、」「あの、」「その、」「ま、」 with a comma — hesitation, not the demonstrative
_JA_COMMA = re.compile(rf"(?:(?<=^)|(?<=[{PUNCT}\s]))(?:え|あの|あのね|ま|まあ|うん|ん)[、,]\s*")
# まあ inside a sentence (「西洋とかまあそんなに」); keeps まあまあ
_JA_MAA = re.compile(r"(?<!まあ)まあ(?!まあ)(?![いぁ-ぉっ])[、,]?\s*")
# lone ま before kanji/katakana at a phrase start (「ま全部引き上げて」「ま西側」)
_JA_MA = re.compile(rf"(?:(?<=^)|(?<=[{PUNCT}\s{HIRA}]))ま(?=[{KANJI}{KATA}])")

# ---------------------------------------------------------------- Chinese / English fillers
_ZH = re.compile(r"(?:(?<=^)|(?<=[，。！？、,\s]))(?:嗯+|呃+|额+|啊+|那个那个|就是就是)[，,、]?\s*")
_EN = re.compile(r"\b(?:um+|uh+|erm+|er|hmm+|uh-huh)\b[,.]?\s*", re.I)

# stutters: the same word (≥3 chars) said twice in a row, optionally with a comma — アメリカ、アメリカを
_STUTTER = re.compile(r"([^\s、。，,.!?！？]{3,12}?)[、,]?\s?\1")
_EN_STUTTER = re.compile(r"\b(\w+)(?:,?\s+\1\b)+", re.I)


def remove_fillers(text: str, lang: str) -> str:
    if not text:
        return text
    if lang == "ja" or re.search(rf"[{HIRA}{KATA}]", text):
        text = _JA_ETO.sub("", text)
        text = _JA_LONG.sub("", text)
        text = _JA_COMMA.sub("", text)
        text = _JA_MAA.sub("", text)
        text = _JA_MA.sub("", text)
    if lang == "zh" or re.search(rf"[{KANJI}]", text):
        text = _ZH.sub("", text)
    if lang == "en" or re.search(r"[A-Za-z]{2,}", text):
        text = _EN.sub("", text)
    return text


# English words that are correctly said twice in a row: "I know that that is…", "she had had enough"
_LEGIT_DOUBLES = {"that", "had"}


def _dedupe(m: re.Match) -> str:
    unit = m.group(1)
    if unit.isdigit() or unit.lower() in _LEGIT_DOUBLES:  # 1,000,000 is a number, not a stutter
        return m.group(0)
    return unit


def remove_stutters(text: str) -> str:
    text = _STUTTER.sub(_dedupe, text)
    text = _EN_STUTTER.sub(_dedupe, text)
    return text


# SenseVoice sometimes puts a comma/period inside a word when a long sentence is decoded in one go:
# 「わけで、すね」「見ていきた。いと思います」「ありますよ。うに」「いる。んですけれども」
_JA_BAD_PUNCT = [
    (re.compile(r"([でま])[、。](す)(?=[ねよがけかし。、！？]|$)"), r"\1\2"),
    (re.compile(r"よ[、。](う)(?=[にな])"), r"よ\1"),
    (re.compile(r"た[、。](い)(?=と思|と考|んです|です|ん|の)"), r"た\1"),
    (re.compile(r"([るたいだ])[、。](ん)(?=です|だ|じゃ)"), r"\1\2"),
    (re.compile(r"っ[、。](?=[ぁ-ゟ])"), "っ"),
    (re.compile(r"(?<=[。、！？])\s*(?:あ|え|ま|ん|う|あの|その|で|と)[。、]?$"), ""),  # 「…ですね。あ。」
]

# kanji years / centuries → digits, as SenseVoice itself writes most of them (「千七百十五年」→「1715年」)
_KNUM = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_KNUM_RE = re.compile(r"(?<![一-鿿])([〇零一二三四五六七八九十百千]{2,7})(?=年代|年|世紀)")


def _kanji_number(s: str) -> int | None:
    if all(c in _KNUM for c in s):  # 一九九八 read digit by digit; 二三年 / 一二年生 are ranges
        if len(s) < 3:
            return None
        return int("".join(str(_KNUM[c]) for c in s))
    total, cur, last_unit = 0, None, 10_000
    for ch in s:
        if ch in _KNUM:
            if cur is not None:
                return None  # 「千七七十四」: two digits in a row inside a positional number
            cur = _KNUM[ch]
        else:
            unit = {"十": 10, "百": 100, "千": 1000}[ch]
            if unit >= last_unit:
                return None
            total += (1 if cur is None else cur) * unit
            cur, last_unit = None, unit
    return total + (cur or 0)


def kanji_years_to_digits(text: str) -> str:
    def repl(m: re.Match) -> str:
        n = _kanji_number(m.group(1))
        return str(n) if n is not None and 10 <= n <= 2999 else m.group(1)
    return _KNUM_RE.sub(repl, text)


def tidy_punctuation(text: str, lang: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"([、，,])\s*(?=[、，,。．.!?！？])", "", text)  # 「、。」「、、」
    text = re.sub(r"([。！？!?])\s*[、，,]+", r"\1", text)
    text = re.sub(r"。{2,}", "。", text)
    text = re.sub(r"^[\s、，,。．.!?！？・…]+", "", text)  # 「、その中間の」
    if lang == "ja":
        for pat, rep in _JA_BAD_PUNCT:
            text = pat.sub(rep, text)
        text = kanji_years_to_digits(text)
        text = split_runon(text)
    if lang != "en":
        text = re.sub(r"\s+(?=[、。，！？])", "", text)
        # SenseVoice's number formatting leaves 「50 円」「1998 年」「3 つ」: no space between digits and CJK
        text = re.sub(rf"(?<=[0-9])\s+(?=[{KANJI}{HIRA}{KATA}％%])", "", text)
        text = re.sub(rf"(?<=[{KANJI}{HIRA}{KATA}])\s+(?=[0-9])", "", text)
    return text.strip()


# SenseVoice often runs two sentences together inside one decode: 「中間地帯ですそれがどこに」
_JA_RUNON = re.compile(r"(ですよね|ますよね|ですね|ますね|ですよ|ますよ|でした|ました|ません|でしょう|ましょう|ください|です|ます)")
# what may follow each ending without starting a new sentence (ですが, ますけど, ませんでした, ですから…)
_MASU_STEM = "いきしちにひみりぎじぢびぴえけせてねへめれげぜでべぺ"
_RUNON_OK_NEXT = "ねよかがけしとっのなにはもらわーじまってう"


def split_runon(text: str) -> str:
    out, i = [], 0
    for m in _JA_RUNON.finditer(text):
        nxt = text[m.end():m.end() + 1]
        if not nxt or nxt in PUNCT or nxt.isspace() or nxt in "」』）)":
            continue
        if nxt in _RUNON_OK_NEXT or (nxt == "で" and m.group(1) in ("ません", "です", "ます")):
            continue
        if text[max(0, m.start() - 2):m.start()] == "ます":  # ますます
            continue
        prev = text[m.start() - 1:m.start()]
        if m.group(1).startswith("ま") and not (re.match(rf"[{KANJI}]", prev or "") or (prev and prev in _MASU_STEM)):
            continue  # 「とますごい」 is と+まあ+すごい, not a polite verb ending
        out.append(text[i:m.end()] + "。")
        i = m.end()
    out.append(text[i:])
    return "".join(out)


def content_len(text: str) -> int:
    return len(re.sub(rf"[\s{PUNCT}「」『』（）()\-—~～]", "", text or ""))


_HANGUL = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")


def worth_saving(text: str, lang: str) -> bool:
    """Leftovers between pauses (「と。」「い。」) and Korean guesses on noise are not saved as sentences."""
    n = content_len(text)
    if n <= 2:
        return False
    if lang in ("ja", "zh", "en") and _HANGUL.search(text) and len(_HANGUL.findall(text)) * 2 >= n:
        return False
    return True


# ---------------------------------------------------------------- sentence-end detection
# Is the speaker done with the sentence, or did they just stop to think?
_JA_STRONG = re.compile(
    r"(?:です|ます|でした|ました|ません|でしょう|ましょう|ください|ですね|ですよ|ますね|ますよ|ですよね|ますよね"
    r"|ですか|ますか|でしょうか|かな|だよね|だね|だよ|じゃない|ありません|ございます|おしまい|以上|はい)$"
)
_JA_MEDIUM = re.compile(r"(?:た|だ|ない|である|いる|ある|なる|する|れる|られる|わけ|こと|もの|ね|よ|な|か|ん)$")
_JA_CONT = re.compile(
    r"(?:は|が|を|に|へ|と|で|の|も|や|から|けど|けれども|けれど|ので|のに|し|て|って|ば|たら|なら|とか|など|より|まで"
    r"|ながら|つつ|という|といった|として|について|に対して|によって|において|ところ|その|この|あの|で|まあ|えと|ま)$"
)
_ZH_STRONG = re.compile(r"(?:吗|呢|吧|了|啊|呀|嘛|的话就是这样|好|对)$")
_ZH_CONT = re.compile(r"(?:的|和|跟|与|在|是|就|但是|因为|所以|然后|那么|如果|而且|或者|这个|那个|就是|比如|对于|关于|把|被|让|给|从|对)$")
_EN_CONT = re.compile(
    r"\b(?:and|but|so|or|the|a|an|of|to|in|on|at|for|with|that|which|who|because|if|is|are|was|were|be|this|these|"
    r"its|their|our|my|your|as|than|then|like|um|uh)$",
    re.I,
)


def sentence_state(text: str, lang: str) -> str:
    """'end' = clearly finished, 'maybe' = could be finished, 'cont' = clearly continues, 'short' = too little."""
    t = (text or "").strip()
    if content_len(t) < 3:
        return "short"
    if t.endswith(("、", "，", ",", "…")):
        return "cont"
    core = t.rstrip("。．.!！?？ ")
    if not core:
        return "short"
    if lang == "en" or (not re.search(rf"[{HIRA}{KATA}{KANJI}]", core)):
        if _EN_CONT.search(core):
            return "cont"
        return "end" if t.endswith(("?", "!")) else "maybe"
    if lang == "zh" or not re.search(rf"[{HIRA}{KATA}]", core):
        if _ZH_CONT.search(core):
            return "cont"
        return "end" if _ZH_STRONG.search(core) or t.endswith(("？", "?", "！")) else "maybe"
    if _JA_STRONG.search(core):
        return "end"
    if _JA_CONT.search(core):
        return "cont"
    if re.search(rf"[{KANJI}{KATA}A-Za-z0-9]$", core):
        # a bare noun (「中東地域」「アフリカ？」): spoken Japanese rarely ends a sentence there —
        # usually a list or a thought still going on
        return "cont"
    if _JA_MEDIUM.search(core):
        return "maybe"
    return "maybe"
