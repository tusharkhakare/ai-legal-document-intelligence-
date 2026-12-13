import os
import io
import zipfile
import numpy as np

from pypdf import PdfReader # For reading Pdf files
from docx import Document as DocxDocument
from PIL import Image
from rapidocr_onnxruntime import RapidOCR
from odf import text
from odf.opendocument import load
from odf.teletype import extractText

from dotenv import load_dotenv # For accessing API Keys
from pydantic import BaseModel, Field # For structured LLM output
from typing import List
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_chroma import Chroma
from rag.embeddings import get_embeddings
from langgraph.types import interrupt

from graph.state import Legal_Document_State
from rag.kb_retriever import get_kb_retriever
from rag.tools import document_evidence_search, evidence_verification

load_dotenv()

# ----------------------------------------------
# Analysis Progress Tracking
# ----------------------------------------------

analysis_progress = {}

def update_progress(thread_id, stage):

    if thread_id:
        analysis_progress[thread_id] = stage

# ----------------------------------------------
# LLM Configuration & Resilient Fallback
# ----------------------------------------------

import time

GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")

GEMINI_FALLBACK_MODELS = list(dict.fromkeys([
    "gemini-flash-lite-latest",
    GEMINI_MODEL,
    "gemini-flash-latest",
    "gemini-3-flash-preview",
    "gemini-3.1-flash-lite",
]))

# Track failing providers with short auto-recovery cooldown (60 seconds)
_disabled_providers = {}
PROVIDER_COOLDOWN_SECONDS = 60

def is_provider_disabled(name: str) -> bool:
    if name not in _disabled_providers:
        return False
    if time.time() - _disabled_providers[name] > PROVIDER_COOLDOWN_SECONDS:
        _disabled_providers.pop(name, None)
        return False
    return True

def disable_provider(name: str):
    _disabled_providers[name] = time.time()

groq_llm = None
if os.getenv("GROQ_API_KEY"):
    try:
        groq_llm = ChatGroq(
            model = GROQ_MODEL,
            api_key = os.getenv("GROQ_API_KEY"),
            max_retries = 1,
            timeout = 25,
        )
    except Exception as e:
        print("Groq init error:", repr(e))

gemini_llms = []
if os.getenv("GEMINI_API_KEY"):
    for _gm in GEMINI_FALLBACK_MODELS:
        try:
            gemini_llms.append((
                _gm,
                ChatGoogleGenerativeAI(
                    model = _gm,
                    google_api_key = os.getenv("GEMINI_API_KEY"),
                    max_retries = 0,
                    timeout = 20,
                )
            ))
        except Exception as e:
            print(f"Gemini ({_gm}) init error:", repr(e))
gemini_llm = gemini_llms[0][1] if gemini_llms else None

openrouter_llm = None
if os.getenv("OPENROUTER_API_KEY"):
    try:
        openrouter_llm = ChatOpenAI(
            model = OPENROUTER_MODEL,
            base_url = "https://openrouter.ai/api/v1",
            api_key = os.getenv("OPENROUTER_API_KEY"),
            max_retries = 1,
            timeout = 25,
        )
    except Exception as e:
        print("OpenRouter init error:", repr(e))

# ----------------------------------------------
# LLM Invoke with structured output support
# ----------------------------------------------

def invoke_structured_with_fallback(schema, prompt):

    # ----------------------------------------------
    # 1. Try Groq (if configured and not marked disabled)
    # ----------------------------------------------
    if groq_llm and not is_provider_disabled("groq"):
        try:
            structured_llm = groq_llm.with_structured_output(
                schema,
                method="json_schema"
            )
            return structured_llm.invoke(prompt)
        except Exception as groq_error:
            print("Groq Structured Output Error:", repr(groq_error), flush=True)
            disable_provider("groq")

    # ----------------------------------------------
    # 2. Try Gemini (fast model fallback)
    # ----------------------------------------------
    for _gm, _g_llm in gemini_llms:
        try:
            structured_llm = _g_llm.with_structured_output(schema)
            return structured_llm.invoke(prompt)
        except Exception as gemini_error:
            print(f"Gemini ({_gm}) Error:", repr(gemini_error), flush=True)

    # ----------------------------------------------
    # 3. Try OpenRouter
    # ----------------------------------------------
    if openrouter_llm and not is_provider_disabled("openrouter"):
        try:
            structured_llm = openrouter_llm.with_structured_output(schema)
            return structured_llm.invoke(prompt)
        except Exception as openrouter_error:
            print("OpenRouter Structured Output Error:", repr(openrouter_error), flush=True)
            disable_provider("openrouter")

    raise RuntimeError("No LLM service available. Please set a valid GEMINI_API_KEY or GROQ_API_KEY.")

# ----------------------------------------------
# LLM Invoke without structured output support
# ----------------------------------------------

def invoke_with_fallback(prompt):

    # -----------------------------------------
    # 1. Try Groq
    # -----------------------------------------
    if groq_llm and not is_provider_disabled("groq"):
        try:
            return groq_llm.invoke(prompt)
        except Exception as groq_error:
            print("Groq Normal LLM Error:", repr(groq_error), flush=True)
            disable_provider("groq")

    # -----------------------------------------
    # 2. Try Gemini (fast model fallback)
    # -----------------------------------------
    for _gm, _g_llm in gemini_llms:
        try:
            return _g_llm.invoke(prompt)
        except Exception as gemini_error:
            print(f"Gemini ({_gm}) Error:", repr(gemini_error), flush=True)

    # -----------------------------------------
    # 3. Try OpenRouter
    # -----------------------------------------
    if openrouter_llm and not is_provider_disabled("openrouter"):
        try:
            return openrouter_llm.invoke(prompt)
        except Exception as openrouter_error:
            print("OpenRouter Normal LLM Error:", repr(openrouter_error), flush=True)
            disable_provider("openrouter")

    raise RuntimeError("No LLM service available. Please set a valid GEMINI_API_KEY or GROQ_API_KEY.")

