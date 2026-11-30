import threading
from google import genai

_translate_lock = threading.Lock()
_translate_client = None


def _get_translate_client(key: str) -> genai.Client:
    global _translate_client
    if _translate_client is None:
        with _translate_lock:
            if _translate_client is None:
                _translate_client = genai.Client(api_key=key)
    return _translate_client


def translate(
text,
key,
token_acc=None
):
    prompt = f"""
You are a professional multilingual translator.

Task:
- Automatically detect the language of the input text.
- Translate it into clear, simple, and natural English.

Rules:
- Preserve the original meaning exactly.
- Use easy-to-understand English.
- Avoid idioms, slang, or overly complex wording.
- Do not add, remove, or explain any content.
- Output ONLY the translated English text.

Input text: 
\"\"\"{text}\"\"\"
"""
    gemini_client = _get_translate_client(key)
    response = gemini_client.models.generate_content(
            model="gemini-3.1-flash-lite", contents=prompt
        )
    jawaban = response.text
    if token_acc is not None:
        token_acc.add(
            response,
            stage="translate"
        )
    return jawaban
