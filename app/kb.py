# -*- coding: utf-8 -*-
"""梅花鹿知识库检索：纯标准库实现的中文 bigram + BM25。

设计要点
--------
1. 零第三方依赖：交付包自带的是隔离 Python 3.11（只有 Flask / OpenCV / NumPy /
   Pillow / onnxruntime），没有 jieba、也没有向量库，所以检索词用「中文二元组 +
   ASCII 词」，排序用 BM25，够用且可解释。
2. 只读 `知识库/*.md`，索引按文件 (mtime, size) 缓存；现场改了 md，下次提问自动重建。
3. 检索结果既可作为大模型的依据（`build_context`），也能直接摘录成口语答案
   （`extractive_answer`），断网时小鹿仍然答得出知识库里的内容。
4. 知识库原文含 OCR 噪声（表格竖线、目录点线、页码、A8A 类编号），入库前统一清洗，
   避免这些字符污染检索词。
"""
from __future__ import annotations

import math
import re
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import config

# ---------------------------------------------------------------- 检索参数
DEFAULT_TOP_K = 3
MAX_TOP_K = 8
K1 = 1.2
B = 0.75
# 命中判定：覆盖率（查询词有多少能在片段里找到）+ BM25 分数双条件
MIN_COVERAGE = 0.30
MIN_SCORE = 1.6
MAX_CONTEXT_CHARS = 1800
MAX_QUERY_CHARS = 1000

# ---------------------------------------------------------------- 清洗用正则
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_TOC_DOTS = re.compile(r"\.{6,}|·{6,}|…{3,}|_{6,}")
_PAGE_NO = re.compile(r"^[\s\-—–_]*\d{1,4}[\s\-—–_]*$")
_OCR_SPEAKER = re.compile(r"^[A-Za-z]\d[A-Za-z0-9]{0,5}\s+")
_SENT_SPLIT = re.compile(r"(?<=[。！？；!?;])\s*")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])")
_ASCII_WORD = re.compile(r"[a-z0-9][a-z0-9_\-.]*[a-z0-9]|[a-z0-9]")

# 高频虚词/疑问词：不参与检索，否则「什么」「怎么」会把所有片段都拉成命中
_STOP_TOKENS = {
    "什么", "怎么", "怎样", "如何", "哪些", "哪个", "这个", "那个", "我们", "你们",
    "他们", "可以", "是否", "一下", "请问", "一个", "因为", "所以", "但是", "而且",
    "的是", "了的", "是什", "么样", "有没", "没有", "就是", "还是", "或者", "以及",
    "关于", "对于", "目前", "现在", "多少", "为什", "么会", "的话", "吧", "吗",
    "呢", "啊", "的", "了", "是", "在", "和", "有", "我", "你", "他", "它", "这",
    "那", "就", "都", "也", "很", "把", "被", "让", "给", "对", "从", "到", "与",
}
_STOP_CHARS = set("的了是在和有我你他它这那就都也很把被让给对从到与了吗呢吧啊呀嘛哦")


# ---------------------------------------------------------------- 分词
def tokenize(text: str) -> list[str]:
    """中文二元组 + ASCII 词；去虚词。"""
    low = (text or "").lower()
    tokens: list[str] = []
    for word in _ASCII_WORD.findall(low):
        if len(word) >= 2 and word not in _STOP_TOKENS:
            tokens.append(word)
    for run in _CJK_RUN.findall(low):
        if len(run) == 1:
            if run not in _STOP_CHARS:
                tokens.append(run)
            continue
        for i in range(len(run) - 1):
            pair = run[i:i + 2]
            if pair in _STOP_TOKENS:
                continue
            if pair[0] in _STOP_CHARS and pair[1] in _STOP_CHARS:
                continue
            tokens.append(pair)
    return tokens


