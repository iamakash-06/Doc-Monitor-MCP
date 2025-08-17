"""
DocMonitor MCP server for web crawling and RAG.

This server provides tools to crawl websites using Crawl4AI, automatically detecting
the appropriate crawl method based on URL type (sitemap, txt file, or regular webpage).
"""
from mcp.server.fastmcp import FastMCP, Context
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import List, Dict, Any, Optional
from dotenv import load_dotenv
from pathlib import Path
import asyncio
import json
import os
import logging
from datetime import datetime
import psycopg2
from psycopg2.extras import Json

from crawl4ai import AsyncWebCrawler, BrowserConfig
from utils import (
    batch_upsert_documents, semantic_search_documents, is_openapi_url,
    fetch_openapi_spec, openapi_spec_to_markdown_chunks, is_sitemap, is_txt, parse_sitemap,
    smart_chunk_markdown, extract_section_info, improved_semantic_search, semantic_chunk_markdown,
    crawl_markdown_file, build_dispatcher, crawl_batch, crawl_website_recursively,
    build_metadata, analyze_change_impact, check_and_update_document_changes,
    process_openapi_documentation, process_sitemap_documentation, 
    process_text_file_documentation, process_website_documentation
)

# Import our new ingestion components
from ingestion import DocumentRouter, AdaptiveChunker
from database import get_db_connection

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# =========================
# Constants & Config
# =========================
CHUNK_SIZE = 5000
MAX_CONCURRENT = 10
MAX_DEPTH = 3
MEMORY_THRESHOLD_PERCENT = 70.0
CHECK_INTERVAL = 1.0

# Load environment variables from the project root .env file
project_root = Path(__file__).resolve().parent.parent
dotenv_path = project_root / '.env'
load_dotenv(dotenv_path, override=True)

# =========================
# Context
# =========================
@dataclass
class DocFetcherContext:
    """Context for the DocMonitor MCP server."""
    crawler: AsyncWebCrawler
    db_conn: psycopg2.extensions.connection

@asynccontextmanager
async def docfetcher_lifespan(server: FastMCP) -> AsyncIterator[DocFetcherContext]:
    """
    Manages the DocMonitor client lifecycle.
    """
    browser_config = BrowserConfig(headless=True, verbose=False)
    crawler = AsyncWebCrawler(config=browser_config)
    await crawler.__aenter__()
    db_conn = get_db_connection()
    try:
        yield DocFetcherContext(crawler=crawler, db_conn=db_conn)
    finally:
        await crawler.__aexit__(None, None, None)
        db_conn.close()

# =========================
# FastMCP Server Init
# =========================
mcp = FastMCP(
    "doc-monitor",
    description="MCP server for RAG and web crawling with DocMonitor",
    lifespan=docfetcher_lifespan,
    host=os.getenv("HOST", "0.0.0.0"),
    port=os.getenv("PORT", "8051")
)

# =========================
# MCP Tool Functions
# =========================
@mcp.tool()
async def check_document_changes(ctx: Context, url: str) -> str:
    """
    Check for changes in a document by comparing the latest version with the previous version.
    """
    try:
        crawler = ctx.request_context.lifespan_context.crawler
        db_conn = ctx.request_context.lifespan_context.db_conn
        result = await check_and_update_document_changes(crawler, db_conn, url)
        return json.dumps(result, indent=2)
    except Exception as e:
        print(f"[ERROR] Exception in check_document_changes: {e}")
        return json.dumps({"success": False, "url": url, "error": str(e)}, indent=2)

