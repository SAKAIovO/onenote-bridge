"""Prepare mixed Han bigrams and Unicode word tokens for SQLite unicode61."""
import re
import unicodedata

HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
RUNS = re.compile(fr"[{HAN}]+|(?:(?![{HAN}])[^\W_])+")


def tokens(text: str) -> list[str]:
    words = []
    for run in RUNS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if re.match(fr"[{HAN}]", run) and len(run) > 1:
            words.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            words.append(run)
    return words