# ---------------------------------------------------------------- 文档清洗
def _clean_line(line: str) -> str:
    s = (line or "").replace("\u3000", " ")
    s = s.replace("<u>", "").replace("</u>", "")
    s = s.replace("**", "").replace("__", "")
    s = _MD_LINK.sub(r"\1", s)
    s = s.replace("|", " ")
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = s.strip()
    if s.startswith(">"):
        s = s.lstrip("> ").strip()
    return s


def _split_sentences(text: str) -> list[str]:
    out: list[str] = []
    for part in _SENT_SPLIT.split(text):
        part = part.strip()
        if part:
            out.append(part)
    return out


def _chunk_text(text: str, size: int = 520, overlap: int = 80) -> list[str]:
    """按句子聚合到 ~520 字，带 80 字重叠；超长句硬切。"""
    pieces: list[str] = []
    for sent in _split_sentences(text):
        if len(sent) <= size * 1.6:
            pieces.append(sent)
            continue
        step = max(size - overlap, 40)
        for i in range(0, len(sent), step):
            pieces.append(sent[i:i + size])
            if i + size >= len(sent):
                break

    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for piece in pieces:
        cur.append(piece)
        cur_len += len(piece)
        if cur_len >= size * 0.85:
            chunks.append("".join(cur))
            tail: list[str] = []
            tail_len = 0
            for q in reversed(cur):
                if tail_len + len(q) > overlap:
                    break
                tail.insert(0, q)
                tail_len += len(q)
            cur, cur_len = tail, tail_len
    if cur:
        remain = "".join(cur)
        if chunks and len(remain) < 80:
            chunks[-1] = chunks[-1] + remain
        elif len(remain) >= 40:
            chunks.append(remain)
    return chunks


def _split_doc(path: Path) -> tuple[str, list[dict[str, str]]]:
    """-> (标题, [{heading, text}])"""
    raw = path.read_text(encoding="utf-8", errors="replace")
    doc_id = path.stem
    title = doc_id
    # 只认前 20 行的中文 H1：这些报告的首个英文标题 / 目录 H1 都不能当文档名
    for line in raw.splitlines()[:20]:
        hit = re.match(r"^#{1,2}\s+(.+)$", line.strip())
        if not hit:
            continue
        cleaned = _clean_line(hit.group(1))
        if len(cleaned) < 5 or not _CJK.search(cleaned):
            continue
        if _TOC_DOTS.search(cleaned) or cleaned in {"目 录", "目录", "摘要", "ABSTRACT"}:
            continue
        title = cleaned
        break

    sections: list[dict[str, str]] = []
    stack: list[tuple[int, str]] = []
    heading = title
    buf: list[str] = []
    buf_len = 0

    def flush() -> None:
        nonlocal buf, buf_len
        text = "".join(buf).strip()
        if text:
            sections.append({"heading": heading, "text": text})
        buf, buf_len = [], 0

    for raw_line in raw.splitlines():
        line = _clean_line(raw_line)
        if not line:
            continue
        if line.startswith("#"):
            flush()
            level = len(line) - len(line.lstrip("#"))
            name = line.lstrip("#").strip()
            stack = [(lv, nm) for lv, nm in stack if lv < level]
            stack.append((level, name))
            heading = " / ".join(nm for _, nm in stack if nm) or title
            continue
        if len(line) <= 8 and _PAGE_NO.match(line):
            continue
        if len(line) < 200 and _TOC_DOTS.search(line):
            continue
        line = _OCR_SPEAKER.sub("", line)
        if not line:
            continue
        buf.append(line)
        buf_len += len(line)
        if buf_len > 900:
            flush()
    flush()
    return title, sections