@mcp.tool()
async def monitor_documentation(ctx: Context, url: str, notes: str = None) -> str:
    """
    Add a documentation URL for monitoring, crawl and index its content with intelligent document
    type detection (OpenAPI, sitemaps, text files, web pages) and store in searchable vector database.
    """
    logger.info(f"🚀 Starting documentation monitoring for: {url}")
    
    try:
        db_conn = ctx.request_context.lifespan_context.db_conn
        crawler = ctx.request_context.lifespan_context.crawler
        
        logger.info("✅ Retrieved crawler and database connection from context")
        
        # Check if already monitored
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT id, status FROM monitored_documentations WHERE url = %s AND status = 'active'",
                (url,)
            )
            if cur.fetchone():
                logger.warning(f"⚠️ Documentation already monitored: {url}")
                return json.dumps({"success": False, "url": url, "error": "Documentation already monitored"}, indent=2)
        
        # Determine crawl type using our new DocumentRouter
        logger.info(f"🔍 Detecting document type for: {url}")
        router = DocumentRouter()
        doc_type = router.detect_document_type(url)
        
        # Map document type to crawl type for legacy compatibility
        crawl_type_mapping = {
            "openapi": "openapi",
            "swagger": "openapi", 
            "llms_txt": "text_file",
            "markdown": "text_file",
            "text": "text_file",
            "sitemap": "sitemap",
            "webpage": "webpage"
        }
        crawl_type = crawl_type_mapping.get(doc_type.value, "webpage")
        logger.info(f"✅ Detected document type: {doc_type.value} -> crawl_type: {crawl_type}")
        
        # Insert monitoring record
        logger.info(f"💾 Inserting monitoring record for {url}")
        with db_conn.cursor() as cur:
            cur.execute("""
                INSERT INTO monitored_documentations (url, crawl_type, status, notes, date_added)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (url) DO UPDATE SET
                    crawl_type = EXCLUDED.crawl_type,
                    status = EXCLUDED.status,
                    notes = EXCLUDED.notes
            """, (url, crawl_type, "active", notes, datetime.utcnow()))
            db_conn.commit()
        
        logger.info("✅ Monitoring record inserted successfully")
        
        # Process documentation based on type
        logger.info(f"🔄 Processing documentation with type: {crawl_type}")
        try:
            if crawl_type == "openapi":
                logger.info("🔧 Processing OpenAPI documentation...")
                crawl_results, chunk_count = await process_openapi_documentation(db_conn, url, CHUNK_SIZE)
                message = "OpenAPI spec processed and stored"
            elif crawl_type == "text_file":
                logger.info("📄 Processing text file documentation...")
                crawl_results = await process_text_file_documentation(crawler, url)
                chunk_count = await _process_crawl_results(db_conn, crawl_results, crawl_type)
                message = "Text file processed and stored"
            elif crawl_type == "sitemap":
                logger.info("🗺️ Processing sitemap documentation...")
                crawl_results = await process_sitemap_documentation(crawler, url, MAX_CONCURRENT)
                chunk_count = await _process_crawl_results(db_conn, crawl_results, crawl_type)
                message = "Sitemap processed and stored"
            else:
                logger.info("🌐 Processing website documentation...")
                crawl_results = await process_website_documentation(crawler, url, MAX_DEPTH, 100, 0.5)
                chunk_count = await _process_crawl_results(db_conn, crawl_results, crawl_type)
                message = "Website processed and stored"
            
            if not crawl_results:
                logger.error(f"❌ No content found for {url}")
                return json.dumps({"success": False, "url": url, "error": "No content found"}, indent=2)
            
            logger.info(f"✅ Processing completed: {len(crawl_results)} pages, {chunk_count} chunks")
            
            # Record initial change
            logger.info("📝 Recording initial change record...")
            with db_conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO document_changes 
                    (url, version, change_type, change_summary, change_impact, change_details, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (url, version) DO NOTHING
                """, (
                    url, 1, "added", "Initial version indexed", "high",
                    Json({"chunks": chunk_count}), datetime.utcnow()
                ))
                
                cur.execute("""
                    UPDATE monitored_documentations 
                    SET last_crawled_at = %s 
                    WHERE url = %s
                """, (datetime.utcnow(), url))
                
                db_conn.commit()
            
            logger.info("✅ Change record and monitoring update completed")
            
            result = {
                "success": True, 
                "url": url, 
                "crawl_type": crawl_type, 
                "document_type": doc_type.value,
                "pages_crawled": len(crawl_results), 
                "chunks_stored": chunk_count, 
                "message": message
            }
            logger.info(f"🎉 Documentation monitoring completed successfully: {result}")
            return json.dumps(result, indent=2)
            
        except ValueError as e:
            logger.error(f"❌ ValueError during processing: {str(e)}")
            return json.dumps({"success": False, "url": url, "error": str(e)}, indent=2)
            
    except Exception as e:
        logger.error(f"❌ Unexpected error in monitor_documentation: {str(e)}")
        return json.dumps({"success": False, "url": url, "error": str(e)}, indent=2)

async def _process_crawl_results(db_conn, crawl_results: list, crawl_type: str) -> int:
    """Helper function to process crawl results and return chunk count."""
    logger.info(f"🚀 Processing {len(crawl_results)} crawl results with crawl_type: {crawl_type}")
    
    # Initialize our new adaptive chunker
    chunker = AdaptiveChunker()
    logger.info("✅ AdaptiveChunker initialized")
    
    urls, chunk_numbers, contents, metadatas = [], [], [], []
    chunk_count = 0
    
    for doc_idx, doc in enumerate(crawl_results):
        source_url = doc['url']
        
        # Handle different data formats from our new workflow functions
        if 'markdown_chunks' in doc:
            chunks = doc['markdown_chunks']
            original_markdown = doc.get('original_markdown', '')
            logger.info(f"📄 Doc {doc_idx+1}: Using pre-chunked content - {len(chunks)} chunks")
        else:
            md = doc.get('markdown', '')
            if not md:
                logger.warning(f"⚠️ Doc {doc_idx+1}: No markdown content found, skipping")
                continue
                
            logger.info(f"📄 Doc {doc_idx+1}: Chunking {len(md)} characters with AdaptiveChunker")
            chunks = chunker.semantic_chunk(md)
            original_markdown = md
            logger.info(f"✅ Doc {doc_idx+1}: Created {len(chunks)} semantic chunks")
        
        # Process each chunk
        for i, chunk in enumerate(chunks):
            if not chunk or len(chunk.strip()) < 50:  # Skip very small chunks
                logger.warning(f"⚠️ Skipping very small chunk {i} ({len(chunk)} chars)")
                continue
                
            urls.append(source_url)
            chunk_numbers.append(i)
            contents.append(chunk)
            metadata = build_metadata(chunk, i, source_url, crawl_type=crawl_type, version=1)
            metadatas.append(metadata)
            chunk_count += 1
            
            if i == 0:  # Log first chunk details
                logger.info(f"📝 First chunk preview: {chunk[:100]}...")
    
    logger.info(f"📊 Total chunks to store: {chunk_count}")
    
    if chunk_count == 0:
        logger.error("❌ No valid chunks to store!")
        return 0
    
    # Prepare url_to_full_document mapping
    url_to_full_document = {}
    for doc in crawl_results:
        url = doc['url']
        if 'original_markdown' in doc:
            url_to_full_document[url] = doc['original_markdown']
        else:
            url_to_full_document[url] = doc.get('markdown', '')
    
    logger.info(f"💾 Storing {chunk_count} chunks in database...")
    
    try:
        batch_upsert_documents(db_conn, urls, chunk_numbers, contents, metadatas, url_to_full_document, batch_size=20)
        logger.info(f"✅ Successfully stored {chunk_count} chunks in database")
    except Exception as e:
        logger.error(f"❌ Failed to store chunks in database: {str(e)}")
        raise
    
    return chunk_count

@mcp.tool()
async def get_available_sources(ctx: Context) -> str:
    """Get all unique documentation sources currently indexed in the system."""
    try:
        db_conn = ctx.request_context.lifespan_context.db_conn
        with db_conn.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT metadata->>'source' as source 
                FROM crawled_pages 
                WHERE metadata->>'source' IS NOT NULL
            """)
            sources = sorted([row[0] for row in cur.fetchall() if row[0]])
        return json.dumps({"success": True, "sources": sources, "count": len(sources)}, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)

