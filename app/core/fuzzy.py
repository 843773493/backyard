"""名称与路径召回使用的顺序字符匹配；评分由结果消费者负责。"""


import re
import unicodedata


def normalize_query(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def query_terms(phrase: str) -> set[str]:
    terms = set(re.findall(r"[^\W_]+", phrase))
    for segment in re.findall(r"[\u3400-\u9fff]+", phrase):
        terms.update(segment[index:index + 2] for index in range(len(segment) - 1))
    return terms


def is_subsequence(query: str, value: str) -> bool:
    """输入已按调用方合同规范化；每个字符必须按顺序出现在同一字段。"""
    remaining = iter(value)
    return all(character in remaining for character in query)
