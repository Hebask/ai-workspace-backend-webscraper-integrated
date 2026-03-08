from __future__ import annotations

from app.core.config import settings
from app.repositories.files_repo import FilesRepo
from app.services.pdf_service import PdfService
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
import json
import asyncio
from datetime import datetime, timezone
from bson import ObjectId
import base64
from app.core.security import decode_token
from app.repositories.chat_repo import ChatRepo
from app.services.chat_service import ChatService
from app.services.usage_service import UsageService
from app.repositories.usage_repo import UsageRepo
from app.repositories.websites_repo import WebsitesRepo
from app.services.image_service import ImageService
from app.tools.mcp_client import MCPClient
from app.services.web_scraper_service import WebScraperService
import re

router = APIRouter(tags=["ws"])


def _json(obj) -> str:
    def default(o):
        if isinstance(o, datetime):
            return o.isoformat()
        if isinstance(o, ObjectId):
            return str(o)
        return str(o)

    return json.dumps(obj, ensure_ascii=False, default=default)


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()

    user = None
    running_jobs: dict[str, asyncio.Task] = {}

    await ws.send_text(_json({"type": "hello", "message": "WS connected. Send {action:'auth', token:'...'}"}))

    async def send(obj: dict):
        await ws.send_text(_json(obj))

    async def handle_chat(job_id: str, conversation_id: str | None, message: str):
        try:
            await send({"type": "started", "action": "chat", "job_id": job_id})

            allowed, used, limit = UsageService.add_and_check(user["_id"], user.get("plan", "free"), "chat", 1)
            if not allowed:
                await send({"type": "error", "error": "Quota exceeded", "kind": "chat", "used": used, "limit": limit, "job_id": job_id})
                return
            await UsageRepo.log_event(user["_id"], "chat", 1, meta={"source": "ws_chat"})

            conv = await ChatRepo.ensure_conversation(user["_id"], conversation_id, title="New chat")
            if not conv:
                await send({"type": "error", "job_id": job_id, "error": "Conversation not found"})
                return
            conversation_id_local = conv["_id"]
            await send({"type": "conversation", "job_id": job_id, "conversation_id": conversation_id_local})

            await ChatRepo.add_message(
                user_id=user["_id"],
                conversation_id=conversation_id_local,
                role="user",
                content=message,
            )
            await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

            history = await ChatRepo.get_messages(user["_id"], conversation_id_local, limit=50)
            openai_input = [{"role": "system", "content": "You are a helpful assistant."}]
            for m in history:
                role = m.get("role", "user")
                if role not in ("user", "assistant", "system"):
                    role = "user"
                openai_input.append({"role": role, "content": m.get("content", "")})

            full = ""
            async for delta in ChatService.stream_reply(openai_input):
                full += delta
                await send({"type": "delta", "job_id": job_id, "delta": delta})

            await ChatRepo.add_message(
                user_id=user["_id"],
                conversation_id=conversation_id_local,
                role="assistant",
                content=full,
                meta={"provider": "openai", "model": settings.openai_model},
            )
            await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

            await send(
                {
                    "type": "result",
                    "action": "chat",
                    "job_id": job_id,
                    "conversation_id": conversation_id_local,
                    "message": full,
                }
            )

        except asyncio.CancelledError:
            await send({"type": "cancelled", "job_id": job_id})
            raise
        except Exception as e:
            await send({"type": "error", "job_id": job_id, "error": f"{type(e).__name__}: {e}"})

    try:
        while True:
            raw = await ws.receive_text()

            try:
                data = json.loads(raw)
            except Exception:
                await send({"type": "error", "error": "Invalid JSON"})
                continue

            try:
                action = data.get("action")

                if action == "auth":
                    token = (data.get("token") or "").strip()
                    if not token:
                        await send({"type": "error", "error": "Missing token"})
                        continue

                    if token.startswith("Bearer "):
                        token = token.split(" ", 1)[1].strip()

                    payload = decode_token(token)
                    if payload.get("type") != "access":
                        await send({"type": "error", "error": "Invalid token type"})
                        continue

                    user = {"_id": payload["sub"], "email": payload.get("email"), "plan": payload.get("plan", "free")}
                    await send({"type": "authed", "user": user})
                    continue

                if not user:
                    await send({"type": "error", "error": "Not authenticated. Send {action:'auth', token:'...'} first."})
                    continue

                # -------------------------
                # ASSISTANT (lightweight router)
                # -------------------------
                if action == "assistant":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    message = (data.get("message") or "").strip()
                    conversation_id = data.get("conversation_id")

                    if not message:
                        await send({"type": "error", "job_id": job_id, "error": "Missing message"})
                        continue

                    await send({"type": "started", "action": "assistant", "job_id": job_id})

                    allowed, used, limit = UsageService.add_and_check(user["_id"], user.get("plan", "free"), "chat", 1)
                    if not allowed:
                        await send({"type": "error", "error": "Quota exceeded", "kind": "chat", "used": used, "limit": limit, "job_id": job_id})
                        continue
                    await UsageRepo.log_event(user["_id"], "chat", 1, meta={"source": "ws_assistant"})

                    conv = await ChatRepo.ensure_conversation(user["_id"], conversation_id, title="New chat")
                    if not conv:
                        await send({"type": "error", "job_id": job_id, "error": "Conversation not found"})
                        continue
                    conversation_id_local = conv["_id"]

                    await ChatRepo.add_message(
                        user_id=user["_id"],
                        conversation_id=conversation_id_local,
                        role="user",
                        content=message,
                        meta={"kind": "assistant"},
                    )
                    await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

                    msg_l = message.lower()
                    artifacts: list[dict] = []
                    final_text = ""

                    wants_image = any(k in msg_l for k in ["generate an image", "create an image", "/image", "image of", "draw "])
                    crawl_match = re.match(r"^/crawlsite\s+(https?://\S+)(?:\s+(\d+))?\s*$", message, flags=re.IGNORECASE)
                    ask_site_match = re.match(r"^/asksite\s+([0-9a-fA-F]{24})\s+(.+)$", message, flags=re.IGNORECASE | re.DOTALL)
                    summarize_site_match = re.match(r"^/summarizesite\s+([0-9a-fA-F]{24})\s*$", message, flags=re.IGNORECASE)
                    if crawl_match:
                        url = crawl_match.group(1)
                        max_pages = int(crawl_match.group(2) or 10)
                        await send({"type": "progress", "action": "assistant", "job_id": job_id, "stage": "crawl_website"})
                        pages = WebScraperService.crawl_site(url, max_pages=max_pages)
                        if not pages:
                            final_text = "I couldn't scrape any HTML pages from that URL."
                        else:
                            website = await WebsitesRepo.create_website(user_id=user["_id"], conversation_id=conversation_id_local, url=url, max_pages=max_pages, title=pages[0].get("title") or url)
                            page_docs = await WebScraperService.build_page_docs(user["_id"], website["_id"], conversation_id_local, pages)
                            chunk_docs = await WebScraperService.build_chunk_docs(user["_id"], website["_id"], conversation_id_local, pages)
                            await WebsitesRepo.replace_pages(user["_id"], website["_id"], page_docs)
                            await WebsitesRepo.replace_chunks(user["_id"], website["_id"], chunk_docs)
                            website = await WebsitesRepo.update_website(website["_id"], user["_id"], {"page_count": len(page_docs), "chunk_count": len(chunk_docs)})
                            artifacts = [{"type": "website", "website_id": website["_id"], "url": url, "pages": len(page_docs), "chunks": len(chunk_docs)}]
                            final_text = f"Done. Crawled {len(page_docs)} pages from {url}. Website ID: {website['_id']}. Use /asksite {website['_id']} <question> or /summarizesite {website['_id']}."
                    elif ask_site_match:
                        website_id = ask_site_match.group(1)
                        question = ask_site_match.group(2).strip()
                        await send({"type": "progress", "action": "assistant", "job_id": job_id, "stage": "ask_website"})
                        website = await WebsitesRepo.get_website(user["_id"], website_id)
                        if not website:
                            final_text = "I couldn't find that website_id in your account."
                        else:
                            chunks = await WebsitesRepo.get_chunks(user["_id"], website_id, limit=5000)
                            selected = await WebScraperService.retrieve_top_k(question, chunks, k=settings.rag_top_k)
                            if not selected:
                                final_text = "I could not find that information in the scraped website content."
                            else:
                                openai_input = [{"role": "system", "content": "Answer ONLY using the provided website chunks. If the answer is not present, say exactly: I could not find that information in the scraped website content. Cite supporting chunk IDs inline like [12]."}, {"role": "user", "content": "Chunks:\n\n" + "\n\n".join([f"CHUNK_ID: {ch['id']}\nURL: {ch['url']}\nTITLE: {ch['title']}\nTEXT:\n{ch['text']}" for ch in selected])[:20000] + f"\n\nQuestion: {question}"}]
                                async for delta in ChatService.stream_reply(openai_input):
                                    final_text += delta
                                    await send({"type": "delta", "job_id": job_id, "delta": delta})
                                artifacts = [{"type": "website_answer", "website_id": website_id, "sources": sorted({ch["url"] for ch in selected}), "evidence_chunk_ids": [ch["id"] for ch in selected]}]
                    elif summarize_site_match:
                        website_id = summarize_site_match.group(1)
                        await send({"type": "progress", "action": "assistant", "job_id": job_id, "stage": "summarize_website"})
                        website = await WebsitesRepo.get_website(user["_id"], website_id)
                        if not website:
                            final_text = "I couldn't find that website_id in your account."
                        else:
                            pages = await WebsitesRepo.get_pages(user["_id"], website_id, limit=200)
                            openai_input = [{"role": "system", "content": "Summarize the scraped website content clearly and accurately. Use only the provided content."}, {"role": "user", "content": "Summarize this website content:\n\n" + "\n\n".join([f"URL: {p['url']}\nTITLE: {p['title']}\nCONTENT:\n{p['text']}" for p in pages])[:20000]}]
                            async for delta in ChatService.stream_reply(openai_input):
                                final_text += delta
                                await send({"type": "delta", "job_id": job_id, "delta": delta})
                            artifacts = [{"type": "website_summary", "website_id": website_id}]
                    elif wants_image:
                        prompt = re.sub(r"^/image\s+", "", message, flags=re.IGNORECASE).strip() or message
                        await send({"type": "progress", "action": "assistant", "job_id": job_id, "stage": "image_generate"})
                        image_doc = await ImageService.generate_and_save(user_id=user["_id"], prompt=prompt, size=settings.openai_image_size)
                        url = ImageService.public_url(user["_id"], image_doc["filename"])
                        artifacts = [{"type": "image", "url": url, "filename": image_doc["filename"], "prompt": prompt}]
                        final_text = f"Done. Generated image: {url}"
                    else:
                        m = re.search(r"\b([0-9a-fA-F]{24})\b", message)
                        if m:
                            file_id = m.group(1)
                            question = message.replace(file_id, "").strip() or "Summarize this PDF."
                            await send({"type": "progress", "action": "assistant", "job_id": job_id, "stage": "ask_pdf"})

                            file_doc = await FilesRepo.get_file(user["_id"], file_id)
                            if not file_doc:
                                final_text = "I couldn't find that file_id in your account."
                            else:
                                all_chunks = await FilesRepo.get_chunks_for_file(user["_id"], file_id, limit=3000)
                                top_k = await PdfService.retrieve_top_k(question, all_chunks, k=settings.rag_top_k)

                                context_lines = [f"[{i}] (page {ch['page']}) {ch['text']}" for i, ch in enumerate(top_k, start=1)]
                                system = (
                                    "You answer strictly from the provided PDF snippets. "
                                    "If the answer is not in the snippets, say you don't know. "
                                    "Cite sources like [1], [2] referencing the snippet numbers."
                                )
                                user_prompt = "PDF snippets:\n" + "\n\n".join(context_lines) + f"\n\nQuestion: {question}"
                                openai_input = [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}]

                                async for delta in ChatService.stream_reply(openai_input):
                                    final_text += delta
                                    await send({"type": "delta", "job_id": job_id, "delta": delta})

                                citations = [{"snippet": i + 1, "page": ch["page"]} for i, ch in enumerate(top_k)]
                                artifacts = [{"type": "pdf_citations", "file_id": file_id, "citations": citations}]
                        else:
                            history = await ChatRepo.get_messages(user["_id"], conversation_id_local, limit=50)
                            openai_input = [{"role": "system", "content": "You are a helpful assistant."}]
                            for mm in history:
                                r = mm.get("role", "user")
                                if r not in ("user", "assistant", "system"):
                                    r = "user"
                                openai_input.append({"role": r, "content": mm.get("content", "")})
                            async for delta in ChatService.stream_reply(openai_input):
                                final_text += delta
                                await send({"type": "delta", "job_id": job_id, "delta": delta})

                    await ChatRepo.add_message(
                        user_id=user["_id"],
                        conversation_id=conversation_id_local,
                        role="assistant",
                        content=final_text,
                        meta={"provider": "openai", "model": settings.openai_model, "artifacts": artifacts},
                    )
                    await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

                    await send(
                        {
                            "type": "result",
                            "action": "assistant",
                            "job_id": job_id,
                            "conversation_id": conversation_id_local,
                            "message": final_text,
                            "artifacts": artifacts,
                        }
                    )
                    continue

                if action == "chat":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    conversation_id = data.get("conversation_id")
                    message = (data.get("message") or "").strip()

                    if not message:
                        await send({"type": "error", "job_id": job_id, "error": "Missing message"})
                        continue

                    task = asyncio.create_task(handle_chat(job_id, conversation_id, message))
                    running_jobs[job_id] = task
                    continue

                if action == "cancel":
                    job_id = data.get("job_id")
                    t = running_jobs.get(job_id)
                    if t and not t.done():
                        t.cancel()
                        await send({"type": "cancelling", "job_id": job_id})
                    else:
                        await send({"type": "error", "error": "Job not found or already finished", "job_id": job_id})
                    continue

                if action == "list_conversations":
                    convs = await ChatRepo.list_conversations(user["_id"], limit=int(data.get("limit") or 50))
                    await send({"type": "result", "action": "list_conversations", "conversations": convs})
                    continue

                if action == "get_messages":
                    conversation_id = data.get("conversation_id")
                    msgs = await ChatRepo.get_messages(user["_id"], conversation_id, limit=int(data.get("limit") or 50))
                    await send({"type": "result", "action": "get_messages", "messages": msgs})
                    continue

                if action == "upload_pdf":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    conversation_id = data.get("conversation_id")
                    filename = data.get("filename") or "upload.pdf"
                    content_b64 = data.get("content_b64") or ""

                    if not content_b64:
                        await send({"type": "error", "job_id": job_id, "error": "Missing content_b64"})
                        continue

                    await send({"type": "started", "action": "upload_pdf", "job_id": job_id})

                    pdf_bytes = base64.b64decode(content_b64)
                    storage_path = PdfService.save_pdf_bytes(user["_id"], pdf_bytes, filename)

                    file_doc = await FilesRepo.create_file(
                        user_id=user["_id"],
                        conversation_id=conversation_id,
                        filename=filename,
                        storage_path=storage_path,
                        size_bytes=len(pdf_bytes),
                    )

                    await send({"type": "progress", "action": "upload_pdf", "job_id": job_id, "stage": "extract_text"})
                    pages = PdfService.read_pdf_text_by_page(storage_path)

                    await send({"type": "progress", "action": "upload_pdf", "job_id": job_id, "stage": "chunk_embed"})
                    chunk_docs = await PdfService.chunk_and_embed_pages(
                        user_id=user["_id"],
                        file_id=file_doc["_id"],
                        conversation_id=conversation_id,
                        pages=pages,
                    )
                    inserted = await FilesRepo.insert_chunks(chunk_docs)

                    await send(
                        {
                            "type": "result",
                            "action": "upload_pdf",
                            "job_id": job_id,
                            "file": file_doc,
                            "pages": len(pages),
                            "chunks": inserted,
                        }
                    )
                    continue

                if action == "ask_pdf":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    file_id = data.get("file_id")
                    question = (data.get("question") or "").strip()
                    conversation_id = data.get("conversation_id")
                    top_k_req = int(data.get("top_k") or settings.rag_top_k)

                    if not file_id:
                        await send({"type": "error", "job_id": job_id, "error": "Missing file_id"})
                        continue
                    if not question:
                        await send({"type": "error", "job_id": job_id, "error": "Missing question"})
                        continue

                    await send({"type": "started", "action": "ask_pdf", "job_id": job_id})

                    conv = await ChatRepo.ensure_conversation(user["_id"], conversation_id, title="New chat")
                    if not conv:
                        await send({"type": "error", "job_id": job_id, "error": "Conversation not found"})
                        continue
                    conversation_id_local = conv["_id"]

                    await ChatRepo.add_message(
                        user_id=user["_id"],
                        conversation_id=conversation_id_local,
                        role="user",
                        content=question,
                        meta={"kind": "ask_pdf", "file_id": file_id},
                    )
                    await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

                    file_doc = await FilesRepo.get_file(user["_id"], file_id)
                    if not file_doc:
                        await send({"type": "error", "job_id": job_id, "error": "File not found"})
                        continue

                    all_chunks = await FilesRepo.get_chunks_for_file(user["_id"], file_id, limit=3000)
                    top_chunks = await PdfService.retrieve_top_k(question, all_chunks, k=top_k_req)

                    context_lines = []
                    for i, ch in enumerate(top_chunks, start=1):
                        context_lines.append(f"[{i}] (page {ch['page']}) {ch['text']}")

                    system = (
                        "You answer strictly from the provided PDF snippets.\n"
                        "If the answer is not in the snippets, say you don't know.\n"
                        "Cite sources like [1], [2] referencing the snippet numbers."
                    )
                    user_prompt = "PDF snippets:\n" + "\n\n".join(context_lines) + f"\n\nQuestion: {question}"

                    openai_input = [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_prompt},
                    ]

                    full = ""
                    async for delta in ChatService.stream_reply(openai_input):
                        full += delta
                        await send({"type": "delta", "job_id": job_id, "delta": delta})

                    citations = [{"snippet": i + 1, "page": ch["page"]} for i, ch in enumerate(top_chunks)]

                    await ChatRepo.add_message(
                        user_id=user["_id"],
                        conversation_id=conversation_id_local,
                        role="assistant",
                        content=full,
                        meta={"kind": "ask_pdf", "file_id": file_id, "citations": citations},
                    )
                    await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

                    await send(
                        {
                            "type": "result",
                            "action": "ask_pdf",
                            "job_id": job_id,
                            "conversation_id": conversation_id_local,
                            "answer": full,
                            "citations": citations,
                        }
                    )
                    continue

                if action == "crawl_website":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    url = (data.get("url") or "").strip()
                    max_pages = int(data.get("max_pages") or 10)
                    conversation_id = data.get("conversation_id")

                    if not url:
                        await send({"type": "error", "job_id": job_id, "error": "Missing url"})
                        continue

                    await send({"type": "started", "action": "crawl_website", "job_id": job_id})
                    pages = WebScraperService.crawl_site(url, max_pages=max_pages)
                    if not pages:
                        await send({"type": "error", "job_id": job_id, "error": "No pages could be scraped from that URL"})
                        continue

                    website = await WebsitesRepo.create_website(
                        user_id=user["_id"],
                        conversation_id=conversation_id,
                        url=url,
                        max_pages=max_pages,
                        title=pages[0].get("title") or url,
                    )
                    page_docs = await WebScraperService.build_page_docs(user["_id"], website["_id"], conversation_id, pages)
                    chunk_docs = await WebScraperService.build_chunk_docs(user["_id"], website["_id"], conversation_id, pages)
                    await WebsitesRepo.replace_pages(user["_id"], website["_id"], page_docs)
                    await WebsitesRepo.replace_chunks(user["_id"], website["_id"], chunk_docs)
                    website = await WebsitesRepo.update_website(website["_id"], user["_id"], {"page_count": len(page_docs), "chunk_count": len(chunk_docs)})

                    await send({
                        "type": "result",
                        "action": "crawl_website",
                        "job_id": job_id,
                        "website": website,
                        "saved_pages": len(page_docs),
                        "saved_chunks": len(chunk_docs),
                        "urls": [p["url"] for p in page_docs],
                    })
                    continue

                if action == "list_websites":
                    websites = await WebsitesRepo.list_websites(user["_id"], conversation_id=data.get("conversation_id"), limit=int(data.get("limit") or 50))
                    await send({"type": "result", "action": "list_websites", "websites": websites})
                    continue

                if action == "website_pages":
                    website_id = data.get("website_id")
                    if not website_id:
                        await send({"type": "error", "error": "Missing website_id"})
                        continue
                    website = await WebsitesRepo.get_website(user["_id"], website_id)
                    if not website:
                        await send({"type": "error", "error": "Website not found", "website_id": website_id})
                        continue
                    pages = await WebsitesRepo.get_pages(user["_id"], website_id, limit=int(data.get("limit") or 200))
                    await send({"type": "result", "action": "website_pages", "website": website, "pages": pages})
                    continue

                if action == "summarize_website":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    website_id = data.get("website_id")
                    if not website_id:
                        await send({"type": "error", "job_id": job_id, "error": "Missing website_id"})
                        continue
                    website = await WebsitesRepo.get_website(user["_id"], website_id)
                    if not website:
                        await send({"type": "error", "job_id": job_id, "error": "Website not found"})
                        continue
                    pages = await WebsitesRepo.get_pages(user["_id"], website_id, limit=200)
                    if not pages:
                        await send({"type": "error", "job_id": job_id, "error": "No pages found for this website"})
                        continue
                    await send({"type": "started", "action": "summarize_website", "job_id": job_id})
                    context_lines = []
                    for p in pages:
                        context_lines.append(f"URL: {p['url']}\nTITLE: {p['title']}\nCONTENT:\n{p['text']}\n{'-'*80}")
                    openai_input = [
                        {"role": "system", "content": "Summarize the scraped website content clearly and accurately. Use only the provided content."},
                        {"role": "user", "content": f"Summarize this website content:\n\n{'\n'.join(context_lines)[:20000]}"},
                    ]
                    full = ""
                    async for delta in ChatService.stream_reply(openai_input):
                        full += delta
                        await send({"type": "delta", "job_id": job_id, "delta": delta})
                    await send({"type": "result", "action": "summarize_website", "job_id": job_id, "website": website, "summary": full})
                    continue

                if action == "ask_website":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    website_id = data.get("website_id")
                    question = (data.get("question") or "").strip()
                    top_k_req = int(data.get("top_k") or settings.rag_top_k)
                    if not website_id:
                        await send({"type": "error", "job_id": job_id, "error": "Missing website_id"})
                        continue
                    if not question:
                        await send({"type": "error", "job_id": job_id, "error": "Missing question"})
                        continue
                    website = await WebsitesRepo.get_website(user["_id"], website_id)
                    if not website:
                        await send({"type": "error", "job_id": job_id, "error": "Website not found"})
                        continue
                    chunks = await WebsitesRepo.get_chunks(user["_id"], website_id, limit=5000)
                    if not chunks:
                        await send({"type": "error", "job_id": job_id, "error": "No website chunks found. Crawl the website first."})
                        continue
                    await send({"type": "started", "action": "ask_website", "job_id": job_id})
                    selected = await WebScraperService.retrieve_top_k(question, chunks, k=top_k_req)
                    if not selected:
                        await send({"type": "result", "action": "ask_website", "job_id": job_id, "answer": "I could not find that information in the scraped website content.", "sources": [], "evidence_chunk_ids": []})
                        continue
                    context_lines = []
                    for ch in selected:
                        context_lines.append(f"CHUNK_ID: {ch['id']}\nURL: {ch['url']}\nTITLE: {ch['title']}\nTEXT:\n{ch['text']}\n{'-'*60}")
                    openai_input = [
                        {"role": "system", "content": "Answer ONLY using the provided website chunks. If the answer is not present, say exactly: I could not find that information in the scraped website content. Cite supporting chunk IDs inline like [12]."},
                        {"role": "user", "content": f"Chunks:\n\n{'\n'.join(context_lines)[:20000]}\n\nQuestion: {question}"},
                    ]
                    full = ""
                    async for delta in ChatService.stream_reply(openai_input):
                        full += delta
                        await send({"type": "delta", "job_id": job_id, "delta": delta})
                    await send({
                        "type": "result",
                        "action": "ask_website",
                        "job_id": job_id,
                        "question": question,
                        "answer": full,
                        "sources": sorted({ch["url"] for ch in selected}),
                        "evidence_chunk_ids": [ch["id"] for ch in selected],
                    })
                    continue

                if action == "image_generate":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    prompt = (data.get("prompt") or "").strip()
                    size = data.get("size") or settings.openai_image_size

                    if not prompt:
                        await send({"type": "error", "job_id": job_id, "error": "Missing prompt"})
                        continue

                    allowed, used, limit = UsageService.add_and_check(user["_id"], user.get("plan", "free"), "image", 1)
                    if not allowed:
                        await send({"type": "error", "error": "Quota exceeded", "kind": "image", "used": used, "limit": limit, "job_id": job_id})
                        continue
                    await UsageRepo.log_event(user["_id"], "image", 1, meta={"source": "ws_image_generate"})

                    await send({"type": "started", "action": "image_generate", "job_id": job_id})

                    image_doc = await ImageService.generate_and_save(user_id=user["_id"], prompt=prompt, size=size)
                    url = ImageService.public_url(user["_id"], image_doc["filename"])

                    await send(
                        {
                            "type": "result",
                            "action": "image_generate",
                            "job_id": job_id,
                            "image": {
                                "url": url,
                                "filename": image_doc["filename"],
                                "prompt": prompt,
                                "size": size,
                            },
                        }
                    )
                    continue

                if action == "image_public_link":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    filename = (data.get("filename") or "").strip()
                    ttl_sec = int(data.get("ttl_sec") or 600)

                    if not filename:
                        await send({"type": "error", "job_id": job_id, "error": "Missing filename"})
                        continue

                    await send({"type": "started", "action": "image_public_link", "job_id": job_id})
                    url = await ImageService.create_public_link(user["_id"], filename, ttl_sec=ttl_sec)

                    await send({"type": "result", "action": "image_public_link", "job_id": job_id, "url": url, "ttl_sec": ttl_sec})
                    continue

                if action == "mcp_tool_list":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    await send({"type": "started", "action": "mcp_tool_list", "job_id": job_id})
                    client = MCPClient(settings.mcp_base_url)
                    tools = await client.list_tools()
                    await send({"type": "result", "action": "mcp_tool_list", "job_id": job_id, "tools": tools})
                    continue

                if action == "mcp_tool_call":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    tool = data.get("tool")
                    args = data.get("args") or {}
                    await send({"type": "started", "action": "mcp_tool_call", "job_id": job_id})
                    client = MCPClient(settings.mcp_base_url)
                    result = await client.call_tool(tool, args)
                    await send({"type": "result", "action": "mcp_tool_call", "job_id": job_id, "tool": tool, "result": result})
                    continue

                if action == "tool_list":
                    job_id = data.get("job_id") or f"job_{id(ws)}"
                    await send({"type": "started", "action": "tool_list", "job_id": job_id})
                    await send({"type": "result", "action": "tool_list", "job_id": job_id, "tools": []})
                    continue

                if action == "ping":
                    await send({"type": "pong", "ts": datetime.now(timezone.utc).isoformat()})
                    continue

                await send({"type": "error", "error": f"Unknown action: {action}"})

            except Exception as e:
                await send({"type": "error", "error": f"{type(e).__name__}: {e}"})
                continue

    except WebSocketDisconnect:
        for t in running_jobs.values():
            if not t.done():
                t.cancel()
        return