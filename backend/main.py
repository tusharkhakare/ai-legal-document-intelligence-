import asyncio
import hashlib
import os
import re
import threading
from contextlib import asynccontextmanager
from typing import List, Optional
from urllib.parse import urlencode
import requests as http_requests

from fastapi import FastAPI, Depends, UploadFile, File, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session
from pydantic import BaseModel
from langgraph.types import Command

from backend.database import engine, SessionLocal
from backend.models import (
    Base,
    Clause,
    RiskFlag,
    ReviewDecision
)
from backend.crud import (
    create_document,
    get_documents,
    get_document_by_id,
    update_document,
    delete_document,
    get_next_analysis_run_id,
    create_clause,
    create_clauses_batch,
    create_risk_flag,
    create_risk_flags_batch,
    create_review_decision,
    get_clauses,
    get_risk_flags,
    get_review_decisions,
    create_prompt_memory,
    get_prompt_memories,
    count_prompt_memories,
    update_prompt_feedback,
    create_or_update_learned_pattern,
    get_learned_patterns,
    delete_learned_pattern,
    get_user_by_email,
    create_user,
    authenticate_user,
    get_all_users,
    set_user_active_status,
    ensure_default_admin
)

from graph.graph import graph
from graph.nodes import analysis_progress, document_qa, analyze_realtime_clause
from rag.document_retriever import cleanup_document_vector_store
from rag.create_embeddings import build_kb_embeddings
from rag.embeddings import get_embeddings
from rag.kb_retriever import get_kb_retriever
from rag.memory_store import (
    save_memory_embedding,
    retrieve_relevant_memories,
    extract_and_learn_from_prompt,
    _infer_topic
)

def _warmup_models():
    """Preload embedding client and ensure KB vector store exists on startup."""
    try:
        if os.getenv("GEMINI_API_KEY"):
            get_embeddings()
            kb_dir = "vector_store/chroma_db"
            if not os.path.isdir(kb_dir) or not os.listdir(kb_dir):
                build_kb_embeddings(persist_dir=kb_dir)
            get_kb_retriever()
    except Exception as e:
        print("Warmup warning:", repr(e), flush=True)

@asynccontextmanager
async def lifespan(app: FastAPI):
    threading.Thread(target=_warmup_models, daemon=True).start()
    yield

app = FastAPI(
    title = "AI Legal Intelligence API",
    version = "1.1.0",
    lifespan = lifespan
)

# ----------------------------------------------
# CORS Middleware
# ----------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_origins = ["*"],
    allow_credentials = True,
    allow_methods = ["*"],
    allow_headers = ["*"]
)

# ----------------------------------------------
# Request Models
# ----------------------------------------------

class GraphRequest(BaseModel):
    document_id: int
    document_path: str
    user_query: str
    thread_id: str
    username: Optional[str] = "anonymous"


class ReviewRequest(BaseModel):
    decision: str
    thread_id: str

class DocumentQARequest(BaseModel):
    document_vector_store_path: str
    user_question: str
    username: Optional[str] = "anonymous"
    session_id: Optional[str] = None
    document_id: Optional[int] = None

class ClauseAnalysisRequest(BaseModel):
    clause_text: str
    contract_type: Optional[str] = "Commercial Contract"
    language: Optional[str] = "English"
    username: Optional[str] = "anonymous"

class MemoryFeedbackRequest(BaseModel):
    memory_id: int
    feedback_rating: int  # 1 (helpful) or -1 (needs correction)
    user_correction: Optional[str] = None
    username: Optional[str] = "anonymous"

class TeachRuleRequest(BaseModel):
    topic: Optional[str] = None
    learned_instruction: str
    pattern_type: Optional[str] = "preference"
    username: Optional[str] = "global"

class SignUpRequest(BaseModel):
    full_name: str
    email: str
    password: str

class LoginRequest(BaseModel):
    email: str
    password: str

class GoogleCallbackRequest(BaseModel):
    code: str
    redirect_uri: Optional[str] = None