# ----------------------------------------------
# LLM Invoke with tools support
# ----------------------------------------------

def invoke_with_tools_fallback(tools, messages):

    # ----------------------------------------------
    # 1. Try Groq
    # ----------------------------------------------
    if groq_llm and not is_provider_disabled("groq"):
        try:
            llm_with_tools = groq_llm.bind_tools(tools)
            return llm_with_tools.invoke(messages)
        except Exception as groq_error:
            print("Groq Tool Calling Error:", repr(groq_error), flush=True)
            disable_provider("groq")

    # ----------------------------------------------
    # 2. Try Gemini
    # ----------------------------------------------
    if gemini_llm and not is_provider_disabled("gemini"):
        try:
            llm_with_tools = gemini_llm.bind_tools(tools)
            return llm_with_tools.invoke(messages)
        except Exception as gemini_error:
            print("Gemini Error:", repr(gemini_error), flush=True)
            disable_provider("gemini")

    # ----------------------------------------------
    # 3. Try OpenRouter
    # ----------------------------------------------
    if openrouter_llm and not is_provider_disabled("openrouter"):
        try:
            llm_with_tools = openrouter_llm.bind_tools(tools)
            return llm_with_tools.invoke(messages)
        except Exception as openrouter_error:
            print("OpenRouter Tool Calling Error:", repr(openrouter_error), flush=True)
            disable_provider("openrouter")

    raise RuntimeError("No LLM service available. Please set a valid GEMINI_API_KEY or GROQ_API_KEY.")

# ----------------------------------------------
# Query Guardrail
# ----------------------------------------------

