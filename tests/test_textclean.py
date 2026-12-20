import pytest

from backend.textclean import kanji_years_to_digits, remove_fillers, remove_stutters, sentence_state, split_runon, tidy_punctuation
from backend.transcriber import clean_text, collapse_repeats


@pytest.mark.parametrize(
    "lang,text",
    [
        ("ja", "人口は10000人です。"),
        ("zh", "投资了50000元。"),
        ("en", "About 100000 people."),
        ("en", "Total debt is 1,000,000,000,000 dollars."),
        ("ja", "国債残高は1,000,000,000,000円です。"),
        ("en", "Prices rose from 100,000 to 200,000."),
        ("en", "It is 2,000,000 yen."),
        ("en", "The rate is 0.0001 percent."),
        ("ja", "2000年と1111年です。"),
        ("zh", "总额是1,000,000元。"),
    ],
)
def test_numbers_survive_cleanup(lang, text):
    """v0.68 turned 10000 into 100 and 1,000,000 into 1,000 (decoder-loop / stutter rules)."""
    assert clean_text(text, lang, True, domains=[]) == text


def test_real_loops_and_stutters_are_still_removed():
    assert collapse_repeats("そうですねそうですねそうですねそうですね") == "そうですね"
    assert collapse_repeats("ああああああああ") == "ああ"
    assert remove_stutters("アメリカアメリカの政策です") == "アメリカの政策です"
    assert remove_stutters("the the end") == "the end"


def test_legit_english_doubles_kept():
    assert remove_stutters("I think that that is true.") == "I think that that is true."
    assert remove_stutters("She had had enough.") == "She had had enough."


def test_kanji_years():
    assert kanji_years_to_digits("一九九八年の危機") == "1998年の危機"
    assert kanji_years_to_digits("千七百十五年に") == "1715年に"
    assert kanji_years_to_digits("二十世紀") == "20世紀"
    # ranges are not years: 「二三年前」= two or three years ago, 「一二年生」= 1st and 2nd year students
    assert kanji_years_to_digits("二三年前に") == "二三年前に"
    assert kanji_years_to_digits("一二年生が") == "一二年生が"


def test_fillers():
    assert remove_fillers("えーと、基本的に重要です", "ja") == "基本的に重要です"
    assert remove_fillers("考えと行動", "ja") == "考えと行動"  # 考え+と is a real word
    assert remove_fillers("嗯，这个问题很重要", "zh") == "这个问题很重要"
    assert remove_fillers("um, the model is linear", "en") == "the model is linear"


def test_digit_cjk_spacing():
    assert tidy_punctuation("50 円の学校販売のパン", "ja") == "50円の学校販売のパン"
    assert tidy_punctuation("第 3 章です", "ja") == "第3章です"
    assert tidy_punctuation("共 50 人", "zh") == "共50人"
    assert tidy_punctuation("GDP grew 3 percent", "en") == "GDP grew 3 percent"


def test_runon_split():
    assert split_runon("中間地帯ですそれがどこに") == "中間地帯です。それがどこに"
    assert split_runon("ですがそれは") == "ですがそれは"
    assert split_runon("ますます重要") == "ますます重要"


@pytest.mark.parametrize(
    "text,lang,state",
    [
        ("これは重要です。", "ja", "end"),
        ("これは", "ja", "cont"),
        ("アフリカと中東地域", "ja", "cont"),  # bare noun after kana: a list still going on
        ("这个问题的", "zh", "cont"),
        ("and the", "en", "cont"),
        ("と", "ja", "short"),
    ],
)
def test_sentence_state(text, lang, state):
    assert sentence_state(text, lang) == state


def test_cer_tool():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("eval_cer", Path(__file__).resolve().parent.parent / "tools" / "eval_cer.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.cer("発展途上国の話です。", "発展途上国の話です") == 0.0
    assert abs(m.cer("発展途両国の話です", "発展途上国の話です") - 1 / 9) < 1e-9
    assert m.cer("開放時間", "开放时间") == 0.0  # Traditional folded to Simplified
    assert m.cer("Hello, World", "hello world") == 0.0
