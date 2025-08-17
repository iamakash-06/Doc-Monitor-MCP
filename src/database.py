"""
Database operations for the doc-monitor MCP server.
Handles local PostgreSQL connection and document storage operations.
"""
import os
from typing import List, Dict, Any
import concurrent.futures
import psycopg2
from psycopg2.extras import Json
import numpy as np

from embeddings import batch_create_embeddings, contextualize_chunk_worker

def register_vector(conn):
    """
    Register the vector type with PostgreSQL connection.
    This is needed for pgvector support.
    """
    cur = conn.cursor()
    cur.execute("SELECT typname FROM pg_type WHERE typname = 'vector'")
    if not cur.fetchone():
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
    
    # Create a custom vector type adapter
    def adapt_numpy_array(numpy_array):
        return psycopg2.extensions.AsIs(f"'[{','.join(map(str, numpy_array))}]'::vector")
    
    # Register the adapter
    psycopg2.extensions.register_adapter(np.ndarray, adapt_numpy_array)
    
    # Register the vector type
    VECTOR = psycopg2.extensions.new_type(
        (17001,),  # This OID might need to be adjusted based on your PostgreSQL setup
        'vector',
        lambda data, cursor: np.array(eval(data)) if data else None
    )
    psycopg2.extensions.register_type(VECTOR)

def get_db_connection() -> psycopg2.extensions.connection:
    """
    Create and return a PostgreSQL connection using environment variables.
    """
    db_host = os.getenv("DB_HOST", "localhost")
    db_port = os.getenv("DB_PORT", "5433")
    db_name = os.getenv("DB_NAME", "postgres")
    db_user = os.getenv("DB_USER", "postgres")
    db_password = os.getenv("DB_PASSWORD", "postgres")
    
    conn = psycopg2.connect(
        host=db_host,
        port=db_port,
        dbname=db_name,
        user=db_user,
        password=db_password
    )
    
    # Register vector type support
    register_vector(conn)
    return conn

def batch_upsert_documents(
    conn: psycopg2.extensions.connection,
    urls: List[str],
    chunk_numbers: List[int],
    contents: List[str],
    metadatas: List[Dict[str, Any]],
    url_to_full_document: Dict[str, str],
    batch_size: int = 20
) -> None:
    """
    Add or update documents in PostgreSQL in batches.
    Handles document chunking, embedding creation, and storage.
    """
    unique_urls = list(set(urls))
    
    with conn.cursor() as cur:
        # Delete existing records for these URLs
        if unique_urls:
            cur.execute(
                "DELETE FROM crawled_pages WHERE url = ANY(%s)",
                (unique_urls,)
            )
        
        # Process documents in batches
        for i in range(0, len(contents), batch_size):
            batch_end = min(i + batch_size, len(contents))
            batch_urls = urls[i:batch_end]
            batch_chunk_numbers = chunk_numbers[i:batch_end]
            batch_contents = contents[i:batch_end]
            batch_metadatas = metadatas[i:batch_end]
            
            # Apply contextual processing if enabled
            if os.getenv("MODEL_CHOICE"):
                processed_contents = _process_contextual_batch(
                    batch_urls, batch_contents, batch_metadatas, url_to_full_document
                )
            else:
                processed_contents = batch_contents
            
            # Create embeddings for the batch
            batch_embeddings = batch_create_embeddings(processed_contents)
            
            # Insert each document in the batch
            for j, content in enumerate(processed_contents):
                try:
                    cur.execute("""
                        INSERT INTO crawled_pages 
                        (url, chunk_number, content, metadata, embedding)
                        VALUES (%s, %s, %s, %s, %s)
                    """, (
                        batch_urls[j],
                        batch_chunk_numbers[j],
                        content,
                        Json(batch_metadatas[j]),
                        np.array(batch_embeddings[j])
                    ))
                except Exception as e:
                    print(f"Error inserting document {batch_urls[j]}: {e}")
            
            conn.commit()

def _process_contextual_batch(
    batch_urls: List[str],
    batch_contents: List[str],
    batch_metadatas: List[Dict[str, Any]],
    url_to_full_document: Dict[str, str]
) -> List[str]:
    """Process batch contents with contextual embeddings."""
    process_args = []
    for j, content in enumerate(batch_contents):
        url = batch_urls[j]
        full_document = url_to_full_document.get(url, "")
        process_args.append((url, content, full_document))
    
    contextual_contents = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        future_to_idx = {
            executor.submit(contextualize_chunk_worker, arg): idx 
            for idx, arg in enumerate(process_args)
        }
        
        for future in concurrent.futures.as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                result, success = future.result()
                contextual_contents.append(result)
                if success:
                    batch_metadatas[idx]["contextual_embedding"] = True
            except Exception as e:
                print(f"Error processing chunk {idx}: {e}")
                contextual_contents.append(batch_contents[idx])
    
    if len(contextual_contents) != len(batch_contents):
        print(f"Warning: Expected {len(batch_contents)} results but got {len(contextual_contents)}")
        contextual_contents = batch_contents
    
    return contextual_contents