class UserStatusRequest(BaseModel):
    is_active: bool

# ----------------------------------------------
# Create Database Tables
# ----------------------------------------------

Base.metadata.create_all(bind = engine)
try:
    with engine.begin() as _conn:
        _conn.execute(text("ALTER TABLE documents ADD COLUMN owner_email VARCHAR"))
except Exception:
    pass

# ----------------------------------------------
# Basic API Routing
# ----------------------------------------------

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.api_route("/", methods=["GET", "HEAD"])
def read_root():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.isfile(index_path):
        return FileResponse(index_path)
    return {
        "message": "Welcome to the AI Legal Intelligence API",
        "version": "1.1.0"
    }

@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    return {
        "status": "healthy"
    }

# ----------------------------------------------
# Database Session Dependency
# ----------------------------------------------

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ----------------------------------------------
# Document Q&A
# ----------------------------------------------

@app.post("/document-qa")
async def ask_document_question(request: DocumentQARequest, db: Session = Depends(get_db)):
    username = request.username or "anonymous"
    memory_context = retrieve_relevant_memories(
        query=request.user_question,
        username=username,
        db=db
    )

    answer = await asyncio.to_thread(
        document_qa,
        request.document_vector_store_path,
        request.user_question,
        memory_context
    )

    # Store unlimited prompt + answer in SQLite and ChromaDB vector memory
    mem_record = create_prompt_memory(
        db=db,
        user_prompt=request.user_question,
        ai_response=answer,
        username=username,
        session_id=request.session_id,
        document_id=request.document_id,
        interaction_type="qa"
    )
    save_memory_embedding(
        text=f"User Question: {request.user_question}\nAssistant Answer: {answer}",
        username=username,
        memory_type="qa",
        topic=_infer_topic(request.user_question),
        memory_id=mem_record.id
    )
    learned_rule = extract_and_learn_from_prompt(
        user_prompt=request.user_question,
        db=db,
        username=username
    )

    return {
        "answer": answer,
        "memory_id": mem_record.id,
        "learned_rule": learned_rule,
        "used_memory": bool(memory_context)
    }

# ----------------------------------------------
# Real-Time Open-World Clause Analysis
# ----------------------------------------------

@app.post("/analyze-clause")
async def analyze_clause(request: ClauseAnalysisRequest, db: Session = Depends(get_db)):
    if not request.clause_text.strip():
        raise HTTPException(status_code=400, detail="Clause text cannot be empty.")

    username = request.username or "anonymous"
    memory_context = retrieve_relevant_memories(
        query=request.clause_text,
        username=username,
        db=db
    )

    result = await asyncio.to_thread(
        analyze_realtime_clause,
        request.clause_text,
        request.contract_type or "Commercial Contract",
        request.language or "English",
        memory_context
    )

    mem_record = create_prompt_memory(
        db=db,
        user_prompt=request.clause_text,
        ai_response=str(result),
        username=username,
        interaction_type="clause_scan"
    )
    save_memory_embedding(
        text=f"Clause Scanned: {request.clause_text}\nRisk Verdict: {result.get('risk_level', '')} - {result.get('compliance_verdict', '')}",
        username=username,
        memory_type="clause_scan",
        topic=result.get("clause_category", "general"),
        memory_id=mem_record.id
    )

    return result

# ----------------------------------------------
# Analysis Progress
# ----------------------------------------------

@app.get("/analysis-progress/{thread_id}")
def get_analysis_progress(thread_id: str):
    return {
        "thread_id": thread_id,
        "stage": analysis_progress.get(thread_id, "starting")
    }

# ----------------------------------------------
# Upload Document with Security Validations
# ----------------------------------------------

MAX_UPLOAD_SIZE = 50 * 1024 * 1024 # 50 MB limit

