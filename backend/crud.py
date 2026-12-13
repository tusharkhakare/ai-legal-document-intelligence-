import hashlib
import hmac
import os
from typing import List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models import Clause, Document, LearnedPattern, ReviewDecision, RiskFlag, User, UserPromptMemory

# ----------------------------------------------
# Document CRUD
# ----------------------------------------------

def create_document(db: Session, file_name: str, file_path: str = None, owner_email: str = "anonymous") -> Document:
    """Create a new document record scoped to owner_email."""
    normalized_owner = (owner_email or "anonymous").strip().lower()
    document = Document(
        file_name = file_name,
        file_path = file_path,
        owner_email = normalized_owner
    )

    db.add(document)
    db.commit()
    db.refresh(document)

    return document

def get_documents(db: Session, limit: int = 50, offset: int = 0, owner_email: Optional[str] = None) -> List[Document]:
    """Get uploaded documents, filtered by owner_email when provided."""
    query = db.query(Document)
    if owner_email:
        query = query.filter(Document.owner_email == owner_email.strip().lower())
    return query.order_by(Document.id.desc()).offset(offset).limit(limit).all()

def get_document_by_id(db: Session, document_id: int) -> Optional[Document]:
    """Get a single document by its primary key ID."""
    return db.query(Document).filter(Document.id == document_id).first()

def update_document(
    db: Session,
    document_id: int,
    status: str = None,
    document_type: str = None,
    final_summary: str = None,
    file_path: str = None
) -> Optional[Document]:
    """Update a document's fields."""
    document = db.query(Document).filter(
        Document.id == document_id
    ).first()

    if document:
        if status is not None:
            document.status = status

        if document_type is not None:
            document.document_type = document_type

        if final_summary is not None:
            document.final_summary = final_summary

        if file_path is not None:
            document.file_path = file_path

        db.commit()
        db.refresh(document)

    return document

def delete_document(db: Session, document_id: int) -> bool:
    """Delete a document and all associated clauses/risks/reviews (via cascade)."""
    document = db.query(Document).filter(Document.id == document_id).first()
    if document:
        db.delete(document)
        db.commit()
        return True
    return False

# ----------------------------------------------
# Analysis Run ID Helper
# ----------------------------------------------

def get_next_analysis_run_id(db: Session, document_id: int) -> int:
    """Find next sequential analysis run ID for a document."""
    max_clause = db.query(
        func.max(Clause.analysis_run_id)
    ).filter(Clause.document_id == document_id).scalar()

    max_risk = db.query(
        func.max(RiskFlag.analysis_run_id)
    ).filter(RiskFlag.document_id == document_id).scalar()

    max_review = db.query(
        func.max(ReviewDecision.analysis_run_id)
    ).filter(ReviewDecision.document_id == document_id).scalar()

    existing = [v for v in [max_clause, max_risk, max_review] if v is not None]

    if not existing:
        return 1

    return max(existing) + 1

# ----------------------------------------------
# Clause CRUD
# ----------------------------------------------

def create_clause(
    db: Session,
    document_id: int,
    analysis_run_id: int,
    clause_type: str,
    clause_text: str
) -> Clause:
    """Create a single clause record."""
    clause = Clause(
        document_id = document_id,
        analysis_run_id = analysis_run_id,
        clause_type = clause_type,
        clause_text = clause_text
    )

    db.add(clause)
    db.commit()
    db.refresh(clause)

    return clause

def create_clauses_batch(
    db: Session,
    document_id: int,
    analysis_run_id: int,
    clauses: list
) -> List[Clause]:
    """Batch-insert multiple extracted clauses in a single database transaction."""
    clause_objects = []
    for c in clauses:
        c_type = getattr(c, "clause_name", None) or (c.get("clause_name") if isinstance(c, dict) else str(c))
        c_text = getattr(c, "clause_text", None) or (c.get("clause_text") if isinstance(c, dict) else "")

        clause_obj = Clause(
            document_id = document_id,
            analysis_run_id = analysis_run_id,
            clause_type = c_type,
            clause_text = c_text
        )
        clause_objects.append(clause_obj)

    if clause_objects:
        db.add_all(clause_objects)
        db.commit()

    return clause_objects

def get_clauses(
    db: Session,
    document_id: Optional[int] = None,
    analysis_run_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0
) -> List[Clause]:
    """Retrieve clauses with optional document and run filtering and pagination."""
    query = db.query(Clause)
    if document_id is not None:
        query = query.filter(Clause.document_id == document_id)
    if analysis_run_id is not None:
        query = query.filter(Clause.analysis_run_id == analysis_run_id)
    return query.offset(offset).limit(limit).all()

# ----------------------------------------------
# RiskFlag CRUD
# ----------------------------------------------

