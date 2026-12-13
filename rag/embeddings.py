"""
Centralized, thread-safe embedding model singleton for Tata AI Legal Document Intelligence.
Uses lightweight Gemini Embeddings API so the app runs cleanly on 512MB free cloud tiers
without loading heavy local PyTorch weights.
"""

import os
import threading
from dotenv import load_dotenv
from langchain_google_genai import GoogleGenerativeAIEmbeddings

load_dotenv()

_embeddings = None
_lock = threading.Lock()

DEFAULT_EMBEDDING_MODEL = os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")


def get_embeddings(model_name: str = DEFAULT_EMBEDDING_MODEL) -> GoogleGenerativeAIEmbeddings:
    """
    Returns a shared singleton instance of GoogleGenerativeAIEmbeddings.
    Thread-safe and initialized lazily on first access.
    """
    global _embeddings
    if _embeddings is None:
        with _lock:
            if _embeddings is None:
                _embeddings = GoogleGenerativeAIEmbeddings(
                    model=model_name,
                    google_api_key=os.getenv("GEMINI_API_KEY"),
                )
    return _embeddings
