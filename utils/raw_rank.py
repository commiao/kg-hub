"""Bounded lexical fallback for raw records, also used by offline evidence replay."""
from collections import Counter
import math
import re

STOP = {"如何", "怎么", "排查", "什么", "为何", "哪些", "为什么", "时候", "处理",
        "一个", "任务", "问题", "出现", "经常", "偶尔"}
WORDS = re.compile(r"[a-zA-Z0-9]+(?:[-_.][a-zA-Z0-9]+)*|[\u3400-\u9fff]+")
PARTS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|[A-Z]+|\d+")


def tokens(text):
    for word in WORDS.findall(text):
        if "\u3400" <= word[0] <= "\u9fff":
            for i in range(len(word) - 1):
                pair = word[i:i + 2]
                if pair not in STOP:
                    yield pair
        else:
            if len(word) > 1:
                yield word.lower()
            parts = PARTS.findall(word)
            if len(parts) > 1:
                yield from (part.lower() for part in parts if len(part) > 1)


def terms(question, project="", context=""):
    weights = dict.fromkeys(tokens(question), 1.0)
    for token in tokens(project):
        weights.setdefault(token, 0.45)
    for token in tokens(" ".join(re.findall(r"[A-Za-z][A-Za-z0-9._-]{3,}", context))):
        weights.setdefault(token, 0.5)
    return weights


def index(texts, wanted):
    """Keep only postings that can contribute to this query or replay batch."""
    postings = {word: [] for word in wanted}
    lengths = []
    for i, text in enumerate(texts):
        counts = Counter(tokens(text))
        lengths.append(sum(counts.values()))
        for term in counts.keys() & postings.keys():
            postings[term].append((i, counts[term]))
    return lengths, postings


def rank(table, weights, *, eligible=None, limit=3, require=None):
    """Eligible IDs constrain both document frequency and ranking."""
    lengths, postings = table
    if eligible is None:
        eligible = range(len(lengths))
    n = len(eligible)
    if not n:
        return []
    avg = sum(lengths[i] for i in eligible) / n or 1
    scores = Counter()
    matches = set()
    for word, weight in weights.items():
        found = [(i, count) for i, count in postings[word] if i in eligible]
        df = len(found)
        factor = weight * math.log(1 + (n - df + 0.5) / (df + 0.5))
        for i, tf in found:
            scores[i] += factor * 2.2 * tf / (tf + 1.2 * (0.25 + 0.75 * lengths[i] / avg))
            if require is None or word in require:
                matches.add(i)
    return sorted(matches, key=lambda i: (-scores[i], i))[:limit]


def select(rows, question, limit, context=""):
    # The caller already constrained the project. A project-only match cannot
    # supply evidence. Use only the words supplied by the caller.
    weights = terms(question, context=context)
    table = index((r["project"] + " " + r["content"] for r in rows), weights)
    return [rows[i] for i in rank(table, weights, limit=limit, require=set(tokens(question)))]