# ---------------------------------------------------------------- 索引
class _Index:
    __slots__ = ("chunks", "postings", "idf", "avgdl", "docs")

    def __init__(self, chunks: list[dict[str, Any]], docs: list[dict[str, Any]]):
        self.chunks = chunks
        self.docs = docs
        df: Counter[str] = Counter()
        postings: dict[str, dict[int, int]] = defaultdict(dict)
        total_len = 0
        for i, chunk in enumerate(chunks):
            tf: Counter[str] = chunk["tf"]
            total_len += chunk["len"]
            for term, n in tf.items():
                df[term] += 1
                postings[term][i] = n
        n = max(len(chunks), 1)
        self.postings = dict(postings)
        self.idf = {
            term: math.log(1 + (n - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }
        self.avgdl = total_len / n


_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"sig": None, "index": None, "built_at": 0.0}
_ERRORS: list[dict[str, str]] = []


def _signature() -> tuple:
    sig: list[tuple[str, int, int]] = []
    root = config.KB_DIR
    if not root.is_dir():
        return tuple()
    for path in sorted(root.rglob("*.md")):
        try:
            st = path.stat()
        except OSError:
            continue
        sig.append((str(path), st.st_mtime_ns, st.st_size))
    return tuple(sig)


def _build_index() -> _Index:
    docs: list[dict[str, Any]] = []
    chunks: list[dict[str, Any]] = []
    root = config.KB_DIR
    _ERRORS.clear()
    if not root.is_dir():
        _ERRORS.append({"file": str(root), "error": "知识库目录不存在"})
        return _Index([], [])

    for path in sorted(root.rglob("*.md")):
        try:
            title, sections = _split_doc(path)
        except Exception as exc:  # noqa: BLE001 —— 单篇坏文件不影响整体
            _ERRORS.append({"file": path.name, "error": f"{type(exc).__name__}: {exc}"[:160]})
            continue
        doc_id = path.stem
        doc_chars = 0
        seq = 0
        for section in sections:
            heading = section["heading"] or title
            for piece in _chunk_text(section["text"]):
                text = _CJK_SPACE.sub("", piece.strip())
                if len(text) < 60:
                    continue
                full = f"《{title}》{heading}\n{text}"
                tf = Counter(tokenize(full))
                if not tf:
                    continue
                chunks.append({
                    "id": f"{doc_id}#{seq}",
                    "doc_id": doc_id,
                    "title": title,
                    "heading": heading,
                    "text": text,
                    "tf": tf,
                    "len": len(full),
                    "title_tf": set(tokenize(title)),
                })
                seq += 1
                doc_chars += len(text)
        docs.append({
            "doc_id": doc_id,
            "title": title,
            "file": path.name,
            "chunks": seq,
            "chars": doc_chars,
        })
    return _Index(chunks, docs)


def get_index() -> _Index:
    """带 mtime 缓存的索引；并发请求只允许一个线程重建。"""
    sig = _signature()
    with _LOCK:
        if _CACHE["index"] is not None and _CACHE["sig"] == sig:
            return _CACHE["index"]
        index = _build_index()
        _CACHE.update(sig=sig, index=index, built_at=time.time())
        return index


def warmup() -> dict[str, Any]:
    """启动预热：把首次索引构建挪到后台线程，首问不卡。"""
    try:
        get_index()
        return stats()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:120]}


