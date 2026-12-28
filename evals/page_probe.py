"""What the ingestion's own crawler receives for each candidate URL (no model, no database)."""

import asyncio
import json
import sys

import httpx

from app.rag.crawler import Crawler, load_sources

URLS = sys.argv[1:]


async def main() -> None:
    sources = load_sources()
    out = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        crawler = Crawler(sources, client)
        for url in URLS:
            robots = await crawler.allowed_by_robots(url)
            page = await crawler.fetch(url)
            out.append(
                {
                    "asked": url,
                    "robots_allows": robots,
                    "final_url": page.url if page else None,
                    "title": page.title if page else None,
                    "lang": page.lang if page else None,
                    "chars": len(page.text) if page else 0,
                    "text": page.text if page else None,
                }
            )
    print(json.dumps(out, ensure_ascii=False, indent=1))


asyncio.run(main())
