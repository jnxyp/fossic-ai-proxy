"""Indexed matching shared by the proxy and offline story tasks."""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from .entities import SCHEMA

WORD = re.compile(r"\w+")
CLASS = re.compile(r"[- ]class(?!\w)", re.IGNORECASE)


@dataclass
class GlossaryTerm:
    english: str
    chinese: str
    notes: str
    alternatives: list[str] = field(default_factory=list)
    case_sensitive: bool = False
    virtual: bool = False

    def all_forms(self):
        return [self.english, *self.alternatives]

    def describe(self, separator):
        line = f"{' / '.join(self.all_forms())}{separator}{self.chinese}"
        return f"{line}（{self.notes}）" if self.notes else line


def parse_terms(data, *, virtual=False, skip_blank=False):
    if not isinstance(data, dict) or not isinstance(data.get("terms"), list):
        raise ValueError("术语表格式错误")
    if virtual and (data.get("schema") != SCHEMA or not data["terms"]):
        raise ValueError("虚拟实体表为空或版本不符")
    terms = []
    for row in data["terms"]:
        if not isinstance(row, dict):
            raise ValueError("无效术语记录")
        names = row.get("variants", [])
        note = row.get("note", "")
        case = row.get("caseSensitive", False)
        source, target = row.get("term"), row.get("translation")
        if (
            not isinstance(names, list)
            or not isinstance(case, bool)
            or not all(isinstance(v, str) for v in (source, target, note, *names))
            or any(not v.strip() for v in names)
            or (virtual and not note.strip())
        ):
            raise ValueError("术语字段格式错误")
        if not source.strip() or not target.strip():
            if skip_blank and not virtual:
                continue
            raise ValueError("术语或译名为空")
        forms = list(dict.fromkeys(x.strip() for x in [source, *names]))
        terms.append(GlossaryTerm(forms[0], target.strip(), note.strip(), forms[1:], case, virtual))
    return terms


class Glossary:
    def __init__(self, terms: list[GlossaryTerm]):
        self.terms = terms
        self.index = defaultdict(list)
        self.names = {}
        for i, term in enumerate(terms):
            for name in term.all_forms():
                if not term.virtual:
                    key = (name if term.case_sensitive else name.casefold(), term.case_sensitive)
                    if self.names.setdefault(key, term.chinese) != term.chinese:
                        raise ValueError(f"术语冲突: {name}")
                word = WORD.search(name)
                first = word[0].casefold() if word else ""
                flags = 0 if term.case_sensitive and not term.virtual else re.IGNORECASE
                pattern = re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", flags)
                self.index[first].append((i, pattern, name))

    def target(self, text):
        # Exact human bindings only. Virtual hints never authorize highlight rewrites.
        return self.names.get((text, True), self.names.get((text.casefold(), False)))

    def _hits(self, text, words):
        for word in words:
            for i, pattern, name in self.index.get(word, ()):
                term = self.terms[i]
                for m in pattern.finditer(text):
                    if (
                        term.virtual
                        and term.case_sensitive
                        and m[0] != name
                        and not CLASS.match(text, m.end())
                    ):
                        continue
                    yield m.start(), m.end(), i, term

    def find_matches(self, text, virtual=None):
        words = {w.casefold() for w in WORD.findall(text)} | {""}
        # Compare actual spans (including variants) before deduplicating across occurrences.
        longest = {}
        for layer in (self, virtual):
            if layer is None:
                continue
            for start, end, i, term in layer._hits(text, words):
                if start not in longest or end > longest[start][0]:
                    longest[start] = end, []
                if end == longest[start][0]:
                    longest[start][1].append((i, term))
        selected = {}
        for end, hits in longest.values():
            human = {t.chinese for _, t in hits if not t.virtual}
            for i, term in hits:
                if (
                    term.virtual
                    and human
                    and (
                        term.chinese in human
                        or not term.notes.startswith("[船级]")
                        or not CLASS.match(text, end)
                    )
                ):
                    continue
                selected[term.virtual, i] = term
        return [selected[key] for key in sorted(selected)]

    @staticmethod
    def build_system_message(matches):
        if not matches:
            return ""
        lines = [
            "以下是与当前原文可能相关的术语参考译法，请结合上下文判断含义是否符合，符合时采用对应译文：\n"
        ]
        lines.extend("- " + t.describe(" → ") for t in matches)
        return "\n".join(lines)


def conflicts(manual, entities):
    by_name = defaultdict(list)
    for term in parse_terms(manual):
        for form in term.all_forms():
            by_name[form.casefold()].append((term, form))
    same = 0
    different = []
    for item in parse_terms(entities, virtual=True):
        for term, form in by_name[item.english.casefold()]:
            if item.chinese == term.chinese:
                same += 1
            else:
                different.append(
                    {
                        "term": term.english,
                        "form": form,
                        "manual": term.chinese,
                        "entity": item.english,
                        "translation": item.chinese,
                        "note": item.notes,
                    }
                )
    return {"sameTranslation": same, "conflicts": different}
