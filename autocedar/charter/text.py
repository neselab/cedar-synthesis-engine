"""Sentence ids for a document, and JSON / Cedar extraction from model answers."""
from __future__ import annotations

import json
import re

_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z`*_(\[\"'0-9])")


def number_sentences(doc: str) -> tuple[list[dict], str]:
    """Split a document into sentences with ids s1..sN (headings and list items are their own sentences).
    Returns the sentence list and the numbered text shown to models."""
    sentences, lines = [], []
    heading = ""
    for raw in doc.splitlines():
        line = raw.strip()
        if not line:
            lines.append("")
            continue
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
        parts = [line] if line.startswith("#") or line.startswith("```") else _SPLIT.split(line)
        out = []
        for part in parts:
            part = part.strip()
            if not part:
                continue
            sid = f"s{len(sentences) + 1}"
            sentences.append({"id": sid, "text": part, "heading": heading})
            out.append(f"[{sid}] {part}")
        lines.append(" ".join(out))
    return sentences, "\n".join(lines)


def extract_json(text: str):
    """The first JSON object in a model answer (fenced or bare)."""
    m = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.S)
    candidates = [m.group(1)] if m else []
    start = text.find("{")
    if start >= 0:
        depth, end = 0, None
        in_str, esc = False, False
        for i, ch in enumerate(text[start:], start):
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end:
            candidates.append(text[start:end])
    for c in candidates:
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            continue
    raise ValueError("no JSON object in the answer")


def extract_cedar(text: str) -> str:
    m = re.search(r"```cedar\s*\n(.*?)```", text, re.S)
    if m:
        return m.group(1).strip() + "\n"
    m = re.search(r"```\s*\n(.*?)```", text, re.S)
    return (m.group(1) if m else text).strip() + "\n"