@app.post("/documents")
async def add_document(
    file: UploadFile = File(...),
    x_user_email: Optional[str] = Header(default=None),
    username: Optional[str] = Query(default=None),
    db: Session = Depends(get_db)
):
    owner = (x_user_email or username or "anonymous").strip().lower()
    owner_dir = hashlib.sha256(owner.encode("utf-8")).hexdigest()[:12]

    # Sanitize filename against directory traversal
    raw_name = os.path.basename(file.filename)
    safe_name = re.sub(r'[^a-zA-Z0-9_.-]', '_', raw_name)
    if not safe_name:
        safe_name = "uploaded_document"

    user_upload_dir = os.path.join("uploads", owner_dir)
    os.makedirs(user_upload_dir, exist_ok=True)
    file_path = os.path.join(user_upload_dir, safe_name)

    content = await file.read()
    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum allowed size of {MAX_UPLOAD_SIZE // (1024 * 1024)}MB."
        )

    with open(file_path, "wb") as output_file:
        output_file.write(content)

    document = create_document(
        db = db,
        file_name = safe_name,
        file_path = file_path,
        owner_email = owner
    )

    return {
        "id": document.id,
        "file_name": document.file_name,
        "status": document.status,
        "file_path": file_path,
        "owner_email": document.owner_email
    }

# ----------------------------------------------
# Document CRUD Endpoints
# ----------------------------------------------

@app.get("/documents")
def read_documents(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    x_user_email: Optional[str] = Header(default=None),
    username: Optional[str] = Query(default=None),
    db: Session = Depends(get_db)
):
    owner = (x_user_email or username or "").strip().lower() or None
    documents = get_documents(db, limit=limit, offset=offset, owner_email=owner)
    return [
        {
            "id": document.id,
            "file_name": document.file_name,
            "file_path": document.file_path,
            "document_type": document.document_type,
            "status": document.status,
            "final_summary": document.final_summary,
            "uploaded_at": document.uploaded_at
        }
        for document in documents
    ]

@app.get("/documents/{document_id}")
def read_single_document(document_id: int, db: Session = Depends(get_db)):
    doc = get_document_by_id(db, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return {
        "id": doc.id,
        "file_name": doc.file_name,
        "document_type": doc.document_type,
        "status": doc.status,
        "final_summary": doc.final_summary,
        "file_path": doc.file_path,
        "uploaded_at": doc.uploaded_at
    }

@app.delete("/documents/{document_id}")
def remove_document(
    document_id: int,
    x_user_email: Optional[str] = Header(default=None),
    username: Optional[str] = Query(default=None),
    db: Session = Depends(get_db)
):
    doc = get_document_by_id(db, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    owner = (x_user_email or username or "").strip().lower()
    if owner and doc.owner_email and doc.owner_email != owner:
        raise HTTPException(status_code=403, detail="You can only delete your own documents.")

    # Clean up file on disk if it exists
    if doc.file_path and os.path.exists(doc.file_path):
        try:
            os.remove(doc.file_path)
        except Exception:
            pass

    deleted = delete_document(db, document_id)
    return {"message": "Document and all associated records deleted", "success": deleted}

# ----------------------------------------------
# Get Clauses with Filtering & Pagination
# ----------------------------------------------

@app.get("/clauses")
def read_clauses(
    document_id: Optional[int] = None,
    analysis_run_id: Optional[int] = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db)
):
    clauses = get_clauses(db, document_id=document_id, analysis_run_id=analysis_run_id, limit=limit, offset=offset)
    return [
        {
            "id": clause.id,
            "document_id": clause.document_id,
            "analysis_run_id": clause.analysis_run_id,
            "clause_type": clause.clause_type,
            "clause_text": clause.clause_text
        }
        for clause in clauses
    ]

# ----------------------------------------------
# Get Risk Flags with Filtering & Pagination
# ----------------------------------------------

@app.get("/risk-flags")
def read_risk_flags(
    document_id: Optional[int] = None,
    analysis_run_id: Optional[int] = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db)
):
    risk_flags = get_risk_flags(db, document_id=document_id, analysis_run_id=analysis_run_id, limit=limit, offset=offset)
    return [
        {
            "id": risk.id,
            "document_id": risk.document_id,
            "analysis_run_id": risk.analysis_run_id,
            "severity": risk.severity,
            "risk_type": risk.risk_type,
            "affected_clause": risk.affected_clause,
            "rationale": risk.rationale,
            "source_location": risk.source_location,
            "recommended_action": risk.recommended_action,
            "confidence": risk.confidence
        }
        for risk in risk_flags
    ]

