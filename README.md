# AI Workspace Backend (WebSocket + MongoDB Atlas + RAG + Images + MCP)

A production-oriented FastAPI backend for a multi-user AI “workspace”:
- JWT auth (register/login)
- WebSocket chat (streaming deltas)
- Per-user conversations stored in MongoDB (Atlas supported)
- PDF upload + chunking + retrieval (RAG)
- Image generation + secure public share links
- Website scraping + website QA (crawl a site, store pages/chunks in MongoDB, ask questions grounded in crawled content)
- MCP integration (tool server) for extending capabilities
- Redis-based usage quotas (per plan)

## Features
- **Auth**: `/auth/register`, `/auth/login`, `/auth/me`
- **WebSocket**: `/ws` (auth + assistant + chat + list conversations/messages)
- **Conversations API**: `GET /conversations`, `GET /conversations/{id}/messages`
- **Files**: `POST /files/upload` (multipart)
- **Images**: generate + serve, optional public links
- **Atlas-first** deployment supported

## Quickstart

1) Create `.env` from example:
```bash
cp .env.example .env
```

2) Set in .env:

MONGO_URI (Atlas)

OPENAI_API_KEY

JWT_SECRET

3) Run:
```bash
docker compose up -d --build
```
3) Open:

http://localhost:8000/health

http://localhost:8000/docs

# WebSocket

Connect: ws://localhost:8000/ws

### Send:
```json
{"action":"auth","token":"<ACCESS_TOKEN>"}
{"action":"assistant","job_id":"a1","message":"Hello"}
{"action":"list_conversations","limit":20}
```


## Website Scraper Integration

### HTTP endpoints
- `POST /websites/crawl`
- `GET /websites`
- `GET /websites/{website_id}/pages`
- `GET /websites/{website_id}/summary`
- `POST /websites/{website_id}/ask`

Example crawl body:
```json
{
  "url": "https://www.python.org",
  "max_pages": 10,
  "conversation_id": null
}
```

Example ask body:
```json
{
  "question": "Where can I find PEPs and the PEP index?",
  "top_k": 6
}
```

### WebSocket actions
```json
{"action":"crawl_website","job_id":"w1","url":"https://www.python.org","max_pages":10}
{"action":"list_websites","limit":20}
{"action":"website_pages","website_id":"<WEBSITE_ID>"}
{"action":"summarize_website","job_id":"w2","website_id":"<WEBSITE_ID>"}
{"action":"ask_website","job_id":"w3","website_id":"<WEBSITE_ID>","question":"Where can I find PEPs and the PEP index?","top_k":6}
```

### Assistant shortcuts
Inside the existing assistant chat flow, you can now use:
- `/crawlsite https://example.com 10`
- `/summarizesite <website_id>`
- `/asksite <website_id> your question here`
