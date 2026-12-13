"""
Single-command launcher for Tata AI Legal Document Intelligence.
Runs the FastAPI backend + built-in modern HTML/CSS/JS frontend on one port.
"""

import os
import sys
import time
import threading
import webbrowser


def check_keys():
    from dotenv import load_dotenv
    load_dotenv()

    has_gemini = bool(os.getenv("GEMINI_API_KEY"))
    has_groq = bool(os.getenv("GROQ_API_KEY"))
    has_openrouter = bool(os.getenv("OPENROUTER_API_KEY"))

    if not (has_gemini or has_groq or has_openrouter):
        print("\n" + "=" * 60)
        print("⚠️  NOTICE: No LLM API Key detected!")
        print("Please create a .env file or set your API key:")
        print("   GEMINI_API_KEY=your_key_here  (Recommended)")
        print("   or GROQ_API_KEY=your_key_here")
        print("See .env.example for reference.")
        print("=" * 60 + "\n")


def main():
    print("\n⚖️  Starting Tata AI Legal Document Intelligence...")
    check_keys()

    port = int(os.getenv("PORT", "8000"))
    host = os.getenv("HOST", "0.0.0.0")
    display_url = f"http://localhost:{port}"

    print(f"🚀 Launching Web UI & API on {display_url} ...")

    def _open_browser():
        time.sleep(2)
        try:
            webbrowser.open(display_url)
        except Exception:
            pass

    if os.getenv("NO_BROWSER", "").lower() not in ("1", "true"):
        threading.Thread(target=_open_browser, daemon=True).start()

    import uvicorn
    uvicorn.run("backend.main:app", host=host, port=port)


if __name__ == "__main__":
    main()