# ----------------------------------------------
# Get Review Decisions with Filtering & Pagination
# ----------------------------------------------

@app.get("/review-decisions")
def read_review_decisions(
    document_id: Optional[int] = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db)
):
    review_decisions = get_review_decisions(db, document_id=document_id, limit=limit, offset=offset)
    return [
        {
            "id": review.id,
            "document_id": review.document_id,
            "analysis_run_id": review.analysis_run_id,
            "decision": review.decision,
            "reviewed_at": review.reviewed_at
        }
        for review in review_decisions
    ]

# ----------------------------------------------
# Update Document Status
# ----------------------------------------------

@app.put("/documents/{document_id}/status")
def change_document_status(
    document_id: int,
    status: str,
    db: Session = Depends(get_db)
):
    document = update_document(
        db = db,
        document_id = document_id,
        status = status
    )

    if document is None:
        return {"message": "Document not found"}

    return {
        "id": document.id,
        "file_name": document.file_name,
        "status": document.status
    }

# ----------------------------------------------
# Helper: Save Clauses (Batch optimized)
# ----------------------------------------------

def save_clauses(
    db: Session,
    document_id: int,
    analysis_run_id: int,
    clauses: list
):
    if not clauses:
        return
    create_clauses_batch(
        db = db,
        document_id = document_id,
        analysis_run_id = analysis_run_id,
        clauses = clauses
    )

# ----------------------------------------------
# Helper: Save Risk Flags (Batch optimized)
# ----------------------------------------------

def save_risk_flags(
    db: Session,
    document_id: int,
    analysis_run_id: int,
    risk_flags: list
):
    if not risk_flags:
        return
    create_risk_flags_batch(
        db = db,
        document_id = document_id,
        analysis_run_id = analysis_run_id,
        risk_flags = risk_flags
    )

# ----------------------------------------------
# Run Legal Document Analysis (Non-blocking async)
# ----------------------------------------------