def create_risk_flag(
    db: Session,
    document_id: int,
    analysis_run_id: int,
    severity: str,
    risk_type: str,
    affected_clause: str,
    rationale: str,
    source_location: str,
    recommended_action: str,
    confidence: int
) -> RiskFlag:
    """Create a single risk flag record."""
    risk_flag = RiskFlag(
        document_id = document_id,
        analysis_run_id = analysis_run_id,
        severity = severity,
        risk_type = risk_type,
        affected_clause = affected_clause,
        rationale = rationale,
        source_location = source_location,
        recommended_action = recommended_action,
        confidence = confidence
    )

    db.add(risk_flag)
    db.commit()
    db.refresh(risk_flag)

    return risk_flag

def create_risk_flags_batch(
    db: Session,
    document_id: int,
    analysis_run_id: int,
    risk_flags: list
) -> List[RiskFlag]:
    """Batch-insert multiple risk flags in a single transaction."""
    risk_objects = []
    for r in risk_flags:
        if isinstance(r, dict):
            severity = r.get("severity")
            risk_type = r.get("risk_type")
            affected_clause = r.get("affected_clause")
            rationale = r.get("rationale")
            source_location = r.get("source_location")
            recommended_action = r.get("recommended_action")
            confidence = r.get("confidence")
        else:
            severity = getattr(r, "severity", None)
            risk_type = getattr(r, "risk_type", None)
            affected_clause = getattr(r, "affected_clause", None)
            rationale = getattr(r, "rationale", None)
            source_location = getattr(r, "source_location", None)
            recommended_action = getattr(r, "recommended_action", None)
            confidence = getattr(r, "confidence", None)

        risk_obj = RiskFlag(
            document_id = document_id,
            analysis_run_id = analysis_run_id,
            severity = severity,
            risk_type = risk_type,
            affected_clause = affected_clause,
            rationale = rationale,
            source_location = source_location,
            recommended_action = recommended_action,
            confidence = confidence
        )
        risk_objects.append(risk_obj)

    if risk_objects:
        db.add_all(risk_objects)
        db.commit()

    return risk_objects

def get_risk_flags(
    db: Session,
    document_id: Optional[int] = None,
    analysis_run_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0
) -> List[RiskFlag]:
    """Retrieve risk flags with optional filtering and pagination."""
    query = db.query(RiskFlag)
    if document_id is not None:
        query = query.filter(RiskFlag.document_id == document_id)
    if analysis_run_id is not None:
        query = query.filter(RiskFlag.analysis_run_id == analysis_run_id)
    return query.offset(offset).limit(limit).all()

# ----------------------------------------------
# ReviewDecision CRUD
# ----------------------------------------------

def create_review_decision(
    db: Session,
    document_id: int,
    analysis_run_id: int,
    decision: str
) -> ReviewDecision:
    """Create a single review decision record."""
    review_decision = ReviewDecision(
        document_id = document_id,
        analysis_run_id = analysis_run_id,
        decision = decision
    )

    db.add(review_decision)
    db.commit()
    db.refresh(review_decision)

    return review_decision

def get_review_decisions(
    db: Session,
    document_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0
) -> List[ReviewDecision]:
    """Retrieve review decisions with optional filtering."""
    query = db.query(ReviewDecision)
    if document_id is not None:
        query = query.filter(ReviewDecision.document_id == document_id)
    return query.order_by(ReviewDecision.id.desc()).offset(offset).limit(limit).all()

# ----------------------------------------------
# UserPromptMemory CRUD (Unlimited User Data)
# ----------------------------------------------