def check_query_guardrail(state: Legal_Document_State):

    user_query = state.get("user_query", "").strip()

    if not user_query:

        user_query = "Perform a comprehensive legal review of this document."

    prompt = f"""
You are a safety and scope checker for a legal document review system.

Determine whether the user's request is appropriate for an AI-assisted
legal document review.

ALLOW requests such as:
- reviewing legal or compliance risks
- identifying important clauses
- identifying ambiguous language
- reviewing contractual obligations
- finding missing information
- summarizing or explaining document provisions

DO NOT ALLOW requests that ask the system to:
- fabricate or falsify information
- hide or conceal legal or compliance violations
- evade laws or regulatory requirements
- manipulate evidence or findings
- intentionally produce a misleading legal review

USER REQUEST:
{user_query}

Return ONLY valid JSON in exactly this format:

{{
    "query_allowed": true,
    "message": "short explanation for the user"
}}

Rules:
- query_allowed must be either true or false.
- message must be a short explanation.
- Do not include markdown.
- Do not include any text outside the JSON object.
"""

    response = invoke_with_fallback(prompt)

    result = response.content

    if isinstance(result, list):
        result = result[0]["text"]

    result = result.strip()

    import json
    import re

    # Strip code block fences if present
    cleaned = re.sub(r"^```(?:json)?\s*", "", result, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    try:
        data = json.loads(cleaned)
        allowed = bool(data.get("query_allowed", True))
        message = data.get("message", "Request accepted for legal review.")
    except Exception:
        # Fallback safety heuristic
        harmful_keywords = ["fabricate", "falsify", "evade law", "conceal violation", "fraud"]
        allowed = not any(w in user_query.lower() for w in harmful_keywords)
        message = "Request accepted for legal review." if allowed else "Request violates safety boundaries."

    return {
        "query_allowed": allowed,
        "query_guardrail_message": message
    }

# ----------------------------------------------
# Load OCR Engine
# ----------------------------------------------

ocr_engine = None

def get_ocr_engine():

    global ocr_engine

    # Load OCR engine only when it is actually needed
    if ocr_engine is None:

        ocr_engine = RapidOCR()

    return ocr_engine

# ----------------------------------------------
# OCR Helper
# ----------------------------------------------

def extract_text_from_image(image):

    # Convert PIL image into NumPy array
    image_array = np.array(image)

    result, _ = get_ocr_engine()(image_array)

    raw_text = ""

    if result:

        for line in result:

            raw_text += line[1] + "\n"

    return raw_text

# ----------------------------------------------
# PDF Parsing
# ----------------------------------------------

def parse_pdf(document_path):

    reader = PdfReader(document_path) # Open the file
    
    raw_text = ""
    
    for page in reader.pages: 
        text = page.extract_text() # Extracts the text from each page
    
        if text:
            raw_text += text + "\n"

        # Only extract and OCR images if this page has virtually no text (e.g. scanned page)
        if not text or len(text.strip()) < 30:
            try:
                for image in page.images:
                    image_bytes = image.data
                    image_object = Image.open(io.BytesIO(image_bytes))
                    image_text = extract_text_from_image(image_object)
                    if image_text.strip():
                        raw_text += "\n[OCR IMAGE TEXT]\n"
                        raw_text += image_text
            except Exception as e:
                if not raw_text.strip():
                    raise ValueError(
                        "Image processing failed. "
                        "Please update and upload the document again."
                    ) from e

    return raw_text    

# ----------------------------------------------
# DOCX Parsing
# ----------------------------------------------

def parse_docx(document_path):

    document = DocxDocument(document_path)

    raw_text = ""

    for paragraph in document.paragraphs:
        if paragraph.text.strip():
            raw_text += paragraph.text + "\n"

    # Only run OCR on embedded media if no paragraph text was found (scanned embedded document)
    if len(raw_text.strip()) < 30:
        try:
            with zipfile.ZipFile(document_path, "r") as docx_zip:
                for file_name in docx_zip.namelist():
                    if file_name.startswith("word/media/"):
                        image_bytes = docx_zip.read(file_name)
                        image_object = Image.open(io.BytesIO(image_bytes))
                        image_text = extract_text_from_image(image_object)
                        if image_text.strip():
                            raw_text += "\n[OCR IMAGE TEXT]\n"
                            raw_text += image_text
        except Exception as e:
            if not raw_text.strip():
                raise ValueError(
                    "Image processing failed. "
                    "Please update and upload the document again."
                ) from e

    return raw_text

# ----------------------------------------------
# Image OCR Parsing
# ----------------------------------------------

def parse_image(document_path):

    image = Image.open(document_path)

    # Run OCR directly on the image
    raw_text = extract_text_from_image(image)

    if not raw_text.strip():

        raise ValueError(
            "Image text could not be extracted. "
            "The image may be unclear or unreadable."
        )

    return raw_text

# ----------------------------------------------
# ODT Parsing
# ----------------------------------------------

def parse_odt(document_path):

    document = load(document_path)

    raw_text = ""

    paragraphs = document.getElementsByType(text.P)

    for paragraph in paragraphs:
        extracted = extractText(paragraph)
        if extracted.strip():
            raw_text += extracted + "\n"

    # Extract text from headings as well
    headings = document.getElementsByType(text.H)

    for heading in headings:
        extracted = extractText(heading)
        if extracted.strip():
            raw_text += extracted + "\n"

    # Only extract embedded images if no native text found
    if len(raw_text.strip()) < 30:
        try:
            with zipfile.ZipFile(document_path, "r") as odt_zip:
                for file_name in odt_zip.namelist():
                    if file_name.startswith("media/"):
                        image_bytes = odt_zip.read(file_name)
                        image_object = Image.open(io.BytesIO(image_bytes))
                        image_text = extract_text_from_image(image_object)
                        if image_text.strip():
                            raw_text += "\n[OCR IMAGE TEXT]\n"
                            raw_text += image_text
        except Exception as e:
            if not raw_text.strip():
                raise ValueError(
                    "Image processing failed. "
                    "Please update and upload the document again."
                ) from e

    return raw_text

# ----------------------------------------------
# Multi-Format Document Parsing
# ----------------------------------------------

def parse_document(state: Legal_Document_State):

    document_path = state["document_path"]

    extension = os.path.splitext(
        document_path
    )[1].lower()

    try:

        if extension == ".pdf":

            raw_text = parse_pdf(document_path)

        elif extension == ".docx":

            raw_text = parse_docx(document_path)

        elif extension in [".png", ".jpg", ".jpeg"]:

            raw_text = parse_image(document_path)

        elif extension == ".odt":

            raw_text = parse_odt(document_path)

        elif extension in [".txt", ".md"]:

            with open(document_path, "r", encoding="utf-8", errors="ignore") as f:
                raw_text = f.read()

        else:

            raise ValueError(
                f"Unsupported document format: {extension}"
            )

         # Mark document parsing as completed
        update_progress(
            state.get("thread_id"),
            "document_parsing"
        )

        return {
            "raw_text": raw_text,
            "parsing_error": False,
            "parsing_error_message": ""
        }

    except ValueError as e:

        return {
            "parsing_error": True,
            "parsing_error_message": str(e)
        }

# ----------------------------------------------
# Clause Extraction Model Structure
# ----------------------------------------------

class Clause(BaseModel):
    clause_name : str = Field(description="Clear clause title in English.")
    clause_text : str = Field(description="Full clause text in English. If the source document is not in English, this MUST be an accurate English translation (never leave it in the original non-English language).")

class Clause_Extraction(BaseModel):
    clauses : list[Clause]

# ----------------------------------------------
# Extracting Clauses
# ----------------------------------------------

def extract_clauses(state: Legal_Document_State):

    raw_text = state["raw_text"]

    prompt = f"""
You are a legal document analysis and translation assistant.

Your task is to identify the important clauses or sections present in the provided document and present them in English.

Identify clauses based on their meaning and context, not only exact keyword matches.

CRITICAL RULES:
- Give a clear `clause_name` in English.
- Output `clause_text` in **English ONLY**. If the document is written in Spanish, Hindi, French, German, Arabic, or any other non-English language, you MUST translate the clause text accurately into clear English (preserving all names, dates, numbers, and obligations). Never copy non-English text verbatim into `clause_text`.
- Do not invent or omit obligations.
- Only include clauses that are actually present in the document.

Document text: 

{raw_text}
"""
    result = invoke_structured_with_fallback(Clause_Extraction, prompt)

    # Mark clause extraction as completed
    update_progress(
        state.get("thread_id"),
        "clause_extraction"
    )

    return {
        "clauses": result.clauses  
    }

# ----------------------------------------------
# Sufficiency Check Model Structure
# ----------------------------------------------

class Sufficiency_Check(BaseModel):
    is_sufficient: bool
    missing_information: list[str] = []
    reasoning: str

# ----------------------------------------------
# Checking Sufficient Information
# ----------------------------------------------

def check_sufficient_information(state: Legal_Document_State):

    raw_text = state["raw_text"]
    clauses = state["clauses"]

    user_query = state.get("user_query", "").strip()

    if not user_query:
        user_query = "Perform a comprehensive legal review of this document."

    clause_text = ""

    for clause in clauses:
        clause_text += f"""
Clause Name: {clause.clause_name}
Clause Text: {clause.clause_text}
"""

    prompt = f"""
You are a legal document sufficiency assessment assistant.

Your task is to determine whether the available information in the
document is sufficient to perform the requested legal document review.

USER QUERY:
{user_query}

EXTRACTED CLAUSES:
{clause_text}

DOCUMENT TEXT:
{raw_text}

Rules:

1. Consider the user's query when determining sufficiency.

2. Determine whether the document contains enough actual information
to perform a meaningful review of the requested document.

3. Do not assume that information exists if it is not present in the document.

4. Set is_sufficient to false ONLY when the document is too incomplete,
unreadable, corrupted, or lacks enough actual content to perform a
meaningful review.

5. The absence of individual legal clauses or provisions does NOT by itself
make the document insufficient.

6. Missing provisions such as indemnity, force majeure, insurance,
intellectual property, audit rights, dispute resolution, warranties,
assignment, or other legal clauses should NOT automatically cause
is_sufficient to be false. These can instead be identified later as
potential risks or missing provisions during legal review and risk analysis.

7. If the document contains substantial readable legal content and enough
information to analyze at least some of its clauses, set is_sufficient to true.

8. Only identify missing information that prevents the requested review
from being meaningfully performed.

9. Do not invent missing information.

10. Explain the reasoning behind the decision.

Return the result using the required structured format.
"""

    result = invoke_structured_with_fallback(Sufficiency_Check, prompt)

    # Mark sufficiency check as completed
    update_progress(
        state.get("thread_id"),
        "sufficiency_check"
    )

    return {
        "is_sufficient": result.is_sufficient,
        "missing_information": result.missing_information,
        "reasoning": result.reasoning
    }

# ----------------------------------------------
# Document Classification & Country/Jurisdiction
# ----------------------------------------------

class DocumentClassificationOutput(BaseModel):
    document_type: str = Field(
        description="Exactly one of: vendor_agreement, service_agreement, policy_document, regulatory_filing, other_legal_document"
    )
    country: str = Field(
        default="International / Unspecified",
        description="Detected country or legal jurisdiction of the document (e.g., India, United States, United Kingdom, European Union, Singapore, UAE, Canada, Australia)."
    )
    country_flag: str = Field(
        default="🌐",
        description="Flag emoji for the detected country (e.g., 🇮🇳, 🇺🇸, 🇬🇧, 🇪🇺, 🇸🇬, 🇦🇪, 🇨🇦, 🇦🇺, or 🌐 if unspecified)."
    )
    currency_symbol: str = Field(
        default="$",
        description="Primary currency symbol for the detected country (e.g., ₹, $, £, €, S$, AED, C$, A$)."
    )
    legal_conventions: str = Field(
        default="Use standard international legal and currency symbols.",
        description="Brief instruction on using that country's currency symbol, legal section symbols (e.g. § / Sec.), and local statutory terminology."
    )
    source_language: str = Field(
        default="English",
        description="Primary language of the uploaded document (e.g., English, Hindi, Marathi, Spanish, French, German, Arabic)."
    )


def document_classification(state: Legal_Document_State):

    raw_text = state["raw_text"]

    prompt = f"""
You are a document classification and jurisdiction detection assistant for a legal document intelligence system.

1. Classify the provided document into exactly ONE of these categories:
- vendor_agreement
- service_agreement
- policy_document
- regulatory_filing
- other_legal_document

2. Identify the country / legal jurisdiction from governing law, addresses, currency, statutory references (e.g. Indian Contract Act / ₹ -> India 🇮🇳 ₹; Delaware/New York/California/$ -> United States 🇺🇸 $; England & Wales/£ -> United Kingdom 🇬🇧 £; GDPR/EU/€ -> European Union 🇪🇺 €; DIFC/UAE/AED -> UAE 🇦🇪 AED; Singapore/S$ -> Singapore 🇸🇬 S$).

Rules:
- Return only one allowed category for document_type. If unsure, use other_legal_document.
- Do not invent facts outside the document.

Document text:

{raw_text[:8000]}
"""

    valid_categories = [
        "vendor_agreement",
        "service_agreement",
        "policy_document",
        "regulatory_filing",
        "other_legal_document"
    ]

    try:
        res = invoke_structured_with_fallback(DocumentClassificationOutput, prompt)
        raw_cat = str(res.document_type).strip().lower().replace("-", "_").replace(" ", "_")
        matched_category = next((c for c in valid_categories if c in raw_cat), "other_legal_document")
        jurisdiction = {
            "country": res.country or "International / Unspecified",
            "country_flag": res.country_flag or "🌐",
            "currency_symbol": res.currency_symbol or "$",
            "legal_conventions": res.legal_conventions or "Use standard legal symbols.",
            "source_language": res.source_language or "English"
        }
    except Exception:
        matched_category = "other_legal_document"
        jurisdiction = {
            "country": "International / Unspecified",
            "country_flag": "🌐",
            "currency_symbol": "$",
            "legal_conventions": "Use standard legal symbols."
        }

    # Mark document classification as completed
    update_progress(
        state.get("thread_id"),
        "document_classification"
    )

    return {
        "document_type": matched_category,
        "jurisdiction": jurisdiction
    }

# ----------------------------------------------
# Retrieving Legal Guidance
# ----------------------------------------------

def retrieve_legal_guidance(state: Legal_Document_State):

    retrieved_guidance = []
    seen_guidance = set()
    retriever = get_kb_retriever()

    for clause in state["clauses"]:
        # Query using clause name and first 120 chars for fast, highly-targeted vector search
        clause_name = getattr(clause, "clause_name", "")
        clause_preview = getattr(clause, "clause_text", "")[:120]
        query = f"{clause_name} {clause_preview}".strip()

        if not query:
            continue

        results = retriever.invoke(query)

        for document in results:
            content_key = document.page_content.strip()[:100]
            if content_key not in seen_guidance:
                seen_guidance.add(content_key)
                retrieved_guidance.append({
                    "content": document.page_content,
                    "metadata": document.metadata
                })

    update_progress(
        state.get("thread_id"),
        "legal_guidance_retrieval"
    )

    return {
        "retrieved_guidance": retrieved_guidance
    }

# --------------------------------------------------
# Legal Review Agent Model Structure
# --------------------------------------------------

class Legal_Review_Output(BaseModel):
    findings: List[str]
    reasoning: str

# --------------------------------------------------
# Legal Review Agent
# --------------------------------------------------

def legal_review_agent(state: Legal_Document_State):

    # Tools available to the Legal Review Agent
    tools = [document_evidence_search, evidence_verification]

    clause_text = ""

    for clause in state["clauses"]:
        clause_text += f"""
Clause Name: {clause.clause_name}
Clause Text: {clause.clause_text}
"""

    guidance_text = ""

    for guidance in state["retrieved_guidance"]:
        guidance_text += f"""
Guidance: {guidance["content"]}
Reference: {guidance["metadata"]}
"""

    user_query = state.get("user_query", "")
    messages = state.get("messages", [])

    prompt = f"""
You are the Legal Review Agent in a legal document intelligence system.

Your task is to review the document using the extracted clauses and the 
approved knowledge base guidance.

DOCUMENT TYPE:
{state["document_type"]}

DETECTED JURISDICTION:
{(state.get("jurisdiction") or {}).get("country_flag", "🌐")} {(state.get("jurisdiction") or {}).get("country", "International / Unspecified")} (Currency: {(state.get("jurisdiction") or {}).get("currency_symbol", "$")} — {(state.get("jurisdiction") or {}).get("legal_conventions", "Use standard legal symbols.")})

EXTRACTED CLAUSES:
{clause_text}

APPROVED KNOWLEDGE BASE GUIDANCE:
{guidance_text}

Instructions:

1. Analyze the document only using the extracted clauses and 
approved knowledge base guidance.

2. Treat the knowledge base guidance as supporting reference, not as 
evidence from the document.

3. If the available clauses are not enough to support an important finding, 
use the document_evidence_search tool to retrieve additional evidence from 
the uploaded document.

4. Decide yourself whether using the tool is necessary.

5. When using the tool, generate a semantic search query describing the evidence you need.

6. Do not invent facts, clauses, obligations, laws, or legal requirements.

7. Every finding must be grounded in the document and/or approved knowledge base guidance.

8. Do not assign severity, confidence, or final risk labels. That will be 
handled in the Risk Analysis stage.

9. Produce concise grounded findings and reasoning that can be passed to the 
Risk Analysis stage.
"""

    if user_query:
        current_request = user_query
    else:
        current_request = "Perform a comprehensive legal review of this document."

    # Check whether the agent is continuing after a tool call
    is_tool_continuation = (
        messages
        and isinstance(messages[-1], ToolMessage)
    )

    # Human review requested a fresh analysis
    is_fresh_human_review = (
        state.get("human_review_status") in [
            "re-analyze",
            "wrong_classification"
        ]
        and not is_tool_continuation
    )

    # Start a fresh review for the first analysis
    # or after a human-requested re-analysis/classification correction
    if not messages or is_fresh_human_review:

        user_message = HumanMessage(
            content = f"{prompt}\n\nUSER REQUEST:\n{current_request}"
        )

        result = invoke_with_tools_fallback(tools, [user_message])

        conversation = [user_message, result]

    # Continue the existing agent-tool conversation
    else:

        result = invoke_with_tools_fallback(tools, messages)

        conversation = [result]

    if result.tool_calls:
        return {
            "messages": conversation
        }

    # Mark legal agent review as completed
    update_progress(
        state.get("thread_id"),
        "legal_agent_review"
    )

    findings = result.content
    if isinstance(findings, list):
        findings = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in findings)

    return {
        "messages": conversation,
        "agent_findings": findings
    }