@app.post("/run-analysis")
async def run_analysis(
    request: GraphRequest,
    db: Session = Depends(get_db)
):
    # Create a new analysis run for this document
    analysis_run_id = get_next_analysis_run_id(
        db,
        request.document_id
    )

    initial_state = {
        "document_path": request.document_path,
        "user_query": request.user_query,
        "analysis_run_id": analysis_run_id,
        "thread_id": request.thread_id
    }

    config = {
        "configurable": {
            "thread_id": request.thread_id
        }
    }

    # Update document status
    update_document(
        db = db,
        document_id = request.document_id,
        status = "analyzing"
    )

    # Save audit instruction into unlimited user memory & auto-learn any rules
    if request.user_query and request.user_query.strip():
        extract_and_learn_from_prompt(
            user_prompt=request.user_query,
            db=db,
            username=request.username or "anonymous"
        )
        create_prompt_memory(
            db=db,
            user_prompt=request.user_query,
            ai_response=f"Audit started for document_id={request.document_id}",
            username=request.username or "anonymous",
            session_id=request.thread_id,
            document_id=request.document_id,
            interaction_type="audit"
        )

    # Run LangGraph synchronously in a thread pool to avoid blocking FastAPI
    result = await asyncio.to_thread(
        graph.invoke,
        initial_state,
        config = config
    )

    # --------------------------------------------------
    # Detect LangGraph interrupt
    # --------------------------------------------------

    if "__interrupt__" in result:
        interrupt_payload = result["__interrupt__"][0].value

        save_clauses(
            db = db,
            document_id = request.document_id,
            analysis_run_id = analysis_run_id,
            clauses = result.get("clauses", [])
        )

        save_risk_flags(
            db = db,
            document_id = request.document_id,
            analysis_run_id = analysis_run_id,
            risk_flags = result.get("risk_flags", [])
        )

        update_document(
            db = db,
            document_id = request.document_id,
            status = "awaiting_human_review",
            document_type = result.get("document_type")
        )

        return {
            "document_id": request.document_id,
            "thread_id": request.thread_id,
            "analysis_run_id": analysis_run_id,
            "document_type": result.get("document_type"),
        "jurisdiction": result.get("jurisdiction"),
            "jurisdiction": result.get("jurisdiction"),
            "document_vector_store_path": result.get("document_vector_store_path"),
            "clauses": result.get("clauses"),
            "risk_flags": result.get("risk_flags"),
            "human_review_status": "pending",
            "human_review_request": interrupt_payload,
            "final_summary": None
        }

    # --------------------------------------------------
    # Handle Early Exit Outcomes
    # --------------------------------------------------

    if result.get("query_allowed") is False:
        update_document(
            db = db,
            document_id = request.document_id,
            status = "rejected"
        )
        return {
            "document_id": request.document_id,
            "thread_id": request.thread_id,
            "analysis_run_id": analysis_run_id,
            "status": "rejected",
            "message": result.get(
                "query_guardrail_message",
                "The request is outside the supported scope."
            ),
            "document_type": None,
            "clauses": [],
            "risk_flags": [],
            "human_review_status": None,
            "human_review_request": None,
            "final_summary": None
        }

    if result.get("parsing_error") is True:
        update_document(
            db = db,
            document_id = request.document_id,
            status = "failed"
        )
        return {
            "document_id": request.document_id,
            "thread_id": request.thread_id,
            "analysis_run_id": analysis_run_id,
            "status": "failed",
            "message": result.get(
                "parsing_error_message",
                "The document could not be processed."
            ),
            "document_type": None,
            "clauses": [],
            "risk_flags": [],
            "human_review_status": None,
            "human_review_request": None,
            "final_summary": None
        }

    if result.get("is_sufficient") is False:
        update_document(
            db = db,
            document_id = request.document_id,
            status = "insufficient_information"
        )
        return {
            "document_id": request.document_id,
            "thread_id": request.thread_id,
            "analysis_run_id": analysis_run_id,
            "status": "insufficient_information",
            "message": "The document does not contain enough information for the requested review.",
            "missing_information": result.get("missing_information", []),
            "reasoning": result.get("reasoning", ""),
            "document_type": None,
            "clauses": result.get("clauses", []),
            "risk_flags": [],
            "human_review_status": None,
            "human_review_request": None,
            "final_summary": None
        }

    # --------------------------------------------------
    # Normal completion
    # --------------------------------------------------

    save_clauses(
        db = db,
        document_id = request.document_id,
        analysis_run_id = analysis_run_id,
        clauses = result.get("clauses", [])
    )

    save_risk_flags(
        db = db,
        document_id = request.document_id,
        analysis_run_id = analysis_run_id,
        risk_flags = result.get("risk_flags", [])
    )

    update_document(
        db = db,
        document_id = request.document_id,
        status = "completed",
        document_type = result.get("document_type"),
        final_summary = result.get("final_summary")
    )

    return {
        "document_id": request.document_id,
        "thread_id": request.thread_id,
        "analysis_run_id": analysis_run_id,
        "status": "completed",
        "document_type": result.get("document_type"),
        "jurisdiction": result.get("jurisdiction"),
        "document_vector_store_path": result.get("document_vector_store_path"),
        "clauses": result.get("clauses"),
        "risk_flags": result.get("risk_flags"),
        "human_review_status": result.get("human_review_status"),
        "human_review_request": None,
        "final_summary": result.get("final_summary")
    }

# ----------------------------------------------
# Human Review
# ----------------------------------------------

