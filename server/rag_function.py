import asyncio
import os
import re
from typing import Any
from loguru import logger
from pipecat.services.llm_service import FunctionCallParams
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
import warnings
try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import vertexai
        from vertexai.preview import rag
except ImportError:
    vertexai = None
    rag = None
import google.auth
from google.auth.transport.requests import AuthorizedSession
import threading

_rag_session_lock = threading.Lock()
_rag_http_session: AuthorizedSession | None = None


def _get_rag_http_session() -> AuthorizedSession:
    """Return a pooled, thread-safe AuthorizedSession for Vertex AI RAG REST queries."""
    global _rag_http_session
    if _rag_http_session is not None:
        return _rag_http_session
    with _rag_session_lock:
        if _rag_http_session is None:
            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            _rag_http_session = AuthorizedSession(credentials)
        return _rag_http_session

# RAG Configuration Helpers
def get_rag_config():
    """Dynamically fetch RAG configuration."""
    corpus_id = os.getenv("RAG_CORPUS_RESOURCE_ID")
    project_id = os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or ""
    
    def extract_location(cid):
        if not cid: return "us-central1"
        match = re.search(r"locations/([^/]+)/ragCorpora", cid)
        return match.group(1) if match else "us-central1"
    
    location = extract_location(corpus_id)
    return corpus_id, project_id, location

# Lazy initialization flag
_vertex_initialized = False

def initialize_vertex_if_needed():
    """Initialize Vertex AI dynamically if not already done."""
    global _vertex_initialized
    if _vertex_initialized:
        return True

    corpus_id, project_id, location = get_rag_config()

    if vertexai is None:
        if project_id and location:
            _vertex_initialized = True
            return True
        logger.warning("[RAG] Missing config for init - Project: %s, Location: %s", project_id, location)
        return False

    try:
        if project_id and location:
            vertexai.init(project=project_id, location=location)
            _vertex_initialized = True
            logger.info(f"[RAG] Vertex AI initialized - Project: {project_id}, Location: {location}")
            return True
        else:
            logger.warning(f"[RAG] Missing config for init - Project: {project_id}, Location: {location}")
            return False
    except Exception as e:
        logger.error(f"[RAG] Failed to initialize Vertex AI: {e}")
        return False


def _retrieve_contexts_rest(
    corpus_id: str,
    project_id: str,
    location: str,
    query: str,
    total_records: int,
) -> list[str]:
    """Retrieve contexts via the Vertex AI RAG REST API when vertexai SDK is absent."""
    session = _get_rag_http_session()
    url = (
        f"https://{location}-aiplatform.googleapis.com/v1beta1/"
        f"projects/{project_id}/locations/{location}:retrieveContexts"
    )
    payload: dict[str, Any] = {
        "vertexRagStore": {"ragResources": [{"ragCorpus": corpus_id}]},
        "query": {"text": query, "similarityTopK": int(total_records)},
    }
    http_response = session.post(url, json=payload, timeout=15)
    http_response.raise_for_status()
    body = http_response.json()
    contexts = body.get("contexts", {}).get("contexts", [])
    return [ctx.get("text", "") for ctx in contexts if ctx.get("text")]

# Schema definition
search_knowledge_base_schema = FunctionSchema(
    name="search_knowledge_base",
    description="Retrieve factual information, policies, or technical data from the knowledge base.",
    properties={
        "query_for_vector_search": {
            "type": "string",
            "description": "The search query translated to English if necessary."
        },
        "total_records": {
            "type": "integer",
            "description": "Number of records to retrieve (default: 5, use 10-15 for complex queries)."
        },
    },
    required=["query_for_vector_search", "total_records"],
)

async def search_knowledge_base_handler(params: FunctionCallParams):
    """Handle search_knowledge_base function calls using Vertex AI RAG."""
    query = params.arguments.get("query_for_vector_search", "")
    total_records = params.arguments.get("total_records", 5)

    # Resolve config dynamically
    corpus_id, project_id, location = get_rag_config()

    if not corpus_id:
        logger.warning("[RAG] RAG_CORPUS_RESOURCE_ID not set")
        await params.result_callback({"content": "Knowledge base not configured."})
        return

    # Ensure Vertex AI is initialized
    if not initialize_vertex_if_needed():
        logger.error("[RAG] Vertex AI initialization failed")
        await params.result_callback({"content": "Knowledge base service unavailable."})
        return

    logger.bind(private=True).info("[RAG] Query: {}, Records: {}, Location: {}", query, total_records, location)

    try:
        # Query RAG corpus
        # Run in executor to avoid blocking event loop
        loop = asyncio.get_running_loop()
        if rag is not None:
            response = await loop.run_in_executor(
                None,
                lambda: rag.retrieval_query(
                    rag_resources=[rag.RagResource(rag_corpus=corpus_id)],
                    text=query,
                    similarity_top_k=total_records,
                )
            )
            raw_texts = [
                ctx.text
                for ctx in (response.contexts.contexts if response.contexts and response.contexts.contexts else [])
                if getattr(ctx, "text", None)
            ]
        else:
            raw_texts = await loop.run_in_executor(
                None,
                lambda: _retrieve_contexts_rest(
                    corpus_id, project_id, location, query, total_records
                ),
            )

        # Extract results
        results = []
        for text in raw_texts:
            if "Answer:" in text:
                answer = text.split("Answer:")[-1].strip()
                results.append(answer)
            else:
                results.append(text)

        if not results:
            result = "No relevant information found in the knowledge base."
        else:
            unique_results = list(dict.fromkeys(results))
            result = "\n\n".join(f"{i}. {r}" for i, r in enumerate(unique_results, 1))

        logger.info(f"[RAG] Found {len(results)} results")

        # Save result to file for inspection
        try:
            file_path = os.path.join(os.path.dirname(__file__), "rag_last_result.txt")
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(result)
            logger.info(f"[RAG] Saved result to {file_path} (Length: {len(result)})")
        except Exception as e:
            logger.error(f"Failed to save RAG result: {e}")

    except Exception as e:
        logger.error(f"Knowledge base search error: {e}")
        result = "Knowledge base search failed. Please try again."

    await params.result_callback({"content": result})