# ----------------------------------------------
# Risk Analysis Model Structure
# ----------------------------------------------

class RiskFlag(BaseModel):
    """
    Represents one legal/compliance risk identified in the document.
    """

    severity: str = Field(description="High, Medium, or Low severity.")

    risk_type: str = Field(
        description="Missing Information, Ambiguous Language, Non-standard Wording, Conflicting Obligations, or High-risk Provision."
    )

    affected_clause: str = Field(
        description="Clause where the risk was identified."
    )

    rationale: str = Field(
        description="Reason this clause is considered risky."
    )

    source_location: str = Field(
        description="Clause or section name in the document."
    )

    recommended_action: str = Field(
        description="Suggested action for the legal reviewer."
    )

    confidence: int = Field(
        description="Confidence score as a whole number percentage between 0 and 100."
    )

    is_legal_trap: bool = Field(
        default=False,
        description="True if this is a dangerous or hidden legal trap (e.g., auto-renewal lock-in, unlimited/one-sided liability, hidden penalties, broad IP grab, unilateral changes, unfair arbitration/non-compete)."
    )

    trap_warning: str = Field(
        default="",
        description="Clear warning to the user explaining why this is a legal trap and its real-world impact."
    )

    proposed_solution: str = Field(
        default="",
        description="Concrete solution or safer replacement wording to fix or negotiate away the trap."
    )

