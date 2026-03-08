from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, HttpUrl

from app.api.http_auth import get_current_user
from app.repositories.websites_repo import WebsitesRepo
from app.services.web_scraper_service import WebScraperService
from app.services.chat_service import ChatService

router = APIRouter(prefix="/websites", tags=["websites"])


class CrawlWebsiteRequest(BaseModel):
    url: HttpUrl
    max_pages: int = 10
    conversation_id: str | None = None


class AskWebsiteRequest(BaseModel):
    question: str
    top_k: int = 4


async def _collect_text(messages: list[dict]) -> str:
    full = ""
    async for delta in ChatService.stream_reply(messages):
        full += delta
    return full


@router.post("/crawl")
async def crawl_website(req: CrawlWebsiteRequest, user: dict = Depends(get_current_user)):
    pages = WebScraperService.crawl_site(str(req.url), max_pages=req.max_pages)
    if not pages:
        raise HTTPException(status_code=400, detail="No pages could be scraped from that URL")

    website = await WebsitesRepo.create_website(
        user_id=user["_id"],
        conversation_id=req.conversation_id,
        url=str(req.url),
        max_pages=req.max_pages,
        title=pages[0].get("title") or str(req.url),
    )
    page_docs = await WebScraperService.build_page_docs(user["_id"], website["_id"], req.conversation_id, pages)
    chunk_docs = await WebScraperService.build_chunk_docs(user["_id"], website["_id"], req.conversation_id, pages)
    await WebsitesRepo.replace_pages(user["_id"], website["_id"], page_docs)
    await WebsitesRepo.replace_chunks(user["_id"], website["_id"], chunk_docs)
    await WebsitesRepo.update_website(website["_id"], user["_id"], {"page_count": len(page_docs), "chunk_count": len(chunk_docs)})
    website = await WebsitesRepo.get_website(user["_id"], website["_id"])
    return {
        "message": "Crawl completed",
        "website": website,
        "saved_pages": len(page_docs),
        "saved_chunks": len(chunk_docs),
        "urls": [p["url"] for p in page_docs],
    }


@router.get("")
async def list_websites(limit: int = 50, conversation_id: str | None = None, user: dict = Depends(get_current_user)):
    return {"websites": await WebsitesRepo.list_websites(user["_id"], conversation_id=conversation_id, limit=limit)}


@router.get("/{website_id}/pages")
async def get_website_pages(website_id: str, limit: int = 200, user: dict = Depends(get_current_user)):
    website = await WebsitesRepo.get_website(user["_id"], website_id)
    if not website:
        raise HTTPException(status_code=404, detail="Website not found")
    return {"website": website, "pages": await WebsitesRepo.get_pages(user["_id"], website_id, limit=limit)}


@router.get("/{website_id}/summary")
async def summarize_website(website_id: str, user: dict = Depends(get_current_user)):
    website = await WebsitesRepo.get_website(user["_id"], website_id)
    if not website:
        raise HTTPException(status_code=404, detail="Website not found")
    pages = await WebsitesRepo.get_pages(user["_id"], website_id, limit=200)
    if not pages:
        raise HTTPException(status_code=400, detail="No pages found for this website")

    context = []
    for p in pages:
        context.append(f"URL: {p['url']}\nTITLE: {p['title']}\nCONTENT:\n{p['text']}\n{'-'*80}")
    context_text = "\n".join(context)[:20000]
    summary = await _collect_text([
        {"role": "system", "content": "Summarize the scraped website content clearly and accurately. Use only the provided content."},
        {"role": "user", "content": f"Summarize this website content:\n\n{context_text}"},
    ])
    return {"website": website, "summary": summary}


@router.post("/{website_id}/ask")
async def ask_website(website_id: str, req: AskWebsiteRequest, user: dict = Depends(get_current_user)):
    website = await WebsitesRepo.get_website(user["_id"], website_id)
    if not website:
        raise HTTPException(status_code=404, detail="Website not found")

    chunks = await WebsitesRepo.get_chunks(user["_id"], website_id, limit=5000)
    if not chunks:
        raise HTTPException(status_code=400, detail="No website chunks found. Crawl the website first.")

    selected = await WebScraperService.retrieve_top_k(req.question, chunks, k=req.top_k)
    if not selected:
        return {"question": req.question, "top_k": req.top_k, "answer": "I could not find that information in the scraped website content.", "sources": [], "evidence_chunk_ids": []}

    context_parts = []
    for ch in selected:
        context_parts.append(
            f"CHUNK_ID: {ch['id']}\nURL: {ch['url']}\nTITLE: {ch['title']}\nTEXT:\n{ch['text']}\n{'-'*60}\n"
        )
    context = "\n".join(context_parts)[:20000]
    answer = await _collect_text([
        {"role": "system", "content": (
            "Answer ONLY using the provided website chunks. If the answer is not present, say exactly: "
            "I could not find that information in the scraped website content. Cite supporting chunk IDs inline like [12]."
        )},
        {"role": "user", "content": f"Chunks:\n\n{context}\n\nQuestion: {req.question}"},
    ])
    sources = sorted({ch["url"] for ch in selected})
    return {
        "question": req.question,
        "top_k": req.top_k,
        "answer": answer,
        "sources": sources,
        "evidence_chunk_ids": [ch["id"] for ch in selected],
    }