# ---------------------------------------------------------------- 检索
def _score(index: _Index, query_tokens: list[str], query: str = "") -> tuple[list[float], list[float]]:
    scores = defaultdict(float)
    terms = list(dict.fromkeys(query_tokens))
    for term in terms:
        posting = index.postings.get(term)
        if not posting:
            continue
        idf = index.idf.get(term, 0.0)
        for i, tf in posting.items():
            norm = tf + K1 * (1 - B + B * index.chunks[i]["len"] / index.avgdl)
            scores[i] += idf * tf * (K1 + 1) / norm

    score_list = [0.0] * len(index.chunks)
    cover_list = [0.0] * len(index.chunks)
    for i in scores:
        chunk = index.chunks[i]
        # 标题命中加权：问「轨迹」时，标题带「轨迹」的片段更该排前面
        title_hits = sum(1 for t in terms if t in chunk["title_tf"])
        score_list[i] = scores[i] + title_hits * 0.35
    if terms:
        for i, chunk in enumerate(index.chunks):
            if not scores.get(i) and not any(t in chunk["tf"] for t in terms):
                continue
            hit = sum(1 for t in terms if t in chunk["tf"])
            cover_list[i] = hit / len(terms)

    # 问「什么是X/定义/概念」时，带定义句式的片段优先（幅度很小，不改变主题排序）
    if re.search(r"什么是|是什么|定义|概念|含义|指的是", query or ""):
        for i, chunk in enumerate(index.chunks):
            if score_list[i] <= 0:
                continue
            if any(cue in chunk["text"] for cue in ("是指", "指的是", "定义为", "是一种", "称为", "概念")):
                score_list[i] += 0.5
    return score_list, cover_list


def _snippet(text: str, query_tokens: list[str], limit: int = 200) -> str:
    """取与查询最相关的一句话作为可核验片段。"""
    terms = set(query_tokens)
    best, best_score = "", -1.0
    for sent in _split_sentences(text):
        if len(sent) < 10:
            continue
        tokens = set(tokenize(sent))
        score = len(tokens & terms) / (1 + len(sent) / 220)
        if score > best_score:
            best, best_score = sent, score
    snippet = best or text
    return snippet[:limit] + ("…" if len(snippet) > limit else "")


def search(query: str, top_k: int = DEFAULT_TOP_K) -> dict[str, Any]:
    """检索知识库片段；`hit` 表示是否够格当作回答依据。"""
    t0 = time.perf_counter()
    q = (query or "").strip()[:MAX_QUERY_CHARS]
    try:
        top_k = int(top_k)
    except (TypeError, ValueError):
        top_k = DEFAULT_TOP_K
    top_k = max(1, min(top_k, MAX_TOP_K))

    index = get_index()
    if not q:
        return {"ok": True, "query": q, "hit": False, "chunks": [], "docs": len(index.docs),
                "top_score": 0.0, "ms": 0}
    if not index.chunks:
        return {"ok": False, "error": "知识库为空或未找到 md 文档", "query": q,
                "hit": False, "chunks": [], "docs": 0, "top_score": 0.0,
                "ms": round((time.perf_counter() - t0) * 1000)}

    query_tokens = tokenize(q)
    scores, covers = _score(index, query_tokens, q)
    ranked = sorted(range(len(index.chunks)), key=lambda i: (scores[i], covers[i]), reverse=True)[:top_k * 3]

    out: list[dict[str, Any]] = []
    seen_heads: list[str] = []
    for i in ranked:
        if scores[i] <= 0:
            continue
        chunk = index.chunks[i]
        # 相邻分块有重叠，开头相同的视作同一条，避免来源里出现重复文档段落
        head = re.sub(r"\s+", "", chunk["text"])[:40]
        if any(head[:28] == other[:28] for other in seen_heads):
            continue
        seen_heads.append(head)
        out.append({
            "id": chunk["id"],
            "doc": chunk["title"],
            "file": f"{chunk['doc_id']}.md",
            "heading": chunk["heading"],
            "score": round(scores[i], 2),
            "coverage": round(covers[i], 2),
            "text": chunk["text"],
            "snippet": _snippet(chunk["text"], query_tokens),
        })
        if len(out) >= top_k:
            break

    top = out[0] if out else None
    hit = bool(top and top["score"] >= MIN_SCORE and top["coverage"] >= MIN_COVERAGE)
    return {
        "ok": True,
        "query": q,
        "hit": hit,
        "chunks": out,
        "docs": len(index.docs),
        "top_score": top["score"] if top else 0.0,
        "ms": round((time.perf_counter() - t0) * 1000),
    }