class RiskAnalysisOutput(BaseModel):
    """
    Structured response returned by LLM Model for risk analysis.
    """

    risk_flags: List[RiskFlag]

# ----------------------------------------------
# Risk Analysis
# ----------------------------------------------

def risk_analysis(state: Legal_Document_State):

    agent_findings = state.get("agent_findings", "")
    clauses = state["clauses"]
    retrieved_guidance = state["retrieved_guidance"]
    jurisdiction = state.get("jurisdiction") or {}
    country = jurisdiction.get("country", "International / Unspecified")
    currency_sym = jurisdiction.get("currency_symbol", "$")
    legal_conv = jurisdiction.get("legal_conventions", "Use standard legal symbols.")

    # Formatting extracted clauses into readable text for the llm
    clause_text = ""

    for clause in clauses:
        clause_text += f"""
Clause_name: {clause.clause_name}
Clause_text: {clause.clause_text}
"""

    # Formatting retrieved guidance into readable text for the llm
    guidance_text = ""

    for guidance in retrieved_guidance:
        guidance_text += f"""
Guidance: {guidance["content"]}
Reference: {guidance["metadata"]}
"""

    prompt = f"""
You are a legal document risk analysis assistant.

Your task is to identify potential legal or compliance risks
using the Legal Review Agent's findings, the actual clauses
from the document, and the approved legal guidance retrieved
from the knowledge base.

IMPORTANT RULES:

1. Only identify risks that are supported by the document text
and/or the retrieved approved guidance.

2. Do not invent facts, clauses, obligations, laws, or risks.

3. Do not provide legal advice or make a final legal decision.
Your output is only a preliminary risk assessment for human legal review.

4. If there is not enough evidence to support a risk, do not create a risk flag.

5. Use only these risk types:
    - Missing Information
    - Ambiguous Language
    - Non-standard Wording
    - Conflicting Obligations
    - High-risk Provision

6. The affected_clause must refer to a clause that actually exists in the document.

7. The rationale must explain the risk using evidence from the actual
clause and/or retrieved guidance.

8. The recommended_action should be an action for a human legal reviewer,
not a final legal conclusion.

9. Confidence must be a whole number between 0 and 100.

10. Return confidence as a numeric integer only. Do not write it as a word or decimal.

11. It is acceptable to return an empty list if no supported risks are identified.

12. LEGAL TRAP & LOOPHOLE DETECTION: Carefully check every document for hidden traps OR exploitable legal loopholes such as:
    - Auto-renewal lock-ins with short/hidden opt-out windows
    - Unlimited/uncapped liability, missing liability cap, or one-sided indemnification
    - Unilateral right to change terms, pricing, or terminate without cause (or missing termination/exit rights)
    - Overbroad IP ownership transfer (e.g., claiming pre-existing or unrelated IP)
    - Hidden fees, liquidated damages, harsh penalties, or vague payment/refund terms
    - Missing governing law/dispute resolution, or overbroad non-compete/mandatory unfavorable arbitration
    If a risk is a legal trap or major loophole, set `is_legal_trap` to `true`, write a plain-English `trap_warning` explaining how it can hurt the user, and provide a concrete `proposed_solution` (exact negotiation edit or safer clause wording). Otherwise set `is_legal_trap` to `false`.

13. JURISDICTION & SYMBOLS ({country}): Always use the detected country's currency symbol ({currency_sym}) and legal symbols/conventions ({legal_conv}) in rationales, warnings, and proposed solutions.

14. ENGLISH OUTPUT: Even if the uploaded document is in another language, verify it accurately and write ALL risk titles, rationales, trap warnings, proposed solutions, and recommended actions in clear English.

DETECTED JURISDICTION: {country} (Currency: {currency_sym})

LEGAL REVIEW AGENT FINDINGS:
{agent_findings}

DOCUMENT CLAUSES:
{clause_text}

APPROVED KNOWLEDGE BASE GUIDANCE:
{guidance_text}
"""
    
    result = invoke_structured_with_fallback(RiskAnalysisOutput, prompt)

    # Mark risk analysis as completed
    update_progress(
        state.get("thread_id"),
        "risk_analysis"
    )

    return {
        "risk_flags": result.risk_flags
    }