def create_prompt_memory(
    db: Session,
    user_prompt: str,
    ai_response: str,
    username: str = "anonymous",
    session_id: Optional[str] = None,
    document_id: Optional[int] = None,
    interaction_type: str = "qa"
) -> UserPromptMemory:
    """Persist a user prompt and AI response without artificial storage limits."""
    record = UserPromptMemory(
        username=username or "anonymous",
        session_id=session_id,
        document_id=document_id,
        interaction_type=interaction_type,
        user_prompt=user_prompt,
        ai_response=ai_response
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record

def get_prompt_memories(
    db: Session,
    username: Optional[str] = None,
    search_query: Optional[str] = None,
    limit: int = 100,
    offset: int = 0
) -> List[UserPromptMemory]:
    """Retrieve paginated user prompt memories, optionally filtered by user or search term."""
    query = db.query(UserPromptMemory)
    if username:
        query = query.filter(UserPromptMemory.username == username)
    if search_query:
        like_term = f"%{search_query}%"
        query = query.filter(
            (UserPromptMemory.user_prompt.ilike(like_term)) |
            (UserPromptMemory.ai_response.ilike(like_term))
        )
    return query.order_by(UserPromptMemory.id.desc()).offset(offset).limit(limit).all()

def count_prompt_memories(db: Session, username: Optional[str] = None) -> int:
    """Return total stored user interactions."""
    query = db.query(func.count(UserPromptMemory.id))
    if username:
        query = query.filter(UserPromptMemory.username == username)
    return query.scalar() or 0

def update_prompt_feedback(
    db: Session,
    memory_id: int,
    feedback_rating: int,
    user_correction: Optional[str] = None
) -> Optional[UserPromptMemory]:
    """Update user feedback rating and optional correction on a stored prompt memory."""
    record = db.query(UserPromptMemory).filter(UserPromptMemory.id == memory_id).first()
    if record:
        record.feedback_rating = feedback_rating
        if user_correction is not None:
            record.user_correction = user_correction
        db.commit()
        db.refresh(record)
    return record

# ----------------------------------------------
# LearnedPattern CRUD (Self-Learning Rules)
# ----------------------------------------------

def create_or_update_learned_pattern(
    db: Session,
    topic: str,
    learned_instruction: str,
    pattern_type: str = "preference",
    username: str = "global",
    source_prompt: Optional[str] = None,
    confidence_score: int = 85
) -> LearnedPattern:
    """Create a new learned rule or reinforce an existing matching rule."""
    existing = db.query(LearnedPattern).filter(
        LearnedPattern.learned_instruction == learned_instruction,
        LearnedPattern.username == (username or "global")
    ).first()
    if existing:
        existing.usage_count += 1
        existing.confidence_score = min(100, existing.confidence_score + 5)
        db.commit()
        db.refresh(existing)
        return existing

    pattern = LearnedPattern(
        username=username or "global",
        pattern_type=pattern_type,
        topic=topic,
        learned_instruction=learned_instruction,
        source_prompt=source_prompt,
        confidence_score=confidence_score,
        usage_count=1
    )
    db.add(pattern)
    db.commit()
    db.refresh(pattern)
    return pattern

def get_learned_patterns(
    db: Session,
    username: Optional[str] = None,
    limit: int = 100,
    offset: int = 0
) -> List[LearnedPattern]:
    """Retrieve learned patterns ordered by confidence and usage."""
    query = db.query(LearnedPattern)
    if username:
        query = query.filter(
            (LearnedPattern.username == username) | (LearnedPattern.username == "global")
        )
    return query.order_by(
        LearnedPattern.confidence_score.desc(),
        LearnedPattern.usage_count.desc(),
        LearnedPattern.id.desc()
    ).offset(offset).limit(limit).all()

def delete_learned_pattern(db: Session, pattern_id: int) -> bool:
    """Delete a learned pattern by ID."""
    pattern = db.query(LearnedPattern).filter(LearnedPattern.id == pattern_id).first()
    if pattern:
        db.delete(pattern)
        db.commit()
        return True
    return False


# ----------------------------------------------
# User Authentication & Management CRUD
# ----------------------------------------------

def hash_password(password: str) -> str:
    """Hash a password with a random 16-byte salt using PBKDF2-HMAC-SHA256."""
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return f"{salt.hex()}:{dk.hex()}"


def verify_password(password: str, stored_hash: Optional[str]) -> bool:
    """Verify a plaintext password against a stored salt:hash string."""
    if not stored_hash or ":" not in stored_hash:
        return False
    try:
        salt_hex, hash_hex = stored_hash.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000).hex()
        return hmac.compare_digest(expected, hash_hex)
    except Exception:
        return False


def get_user_by_email(db: Session, email: str) -> Optional[User]:
    """Fetch a user by normalized lowercase email."""
    return db.query(User).filter(User.email == email.strip().lower()).first()


def create_user(
    db: Session,
    email: str,
    full_name: str,
    password: Optional[str] = None,
    auth_provider: str = "email",
    role: str = "user"
) -> User:
    """Create a new user account."""
    user = User(
        email=email.strip().lower(),
        full_name=full_name.strip(),
        password_hash=hash_password(password) if password else None,
        auth_provider=auth_provider,
        role=role,
        is_active=1
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def authenticate_user(db: Session, email: str, password: str) -> Optional[User]:
    """Authenticate an email/password user if active and password matches."""
    user = get_user_by_email(db, email)
    if not user or not user.is_active:
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


def get_all_users(db: Session, limit: int = 100, offset: int = 0) -> List[User]:
    """Return registered users for admin management."""
    return db.query(User).order_by(User.id.desc()).offset(offset).limit(limit).all()


def set_user_active_status(db: Session, user_id: int, is_active: bool) -> Optional[User]:
    """Enable or disable a user account."""
    user = db.query(User).filter(User.id == user_id).first()
    if user:
        user.is_active = 1 if is_active else 0
        db.commit()
        db.refresh(user)
    return user


def ensure_default_admin(db: Session) -> None:
    """Create an admin account only if both ADMIN_EMAIL and ADMIN_PASSWORD are explicitly configured."""
    admin_email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    if not admin_email or not admin_password:
        return
    existing = get_user_by_email(db, admin_email)
    if not existing:
        create_user(
            db=db,
            email=admin_email,
            full_name="Enterprise Admin",
            password=admin_password,
            auth_provider="email",
            role="admin"
        )