@app.post("/documents/{document_id}/review")
async def submit_review(
    document_id: int,
    request: ReviewRequest,
    db: Session = Depends(get_db)
):
    config = {
        "configurable": {
            "thread_id": request.thread_id
        }
    }

    current_state = graph.get_state(config).values
    current_run_id = current_state.get("analysis_run_id")

    if current_run_id is None:
        current_run_id = get_next_analysis_run_id(
            db,
            document_id
        )

    create_review_decision(
        db = db,
        document_id = document_id,
        analysis_run_id = current_run_id,
        decision = request.decision
    )

    new_run_id = current_run_id

    if request.decision in ["re-analyze", "wrong_classification"]:
        new_run_id = get_next_analysis_run_id(db, document_id)
        graph.update_state(config, {"analysis_run_id": new_run_id})
        analysis_progress[request.thread_id] = "starting"

    # Resume graph execution asynchronously
    result = await asyncio.to_thread(
        graph.invoke,
        Command(resume = request.decision),
        config = config
    )

    if "__interrupt__" in result:
        interrupt_payload = result["__interrupt__"][0].value

        save_clauses(
            db = db,
            document_id = document_id,
            analysis_run_id = new_run_id,
            clauses = result.get("clauses", [])
        )

        save_risk_flags(
            db = db,
            document_id = document_id,
            analysis_run_id = new_run_id,
            risk_flags = result.get("risk_flags", [])
        )

        update_document(
            db = db,
            document_id = document_id,
            status = "awaiting_human_review",
            document_type = result.get("document_type")
        )

        return {
            "document_id": document_id,
            "thread_id": request.thread_id,
            "analysis_run_id": new_run_id,
            "decision": request.decision,
            "document_type": result.get("document_type"),
        "jurisdiction": result.get("jurisdiction"),
            "jurisdiction": result.get("jurisdiction"),
            "document_vector_store_path": result.get("document_vector_store_path"),
            "clauses": result.get("clauses"),
            "risk_flags": result.get("risk_flags"),
            "human_review_status": "pending",
            "human_review_request": interrupt_payload,
            "final_summary": None
        }

    if request.decision == "escalate":
        update_document(
            db = db,
            document_id = document_id,
            status = "escalated",
            document_type = result.get("document_type")
        )
        return {
            "document_id": document_id,
            "thread_id": request.thread_id,
            "analysis_run_id": new_run_id,
            "decision": request.decision,
            "status": "escalated",
            "document_type": result.get("document_type"),
        "jurisdiction": result.get("jurisdiction"),
            "jurisdiction": result.get("jurisdiction"),
            "clauses": result.get("clauses"),
            "risk_flags": result.get("risk_flags"),
            "human_review_status": "escalated",
            "human_review_request": None,
            "final_summary": None
        }

    # Decision: approve
    update_document(
        db = db,
        document_id = document_id,
        status = "approved",
        document_type = result.get("document_type"),
        final_summary = result.get("final_summary")
    )

    return {
        "document_id": document_id,
        "thread_id": request.thread_id,
        "analysis_run_id": new_run_id,
        "decision": request.decision,
        "status": "approved",
        "document_type": result.get("document_type"),
        "jurisdiction": result.get("jurisdiction"),
        "document_vector_store_path": result.get("document_vector_store_path"),
        "clauses": result.get("clauses"),
        "risk_flags": result.get("risk_flags"),
        "human_review_status": "approved",
        "human_review_request": None,
        "final_summary": result.get("final_summary")
    }


# ----------------------------------------------
# Unlimited User Memory & Self-Learning Endpoints
# ----------------------------------------------