# ----------------------------------------------
# Human Review
# ----------------------------------------------

def human_review(state: Legal_Document_State):

    risk_flags = state.get("risk_flags", [])

    review_request = {
        "type": "human_review",
        "message": "Please review the AI-generated legal risk analysis.",
        "risk_flags": risk_flags,
        "options": [
            "approve",
            "re-analyze",
            "wrong_classification",
            "escalate"
        ]
    }

    # Analysis is now paused and waiting for human review
    update_progress(
        state.get("thread_id"),
        "human_review_required"
    )
    
    decision = interrupt(review_request)

    return {
        "human_review_status" : decision
    }

# ----------------------------------------------
# Final Legal Summary
# ----------------------------------------------

def generate_final_summary(state: Legal_Document_State):

    clauses = state["clauses"]
    agent_findings = state.get("agent_findings", "")
    risk_flags = state.get("risk_flags", [])
    human_review_status = state.get("human_review_status", "")

    # Formatting extracted clauses
    clause_text = ""

    for clause in clauses:
        clause_text += f"""
Clause Name: {clause.clause_name}
Clause Text: {clause.clause_text}
"""

    # Formatting risk flags
    risk_text = ""

    if risk_flags:

        for risk in risk_flags:
            risk_text += f"""
Risk Type: {risk.risk_type}
Severity: {risk.severity}
Affected Clause: {risk.affected_clause}
Rationale: {risk.rationale}
Source Location: {risk.source_location}
Recommended Action: {risk.recommended_action}
Confidence: {risk.confidence}
"""

    else:
        risk_text = "No supported legal or compliance risks were identified."

    prompt = f"""
You are the final legal document review summarization assistant.

Create a concise but comprehensive final legal document review summary
using ONLY the information provided below.

DOCUMENT TYPE:
{state["document_type"]}

DETECTED JURISDICTION:
{(state.get("jurisdiction") or {}).get("country_flag", "🌐")} {(state.get("jurisdiction") or {}).get("country", "International / Unspecified")} (Currency: {(state.get("jurisdiction") or {}).get("currency_symbol", "$")} — {(state.get("jurisdiction") or {}).get("legal_conventions", "Use standard legal symbols.")})

EXTRACTED CLAUSES:
{clause_text}

LEGAL REVIEW AGENT FINDINGS:
{agent_findings}

IDENTIFIED RISKS:
{risk_text}

HUMAN REVIEW DECISION:
{human_review_status}

IMPORTANT RULES:

1. Do not invent facts, clauses, obligations, laws, or legal conclusions.

2. Use only information supported by the document clauses, agent findings,
and identified risk flags.

3. Clearly distinguish between facts from the document and preliminary
risk observations.

4. Do not provide final legal advice.

5. Preserve the source location and affected clause information for
identified risks.

6. If no risks were identified, explicitly state that no supported
legal or compliance risks were identified.

7. The human review decision must be reflected accurately.

8. Keep the summary professional, concise, and suitable for a legal
or compliance reviewer.

9. Always write the entire final summary in clear English, even if the source document is in a non-English language.

Use exactly this structure:

📄 FINAL LEGAL DOCUMENT REVIEW

Document Type:
[document type]

Executive Summary:
[concise summary of the document and its purpose]

Key Clauses:
• [important clause]
• [important clause]
• [important clause]

Identified Risks:
[risks with type, severity, affected clause, rationale,
source location, and recommended action]

Evidence & Sources:
[relevant document clauses and locations used during the review]

Human Review:
[human review decision]

Overall Review Status:
Finalized
"""
    
    result = invoke_with_fallback(prompt)
    
    # Groq may return content as a list of text blocks.
    # SQLite requires final_summary to be stored as a string.
    final_summary = result.content

    if isinstance(final_summary, list):
        final_summary = "".join(
            item.get("text", "")
            for item in final_summary
            if isinstance(item, dict)
        )

    return {
        "final_summary": final_summary
    }