@mcp.tool()
async def check_all_document_changes(ctx: Context) -> str:
    """Check all monitored documentation URLs for changes."""
    try:
        crawler = ctx.request_context.lifespan_context.crawler
        db_conn = ctx.request_context.lifespan_context.db_conn
        
        with db_conn.cursor() as cur:
            cur.execute("SELECT DISTINCT url FROM crawled_pages")
            unique_urls = sorted(set(row[0] for row in cur.fetchall() if row[0]))
        
        if not unique_urls:
            return json.dumps({"success": False, "error": "No URLs found in the database"}, indent=2)
        
        all_results = []
        for url in unique_urls:
            res = await check_and_update_document_changes(crawler, db_conn, url)
            all_results.append(res)
        
        summary = {"success": True, "total_urls_checked": len(unique_urls), "results": all_results}
        return json.dumps(summary, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)

@mcp.tool()
async def perform_rag_query(ctx: Context, query: str, source: str = None, match_count: int = 5, endpoint: str = None, method: str = None) -> str:
    """Perform semantic vector search across indexed documentation."""
    try:
        db_conn = ctx.request_context.lifespan_context.db_conn
        filter_metadata = {}
        if source:
            filter_metadata["source"] = source
        if endpoint:
            filter_metadata["path"] = endpoint
        if method:
            filter_metadata["method"] = method.upper()
        docs = semantic_search_documents(db_conn, query, match_count, filter_metadata if filter_metadata else None)
        return json.dumps({"success": True, "query": query, "filter": filter_metadata, "context_documents": docs, "count": len(docs)}, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "query": query, "error": str(e)}, indent=2)

