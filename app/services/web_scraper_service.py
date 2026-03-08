from __future__ import annotations

import re
from collections import Counter, deque
from datetime import datetime, timezone
from math import log
from typing import List, Dict
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

from app.core.config import settings
from app.services.embeddings_service import EmbeddingsService

SKIP_EXTENSIONS = (
    ".pdf", ".zip", ".rar", ".7z",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".mp4", ".mov", ".avi", ".mp3", ".wav",
    ".css", ".js", ".json", ".xml",
)
_WORD_RE = re.compile(r"[a-zA-Z0-9]+")


def normalize_url(url: str) -> str:
    url, _ = urldefrag((url or "").strip())
    if url.endswith("/") and len(url) > len("https://a.b/"):
        url = url.rstrip("/")
    return url


def is_probably_a_file(url: str) -> bool:
    u = (url or "").lower()
    return any(u.endswith(ext) for ext in SKIP_EXTENSIONS)


def clean_text(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines()]
    parts = [line for line in lines if line]
    return "\n".join(parts)


def fetch_page(url: str, timeout: int = 20) -> tuple[str, str]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AIWorkspaceScraper/1.0"
    }
    resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    content_type = (resp.headers.get("content-type") or "").lower()
    if "text/html" not in content_type:
        raise ValueError(f"Non-HTML content-type: {content_type}")
    return str(resp.url), resp.text


def extract_page_data(html: str, base_url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe"]):
        tag.decompose()

    title = soup.title.string.strip() if soup.title and soup.title.string else "No title"
    text = clean_text(soup.get_text(separator="\n"))

    noise = [
        "This page displays a fallback because interactive scripts did not run.",
        "Possible causes include disabled JavaScript",
    ]
    for n in noise:
        text = text.replace(n, "")
    text = clean_text(text)

    internal_links = []
    base_domain = urlparse(base_url).netloc
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        full_url = normalize_url(urljoin(base_url, href))
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc != base_domain:
            continue
        if is_probably_a_file(full_url):
            continue
        if full_url not in internal_links:
            internal_links.append(full_url)

    return {"url": base_url, "title": title, "text": text, "internal_links": internal_links}


def chunk_text(text: str, max_chars: int, overlap: int) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []
    text = re.sub(r"\n{3,}", "\n\n", text)
    chunks = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == len(text):
            break
        start = max(0, end - overlap)
    return chunks


def _tokenize(text: str) -> List[str]:
    return [t.lower() for t in _WORD_RE.findall(text or "")]


def _build_idf(items: List[Dict], field: str = "text") -> Dict[str, float]:
    N = max(1, len(items))
    df = Counter()
    for it in items:
        tokens = set(_tokenize(it.get(field, "")))
        for t in tokens:
            df[t] += 1
    return {t: log((N + 1) / (d + 1)) + 1.0 for t, d in df.items()}


def score_chunks(question: str, chunks: List[Dict]) -> List[Dict]:
    q_tokens = _tokenize(question)
    if not q_tokens or not chunks:
        return []
    idf = _build_idf(chunks, field="text")
    q_counts = Counter(q_tokens)
    scored = []
    for ch in chunks:
        c_counts = Counter(_tokenize(ch.get("text", "")))
        score = 0.0
        for t, qt in q_counts.items():
            tf = c_counts.get(t, 0)
            if tf:
                score += (1 + log(tf)) * idf.get(t, 1.0) * qt
        scored.append({**ch, "kw_score": score})
    scored.sort(key=lambda x: x["kw_score"], reverse=True)
    return scored


def _normalize_scores(items: List[Dict], key: str) -> List[Dict]:
    vals = [it.get(key, 0.0) for it in items]
    if not vals:
        return items
    mn, mx = min(vals), max(vals)
    if mx == mn:
        for it in items:
            it[key] = 0.0
        return items
    for it in items:
        it[key] = (it.get(key, 0.0) - mn) / (mx - mn)
    return items


class WebScraperService:
    @staticmethod
    def crawl_site(seed_url: str, max_pages: int = 10) -> list[dict]:
        seed_url = normalize_url(seed_url)
        visited = set()
        queue = deque([seed_url])
        pages: list[dict] = []
        while queue and len(pages) < max_pages:
            url = queue.popleft()
            if url in visited:
                continue
            visited.add(url)
            try:
                final_url, html = fetch_page(url)
                final_url = normalize_url(final_url)
                data = extract_page_data(html, final_url)
                pages.append({
                    "url": data["url"],
                    "title": data["title"],
                    "text": data["text"],
                })
                for link in data["internal_links"]:
                    if link not in visited:
                        queue.append(link)
            except Exception:
                continue
        return pages

    @staticmethod
    async def build_page_docs(user_id: str, website_id: str, conversation_id: str | None, pages: list[dict]) -> list[dict]:
        docs = []
        now = datetime.now(timezone.utc)
        for idx, p in enumerate(pages, start=1):
            docs.append({
                "user_id": user_id,
                "website_id": website_id,
                "conversation_id": conversation_id,
                "page_index": idx,
                "url": p["url"],
                "title": p["title"],
                "text": p["text"],
                "created_at": now,
            })
        return docs

    @staticmethod
    async def build_chunk_docs(user_id: str, website_id: str, conversation_id: str | None, pages: list[dict]) -> list[dict]:
        docs = []
        now = datetime.now(timezone.utc)
        chunk_id = 0
        for page_index, p in enumerate(pages, start=1):
            chunks = chunk_text(p.get("text", ""), max_chars=settings.rag_chunk_size, overlap=settings.rag_chunk_overlap)
            for chunk_index, chunk in enumerate(chunks):
                chunk_id += 1
                emb = await EmbeddingsService.embed_text(chunk)
                docs.append({
                    "user_id": user_id,
                    "website_id": website_id,
                    "conversation_id": conversation_id,
                    "id": chunk_id,
                    "page_index": page_index,
                    "url": p["url"],
                    "title": p["title"],
                    "text": chunk,
                    "chunk_index": chunk_index,
                    "embedding": emb,
                    "created_at": now,
                })
        return docs

    @staticmethod
    async def retrieve_top_k(question: str, chunks: List[dict], k: int = 6, alpha: float = 0.7) -> List[dict]:
        if not chunks:
            return []
        q_emb = await EmbeddingsService.embed_text(question)
        emb_scored = []
        for ch in chunks:
            emb = ch.get("embedding") or []
            if not emb:
                continue
            denom = sum(x * x for x in q_emb) ** 0.5 * sum(x * x for x in emb) ** 0.5 + 1e-12
            score = sum(a * b for a, b in zip(q_emb, emb)) / denom
            emb_scored.append({**ch, "emb_score": score, "kw_score": 0.0})
        emb_scored.sort(key=lambda x: x["emb_score"], reverse=True)

        by_id = {it["id"]: it for it in emb_scored[:max(30, k * 5)]}
        for it in score_chunks(question, chunks)[:max(50, k * 8)]:
            cid = it["id"]
            if cid in by_id:
                by_id[cid]["kw_score"] = it.get("kw_score", 0.0)
            else:
                by_id[cid] = {**it, "emb_score": 0.0}

        items = list(by_id.values())
        _normalize_scores(items, "emb_score")
        _normalize_scores(items, "kw_score")
        for it in items:
            it["score"] = alpha * it.get("emb_score", 0.0) + (1 - alpha) * it.get("kw_score", 0.0)
        items.sort(key=lambda x: x["score"], reverse=True)
        return items[:k]