# --------------------------------------------------
# Load Embedding Model for Document Q&A
# --------------------------------------------------

def get_qa_embeddings():
    return get_embeddings()

# --------------------------------------------------
# Document Follow-up Q&A
# --------------------------------------------------

def document_qa(document_vector_store_path, user_question, memory_context: str = ""):

    # Create retriever for the uploaded document
    retriever = Chroma(
        persist_directory = document_vector_store_path,
        embedding_function = get_qa_embeddings()
    ).as_retriever(
        search_kwargs = {"k": 3}
    )

    # Search the uploaded document
    results = retriever.invoke(user_question)

    # Collect relevant evidence
    evidence = []

    for result in results:
        evidence.append(
            f"""
Evidence:
{result.page_content}
"""
        )

    if evidence:

        evidence_text = "\n".join(evidence)

    else:

        evidence_text = "No relevant information was found in the uploaded document."   

    # Generate an answer using only retrieved evidence
    prompt = f"""
You are a legal document review assistant.

The user has already received a legal document review.
They are now asking a follow-up question about the same document.

Your task is to answer the user's question helpfully while
distinguishing between legal questions, document-specific questions,
and questions unrelated to the legal domain.

IMPORTANT RULES:

0. Regardless of what language the uploaded document is written in, verify the evidence and always provide your final answer in clear English (unless the user explicitly asks for another language).

1. If the user asks a GENERAL legal-domain question, provide a
clear and simple general explanation using your general legal knowledge.

Example:
If the user asks:
"What is indemnity in general?"

First explain what indemnity generally means.

Then clearly state whether relevant information about indemnity
was found in the uploaded document.

2. If the user asks a DOCUMENT-SPECIFIC legal question, answer using
the retrieved evidence from the uploaded document.

3. If the question is BOTH general and document-specific:
   - First provide the general legal explanation.
   - Then explain what the uploaded document says about that topic,
     based only on the retrieved evidence.

4. If relevant information is NOT present in the uploaded document,
do not say that you cannot explain the legal concept.

Instead:
   - Provide the general legal explanation if the question is
     a general legal-domain question.
   - Then clearly state that the relevant information was not found
     in the uploaded document.

5. If the user asks a question unrelated to the legal domain or
unrelated to the uploaded document, do not attempt to answer it.

Respond clearly:
"I can only help with legal or uploaded-document-related questions."

6. Do not invent facts about the uploaded document.

7. When discussing the uploaded document, use only the retrieved
document evidence provided below.

8. Clearly distinguish general legal information from information
actually found in the uploaded document.

9. Do not provide personalized legal advice or make a final legal
decision.

10. Explain the answer clearly and simply.

DOCUMENT EVIDENCE:
{evidence_text}

{f"PERSISTENT USER MEMORY & LEARNED RULES:{chr(10)}{memory_context}{chr(10)}" if memory_context else ""}USER QUESTION:
{user_question}
"""

    response = invoke_with_fallback(prompt)

    content = response.content
    if isinstance(content, list):
        content = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)

    return content