@app.post("/memory/feedback")
def submit_memory_feedback(request: MemoryFeedbackRequest, db: Session = Depends(get_db)):
    """Record user feedback (👍/👎) and learn from user corrections."""
    updated = update_prompt_feedback(
        db=db,
        memory_id=request.memory_id,
        feedback_rating=request.feedback_rating,
        user_correction=request.user_correction
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Memory record not found")

    learned_rule = None
    if request.user_correction and request.user_correction.strip():
        topic = _infer_topic(updated.user_prompt + " " + request.user_correction)
        pattern = create_or_update_learned_pattern(
            db=db,
            topic=topic,
            learned_instruction=request.user_correction.strip(),
            pattern_type="risk_correction",
            username=request.username or updated.username,
            source_prompt=updated.user_prompt,
            confidence_score=95
        )
        save_memory_embedding(
            text=f"User Correction ({topic}): For '{updated.user_prompt[:200]}', apply rule: {request.user_correction.strip()}",
            username=request.username or updated.username,
            memory_type="user_correction",
            topic=topic,
            memory_id=pattern.id
        )
        learned_rule = pattern.learned_instruction

    return {
        "status": "saved",
        "memory_id": updated.id,
        "feedback_rating": updated.feedback_rating,
        "learned_rule": learned_rule
    }


@app.post("/memory/teach")
def teach_ai_rule(request: TeachRuleRequest, db: Session = Depends(get_db)):
    """Explicitly teach the AI a persistent rule or preference."""
    if not request.learned_instruction.strip():
        raise HTTPException(status_code=400, detail="Instruction cannot be empty.")

    topic = request.topic or _infer_topic(request.learned_instruction)
    pattern = create_or_update_learned_pattern(
        db=db,
        topic=topic,
        learned_instruction=request.learned_instruction.strip(),
        pattern_type=request.pattern_type or "preference",
        username=request.username or "global",
        source_prompt="Manual user instruction",
        confidence_score=95
    )
    save_memory_embedding(
        text=f"Learned Rule ({topic}): {pattern.learned_instruction}",
        username=pattern.username,
        memory_type="learned_rule",
        topic=topic,
        memory_id=pattern.id
    )
    return {
        "id": pattern.id,
        "topic": pattern.topic,
        "learned_instruction": pattern.learned_instruction,
        "pattern_type": pattern.pattern_type,
        "confidence_score": pattern.confidence_score
    }


@app.get("/memory/history")
def read_memory_history(
    username: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db)
):
    """Retrieve unlimited paginated user prompt & interaction history."""
    total = count_prompt_memories(db, username=username)
    items = get_prompt_memories(db, username=username, search_query=search, limit=limit, offset=offset)
    return {
        "total_stored": total,
        "items": [
            {
                "id": m.id,
                "username": m.username,
                "interaction_type": m.interaction_type,
                "user_prompt": m.user_prompt,
                "ai_response": m.ai_response,
                "feedback_rating": m.feedback_rating,
                "user_correction": m.user_correction,
                "created_at": m.created_at
            }
            for m in items
        ]
    }


@app.get("/memory/learned")
def read_learned_patterns(
    username: Optional[str] = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db)
):
    """Retrieve all rules and preferences learned from user prompts and feedback."""
    patterns = get_learned_patterns(db, username=username, limit=limit, offset=offset)
    return [
        {
            "id": p.id,
            "username": p.username,
            "pattern_type": p.pattern_type,
            "topic": p.topic,
            "learned_instruction": p.learned_instruction,
            "confidence_score": p.confidence_score,
            "usage_count": p.usage_count,
            "created_at": p.created_at
        }
        for p in patterns
    ]