# ---------------------------------------------------------------- 给大模型 / 摘录兜底
def format_sources(chunks: list[dict[str, Any]], limit: int = 4) -> list[dict[str, Any]]:
    """前端来源卡片用（按文档去重，不含全文，避免响应过大）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in chunks:
        doc = str(c.get("doc") or "")
        if doc in seen:
            continue
        seen.add(doc)
        out.append({
            "doc": c.get("doc", ""),
            "file": c.get("file", ""),
            "heading": c.get("heading", ""),
            "score": c.get("score", 0),
            "snippet": c.get("snippet", ""),
            "chunk_id": c.get("id", ""),
        })
        if len(out) >= limit:
            break
    return out


def build_context(chunks: list[dict[str, Any]], max_chars: int = MAX_CONTEXT_CHARS) -> str:
    """把检索片段拼成提示词里的「资料」段，总长受限。"""
    parts: list[str] = []
    used = 0
    for i, c in enumerate(chunks, 1):
        block = f"【资料{i}】《{c.get('doc', '')}》·{c.get('heading', '')}\n{c.get('text', '')}"
        if used + len(block) > max_chars and parts:
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)


def extractive_answer(query: str, chunks: list[dict[str, Any]], max_chars: int = 320) -> str:
    """断网兜底：直接从命中片段里挑最相关的 2~3 句，拼成能播报的短答案。"""
    if not chunks:
        return ""
    terms = set(tokenize(query))
    idf = get_index().idf
    weight = {t: max(idf.get(t, 0.5), 0.3) for t in terms}

    wants_number = bool(re.search(r"多少|几|规模|数量|准确率|占比|比例|头|户|元|亿|万", query))
    picked: list[tuple[int, int, float, str]] = []
    for rank, chunk in enumerate(chunks[:3]):
        for pos, sent in enumerate(_split_sentences(chunk.get("text", ""))):
            # 去掉「5.2 」「（一）」这类编号，念出来才像人话
            sent = re.sub(r"^(?:[（(]?[0-9一二三四五六七八九十]+[)）.、]|\d+(?:\.\d+)+)\s*", "", sent.strip())
            if len(sent) < 12:
                continue
            tokens = set(tokenize(sent))
            hit = sum(w for t, w in weight.items() if t in tokens)
            if hit <= 0:
                continue
            if wants_number and re.search(r"\d", sent):
                hit += 1.2          # 问数量时，带数字的句子优先
            picked.append((rank, pos, hit / (1 + len(sent) / 260), sent))

    picked.sort(key=lambda x: (-x[2], x[0], x[1]))
    chosen: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    total = 0
    for rank, pos, _score, sent in picked:
        if total + len(sent) > max_chars and chosen:
            continue
        # 分块有 80 字重叠，同一句话可能来自两个块；按前 24 字去重
        key = re.sub(r"\s+", "", sent)[:24]
        if key in seen:
            continue
        seen.add(key)
        chosen.append((rank, pos, sent))
        total += len(sent)
        if len(chosen) >= 3:
            break
    if not chosen:
        return ""
    chosen.sort(key=lambda x: (x[0], x[1]))
    text = "".join(s for _, _, s in chosen).strip()
    text = re.sub(r"\s{2,}", " ", text)
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    stop = max(cut.rfind("。"), cut.rfind("！"), cut.rfind("？"), cut.rfind("；"))
    return cut[:stop + 1] if stop >= 60 else cut


def stats() -> dict[str, Any]:
    """启动自检 / 模块栏展示用。"""
    index = get_index()
    return {
        "ok": bool(index.chunks),
        "docs": len(index.docs),
        "chunks": len(index.chunks),
        "chars": sum(d["chars"] for d in index.docs),
        "dir": str(config.KB_DIR),
        "documents": [{"title": d["title"], "file": d["file"], "chunks": d["chunks"]} for d in index.docs],
        "errors": list(_ERRORS),
        "built_at": round(_CACHE.get("built_at") or 0, 1),
    }