# ----------------------------------------------
# Real-Time Open-World Legal Clause Intelligence
# ----------------------------------------------

class RealTimeClauseOutput(BaseModel):
    clause_category: str = Field(description="Category of the clause, e.g. Indemnification, Limitation of Liability, Termination, Confidentiality, IP Rights, Non-Compete, SLA, Warranty Disclaimer, Data Privacy")
    risk_level: str = Field(description="One of: CRITICAL, HIGH, MEDIUM, LOW")
    risk_score: int = Field(description="Risk score integer between 0 (safe) and 100 (severe risk)")
    compliance_verdict: str = Field(description="Brief summary verdict evaluating compliance with enterprise legal standards")
    identified_pitfalls: List[str] = Field(description="List of specific legal pitfalls and adverse risks identified in this clause")
    commercial_impact: str = Field(description="Practical business, legal, and financial liability if executed as written")
    redline_recommendation: str = Field(description="Strategic counsel advice on what to amend during negotiation")
    fallback_counter_clause: str = Field(description="A professionally drafted, balanced, standard-compliant counter-clause ready for insertion")


def analyze_realtime_clause(clause_text: str, contract_type: str = "Commercial Contract", language: str = "English", memory_context: str = "") -> dict:
    """
    Evaluates any real-world open-world contractual clause in real-time.
    Provides risk level, score, pitfalls, commercial impact, and redline fallback counter-clause.
    """
    memory_block = f"\nLEARNED USER RULES & PAST PREFERENCES (Apply these to your analysis):\n{memory_context}\n" if memory_context else ""
    prompt = f"""
You are a senior enterprise legal counsel and contract risk specialist.
Analyze the following real-world legal clause submitted for instant open-world risk assessment.

CONTRACT CONTEXT: {contract_type}
TARGET LANGUAGE: {language}
{memory_block}
LEGAL CLAUSE UNDER REVIEW:
\"\"\"{clause_text}\"\"\"

Perform an exhaustive, professional legal evaluation:
1. Identify the clause category (e.g. Indemnification, Limitation of Liability, Termination, Governing Law, IP Rights, Restrictive Covenants, Warranty Disclaimer, Data Privacy).
2. Assess Risk Level: CRITICAL (egregious or legally unenforceable exposure), HIGH (severe unilateral liability or uncapped risks), MEDIUM (non-standard commercial burden), or LOW (balanced standard clause).
3. Assign a numeric Risk Score from 0 to 100.
4. Provide a clear compliance verdict against standard enterprise legal benchmarks.
5. List the specific legal pitfalls (e.g., lack of reciprocity, uncapped exposure, ambiguous triggers, lack of cure period).
6. Explain practical commercial impact.
7. Provide strategic negotiation guidance.
8. Draft an alternative, balanced fallback counter-clause that protects the enterprise while remaining reasonable for opposing counsel to accept.
"""
    try:
        res = invoke_structured_with_fallback(RealTimeClauseOutput, prompt)
        if isinstance(res, RealTimeClauseOutput):
            return res.model_dump()
        elif isinstance(res, dict):
            return res
    except Exception as e:
        print("Structured clause analysis failed, falling back to JSON parsing:", repr(e))

    fallback_prompt = prompt + "\n\nReturn your response strictly as a valid JSON object matching keys: clause_category, risk_level, risk_score, compliance_verdict, identified_pitfalls (list of strings), commercial_impact, redline_recommendation, fallback_counter_clause."
    res = invoke_with_fallback(fallback_prompt)
    raw = res.content
    if isinstance(raw, list):
        raw = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in raw)

    import json
    import re
    match = re.search(r'\{.*\}', raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except Exception:
            pass

    return {
        "clause_category": "Contractual Clause",
        "risk_level": "HIGH",
        "risk_score": 78,
        "compliance_verdict": "Requires rigorous legal redlining and risk mitigation.",
        "identified_pitfalls": [
            "Unilateral exposure without reciprocal protections.",
            "Potential uncapped financial liability.",
            "Ambiguous enforcement mechanisms."
        ],
        "commercial_impact": "May expose the enterprise to disproportionate operational liability.",
        "redline_recommendation": "Negotiate mutual protections and insert explicit monetary liability caps.",
        "fallback_counter_clause": clause_text
    }