@mcp.tool()
async def advanced_rag_query(ctx: Context, query: str, source: str = None, match_count: int = 5, endpoint: str = None, method: str = None, similarity_threshold: float = 0.3, enable_reranking: bool = True) -> str:
    """Perform an advanced RAG query with improved semantic search."""
    try:
        db_conn = ctx.request_context.lifespan_context.db_conn
        
        filter_metadata = {}
        if source:
            filter_metadata["source"] = source
        if endpoint:
            filter_metadata["path"] = endpoint
        if method:
            filter_metadata["method"] = method.upper()
        
        docs = improved_semantic_search(
            db_conn, 
            query, 
            match_count=match_count,
            filter_metadata=filter_metadata if filter_metadata else None,
            similarity_threshold=similarity_threshold,
            enable_reranking=enable_reranking
        )
        
        query_analysis = {
            "original_query": query,
            "filter_applied": filter_metadata,
            "similarity_threshold": similarity_threshold,
            "reranking_enabled": enable_reranking,
            "results_found": len(docs)
        }
        
        enhanced_docs = []
        for doc in docs:
            enhanced_doc = dict(doc)
            content = doc.get('content', '').lower()
            query_terms = set(query.lower().split())
            
            enhanced_doc['relevance_indicators'] = {
                'similarity_score': doc.get('similarity', 0),
                'rerank_score': doc.get('rerank_score'),
                'exact_matches': sum(1 for term in query_terms if term in content),
                'content_length': len(doc.get('content', '')),
                'chunk_number': doc.get('chunk_number', 0)
            }
            
            enhanced_docs.append(enhanced_doc)
        
        return json.dumps({
            "success": True,
            "query_analysis": query_analysis,
            "context_documents": enhanced_docs,
            "count": len(enhanced_docs),
            "search_method": "advanced_semantic_search_with_reranking"
        }, indent=2)
        
    except Exception as e:
        return json.dumps({"success": False, "query": query, "error": str(e)}, indent=2)

@mcp.tool()
async def get_document_history(ctx: Context, url: str) -> str:
    """Get complete version history and change timeline for a monitored document."""
    try:
        db_conn = ctx.request_context.lifespan_context.db_conn
        with db_conn.cursor() as cur:
            cur.execute("""
                SELECT * FROM document_changes 
                WHERE url = %s 
                ORDER BY version DESC
            """, (url,))
            columns = [desc[0] for desc in cur.description]
            history = [dict(zip(columns, row)) for row in cur.fetchall()]
        return json.dumps({"success": True, "url": url, "history": history}, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "url": url, "error": str(e)}, indent=2)

@mcp.tool()
async def list_monitored_documentations(ctx: Context) -> str:
    """List all documentation URLs currently under active monitoring."""
    try:
        db_conn = ctx.request_context.lifespan_context.db_conn
        with db_conn.cursor() as cur:
            cur.execute("""
                SELECT url, date_added, crawl_type, status, last_crawled_at, notes, metadata 
                FROM monitored_documentations 
                WHERE status = 'active' 
                ORDER BY date_added
            """)
            columns = [desc[0] for desc in cur.description]
            docs = [dict(zip(columns, row)) for row in cur.fetchall()]
        return json.dumps({"success": True, "monitored_documentations": docs}, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)

@mcp.tool()
async def delete_documentation_from_monitoring(ctx: Context, url: str) -> str:
    """Remove documentation URL from active monitoring."""
    try:
        db_conn = ctx.request_context.lifespan_context.db_conn
        with db_conn.cursor() as cur:
            cur.execute("SELECT id FROM monitored_documentations WHERE url = %s", (url,))
            if not cur.fetchone():
                return json.dumps({"success": False, "url": url, "error": "Documentation not found"}, indent=2)
            
            cur.execute("""
                UPDATE monitored_documentations 
                SET status = 'deleted' 
                WHERE url = %s
            """, (url,))
            db_conn.commit()
            
        return json.dumps({"success": True, "url": url, "message": "Documentation removed from monitoring"}, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "url": url, "error": str(e)}, indent=2)

# =========================
# Entrypoint
# =========================
async def main():
    transport = os.getenv("TRANSPORT", "sse")
    if transport == 'sse':
        await mcp.run_sse_async()
    else:
        await mcp.run_stdio_async()

if __name__ == "__main__":
    asyncio.run(main())