@app.delete("/memory/learned/{pattern_id}")
def remove_learned_pattern(pattern_id: int, db: Session = Depends(get_db)):
    """Delete a specific learned rule."""
    deleted = delete_learned_pattern(db, pattern_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Learned pattern not found")
    return {"deleted": True, "id": pattern_id}


# ----------------------------------------------
# Authentication & Google (Gmail) OAuth Endpoints
# ----------------------------------------------

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


@app.post("/auth/signup")
def signup_user(request: SignUpRequest, db: Session = Depends(get_db)):
    """Register a new user with Email/Gmail and Password."""
    ensure_default_admin(db)
    email = request.email.strip().lower()
    if not EMAIL_REGEX.match(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address (e.g. name@gmail.com).")
    if len(request.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long.")
    if not request.full_name.strip():
        raise HTTPException(status_code=400, detail="Full name is required.")

    if get_user_by_email(db, email):
        raise HTTPException(status_code=409, detail="An account with this email already exists. Please sign in.")

    configured_admin = os.getenv("ADMIN_EMAIL", "").strip().lower()
    role = "admin" if (configured_admin and email == configured_admin) else "user"

    user = create_user(
        db=db,
        email=email,
        full_name=request.full_name.strip(),
        password=request.password,
        auth_provider="email",
        role=role
    )
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "auth_provider": user.auth_provider
    }


@app.post("/auth/login")
def login_user(request: LoginRequest, db: Session = Depends(get_db)):
    """Authenticate an existing user with Email/Gmail and Password."""
    ensure_default_admin(db)
    identifier = request.email.strip().lower()
    if not EMAIL_REGEX.match(identifier):
        raise HTTPException(status_code=400, detail="Please enter a valid email address (e.g. name@gmail.com).")

    user = authenticate_user(db, identifier, request.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email/password or account disabled.")

    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "auth_provider": user.auth_provider
    }


@app.get("/auth/google/url")
def get_google_oauth_url(redirect_uri: Optional[str] = None):
    """Return Google OAuth2 authorization URL if GOOGLE_CLIENT_ID is configured."""
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        return {"configured": False, "auth_url": None}

    effective_redirect = redirect_uri or os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000")
    params = urlencode({
        "client_id": client_id,
        "redirect_uri": effective_redirect,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "prompt": "select_account"
    })
    return {
        "configured": True,
        "auth_url": f"https://accounts.google.com/o/oauth2/v2/auth?{params}"
    }


@app.post("/auth/google/callback")
def google_oauth_callback(request: GoogleCallbackRequest, db: Session = Depends(get_db)):
    """Exchange Google OAuth code for Gmail profile and sign in/up the user."""
    ensure_default_admin(db)
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    effective_redirect = request.redirect_uri or os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000")

    if not client_id or not client_secret:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured on the server.")

    token_res = http_requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": request.code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": effective_redirect,
            "grant_type": "authorization_code"
        },
        timeout=15
    )
    if token_res.status_code != 200:
        raise HTTPException(status_code=401, detail="Failed to verify Google OAuth code.")

    access_token = token_res.json().get("access_token")
    info_res = http_requests.get(
        "https://www.googleapis.com/oauth2/v2/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15
    )
    if info_res.status_code != 200:
        raise HTTPException(status_code=401, detail="Failed to fetch Google user profile.")

    profile = info_res.json()
    email = (profile.get("email") or "").strip().lower()
    full_name = (profile.get("name") or email.split("@")[0]).strip()
    if not email:
        raise HTTPException(status_code=400, detail="Google account did not return an email address.")

    user = get_user_by_email(db, email)
    if not user:
        user = create_user(
            db=db,
            email=email,
            full_name=full_name,
            password=None,
            auth_provider="google",
            role="user"
        )
    elif not user.is_active:
        raise HTTPException(status_code=403, detail="This account has been deactivated by an administrator.")

    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "auth_provider": user.auth_provider
    }


@app.get("/auth/users")
def list_users(limit: int = Query(default=100, ge=1, le=500), offset: int = Query(default=0, ge=0), db: Session = Depends(get_db)):
    """List all registered users for the admin panel."""
    ensure_default_admin(db)
    users = get_all_users(db, limit=limit, offset=offset)
    return [
        {
            "id": u.id,
            "email": u.email,
            "full_name": u.full_name,
            "auth_provider": u.auth_provider,
            "role": u.role,
            "is_active": bool(u.is_active),
            "created_at": u.created_at
        }
        for u in users
    ]


@app.patch("/auth/users/{user_id}/status")
def update_user_status(user_id: int, request: UserStatusRequest, db: Session = Depends(get_db)):
    """Activate or deactivate a user account."""
    user = set_user_active_status(db, user_id, request.is_active)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {"id": user.id, "email": user.email, "is_active": bool(user.is_active)}
