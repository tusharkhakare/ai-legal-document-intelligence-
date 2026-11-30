"""
Persistent Unlimited User Memory & Self-Learning Store.
Embeds user prompts, corrections, and learned rules into ChromaDB so the AI
remembers past context and improves from user prompts over time (Claude/ChatGPT-style memory).
"""

import os
import re
import threading
from typing import Optional, List
from langchain_chroma import Chroma
from langchain_core.documents import Document as LCDocument

from rag.embeddings import get_embeddings
from backend.crud import create_or_update_learned_pattern, get_learned_patterns

USER_MEMORY_VECTOR_DIR = os.getenv("USER_MEMORY_VECTOR_DIR", "vector_store/user_memory_db")
_memory_lock = threading.Lock()


def _get_memory_vector_store() -> Chroma:
    """Return the persistent ChromaDB instance for unlimited user memory."""
    os.makedirs(USER_MEMORY_VECTOR_DIR, exist_ok=True)
    return Chroma(
        collection_name="user_prompt_memory",
        persist_directory=USER_MEMORY_VECTOR_DIR,
        embedding_function=get_embeddings()
    )


def save_memory_embedding(
    text: str,
    username: str = "anonymous",
    memory_type: str = "interaction",
    topic: str = "general",
    memory_id: Optional[int] = None
) -> None:
    """Persist an unlimited memory entry into the semantic vector store."""
    if not text or not text.strip():
        return
    try:
        with _memory_lock:
            vs = _get_memory_vector_store()
            doc = LCDocument(
                page_content=text.strip()[:4000],
                metadata={
                    "username": username or "anonymous",
                    "memory_type": memory_type,
                    "topic": topic,
                    "memory_id": str(memory_id or "")
                }
            )
            vs.add_documents([doc])
    except Exception as e:
        print("Warning: failed to save semantic memory:", repr(e))


def retrieve_relevant_memories(
    query: str,
    username: Optional[str] = None,
    db=None,
    k: int = 4
) -> str:
    """
    Retrieve relevant learned rules from the DB and semantically similar past
    interactions/corrections from ChromaDB to inject into the LLM prompt.
    """
    sections: List[str] = []

    # 1. Active learned rules / user preferences from SQLite/DB
    if db is not None:
        try:
            patterns = get_learned_patterns(db, username=username, limit=8)
            if patterns:
                rule_lines = [
                    f"- [{p.pattern_type.upper()} | {p.topic}] {p.learned_instruction}"
                    for p in patterns
                ]
                sections.append("LEARNED USER RULES & PREFERENCES:\n" + "\n".join(rule_lines))
        except Exception as e:
            print("Warning: failed to load learned patterns from DB:", repr(e))

    # 2. Semantically similar past user prompts / corrections from ChromaDB
    if query and query.strip():
        try:
            with _memory_lock:
                vs = _get_memory_vector_store()
                results = vs.similarity_search(query.strip(), k=k)
            if results:
                mem_lines = []
                for idx, doc in enumerate(results, 1):
                    m_type = doc.metadata.get("memory_type", "interaction")
                    mem_lines.append(f"{idx}. ({m_type}) {doc.page_content[:600]}")
                sections.append("RELEVANT PAST USER MEMORY:\n" + "\n".join(mem_lines))
        except Exception as e:
            print("Warning: failed to query semantic memory:", repr(e))

    return "\n\n".join(sections)


# Triggers indicating the user is teaching a rule, preference, or correction via prompt
_LEARNING_TRIGGERS = [
    r"\balways\b",
    r"\bnever\b",
    r"\bremember\b",
    r"\bfrom now on\b",
    r"\bprefer\b",
    r"\bour policy\b",
    r"\bour company\b",
    r"\bwe require\b",
    r"\bmake sure to\b",
    r"\bkeep in mind\b",
    r"\bnote that\b",
    r"\binstead of\b",
    r"\bcorrect(?:ion)?\b",
    r"\bdo not accept\b",
    r"\bdon't accept\b",
]
_LEARNING_REGEX = re.compile("|".join(_LEARNING_TRIGGERS), re.IGNORECASE)


def _infer_topic(text: str) -> str:
    lowered = text.lower()
    topic_map = {
        "indemnification": ["indemnif", "hold harmless"],
        "liability": ["liability", "cap", "consequential", "damages"],
        "termination": ["terminat", "notice period", "exit"],
        "confidentiality": ["confidential", "nda", "trade secret"],
        "data_privacy": ["dpdp", "gdpr", "privacy", "personal data"],
        "ip_rights": ["intellectual property", "ip ", "copyright", "patent"],
        "payment": ["payment", "invoice", "net 30", "fee", "penalty"],
        "jurisdiction": ["arbitration", "jurisdiction", "governing law"],
        "warranty": ["warrant", "sla", "uptime"],
    }
    for topic, keywords in topic_map.items():
        if any(kw in lowered for kw in keywords):
            return topic
    return "general_legal"


def extract_and_learn_from_prompt(
    user_prompt: str,
    db,
    username: str = "global"
) -> Optional[str]:
    """
    Self-learning detector: inspects a user prompt for explicit instructions,
    preferences, or domain rules and stores them in LearnedPattern + ChromaDB.
    Returns the learned instruction string if a new rule was captured.
    """
    if not user_prompt or len(user_prompt.strip()) < 12 or db is None:
        return None

    text = user_prompt.strip()
    if not _LEARNING_REGEX.search(text):
        return None

    topic = _infer_topic(text)
    instruction = text if len(text) <= 400 else text[:397] + "..."
    pattern = create_or_update_learned_pattern(
        db=db,
        topic=topic,
        learned_instruction=instruction,
        pattern_type="preference",
        username=username or "global",
        source_prompt=text,
        confidence_score=85
    )
    save_memory_embedding(
        text=f"Learned Rule ({topic}): {instruction}",
        username=username or "global",
        memory_type="learned_rule",
        topic=topic,
        memory_id=pattern.id
    )
    return instruction
