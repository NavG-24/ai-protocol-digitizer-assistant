"""The one place that talks to the language model.

Every model call in the app goes through call_json() or call_text(), so switching
provider (for example to an enterprise Azure OpenAI deployment) means editing only
this file: change the client, the model names, the prices and the two functions."""

import base64
from contextlib import contextmanager

import anthropic

MODELS = {"fast": "claude-haiku-5-5",     # cheap passes over a whole document
          "strong": "claude-opus-5-5"}    # careful reading of a few pages

# USD per million tokens (input, output), from Anthropic's published pricing.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-opus-5-5": (4.00, 20.00)}
# Claude Haiku 5.5 costs more once a prompt is over 100,000 tokens (a whole protocol usually is).
LONG_PROMPT = {"claude-haiku-5-5": (100_000, 0.50, 2.50)}

# What the API accepts in one request (PDF input): checked before sending, so the user gets a
# plain reason instead of an error from the API.
MAX_PDF_PAGES = 600
MAX_REQUEST_BYTES = 32 * 1024 * 1024

# Models the user can pick for the careful reading; the first is the default.
CHOICES = {MODELS["strong"]: "Claude Opus 5.5 (default)",
           MODELS["fast"]: "Claude Haiku 5.5 (cheaper, accuracy not tested)"}

_clients = {}


class LLMError(RuntimeError):
    """A model call that could not finish, with a message meant for the user."""


@contextmanager
def _explain_errors():
    """Turn expected API failures into an LLMError that says what to do. Anything
    else (a bug, a malformed request) is left to surface as it is."""
    try:
        yield
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise LLMError("Anthropic rejected the API key. Check or replace the key.") from e
    except anthropic.RateLimitError as e:
        raise LLMError("Anthropic's rate limit or the key's spend limit was reached. Wait a minute, "
                       "or check the limits in the Anthropic Console.") from e
    except anthropic.APIConnectionError as e:
        raise LLMError("Could not reach Anthropic's API. Check the internet connection and try again.") from e
    except anthropic.APIStatusError as e:
        text = str(e).lower()
        if e.status_code == 402 or "credit balance" in text:
            raise LLMError("The Anthropic account is out of API credit. Add credit in the Anthropic "
                           "Console (Billing), then try again.") from e
        if e.status_code >= 500:
            raise LLMError("Anthropic's API is busy or down. Try again in a few minutes.") from e
        if e.status_code == 413 or "too large" in text or "too_large" in text or "pdf pages" in text:
            raise LLMError("This protocol is too large to send to the model in one request "
                           f"(the limit is {MAX_PDF_PAGES} PDF pages and 32 MB).") from e
        if e.status_code == 404:
            raise LLMError("The chosen model is not available to this API key. Pick the other model "
                           "in the sidebar, or check the key.") from e
        raise LLMError(f"Anthropic could not process this request (error {e.status_code}). Nothing was "
                       "saved. Try again; if it keeps happening, re-open the protocol.") from e


def _check_finished(response):
    """A cut-off or refused reply is not usable data, so say so before anyone parses it."""
    if response.stop_reason == "max_tokens":
        raise LLMError("The model's answer was cut off at its length limit, so it was not saved. Try again.")
    if response.stop_reason == "refusal":
        raise LLMError("The model declined to answer this request, so nothing was saved.")


def client():
    """Client for this browser session's key. app.py puts the key in
    st.session_state["api_key"] (the owner's key after the demo password, or the
    visitor's own key), so one visitor never spends another's credits."""
    import streamlit as st
    key = st.session_state.get("api_key")
    if not key:
        raise LLMError("No API key for this session: enter the demo password or your "
                       "own Anthropic API key in the sidebar. Saved extractions still work.")
    if key not in _clients:
        _clients[key] = anthropic.Anthropic(api_key=key)
    return _clients[key]


def model_for(tier):
    """Model id for a tier. The sidebar setting (st.session_state["model"]) only changes the
    "strong" tier; the cheap page search always uses the fast model."""
    if tier != "strong":
        return MODELS[tier]
    import streamlit as st
    picked = st.session_state.get("model")
    return picked if picked in CHOICES else MODELS[tier]


def cost(model, usage):
    """Approximate USD cost of one call, including Haiku's higher rate for long prompts."""
    price_in, price_out = PRICES[model]
    prompt = (usage.input_tokens + (usage.cache_creation_input_tokens or 0)
              + (usage.cache_read_input_tokens or 0))
    if model in LONG_PROMPT and prompt > LONG_PROMPT[model][0]:
        price_in, price_out = LONG_PROMPT[model][1:]
    tokens_in = (usage.input_tokens + (usage.cache_creation_input_tokens or 0) * 1.25
                 + (usage.cache_read_input_tokens or 0) * 0.1)
    return (tokens_in * price_in + usage.output_tokens * price_out) / 1_000_000


def parse_json(text):
    """The model's JSON answer as Python data, or an LLMError the app can show."""
    import json
    try:
        return json.loads(text)
    except (ValueError, TypeError) as e:
        raise LLMError("The model's answer could not be read as data, so nothing was saved. Try again.") from e


def pdf_block(pdf_bytes, title=None):
    """A PDF (or a one-page slice of one) to send as model input."""
    block = {"type": "document",
             "source": {"type": "base64", "media_type": "application/pdf",
                        "data": base64.standard_b64encode(pdf_bytes).decode()}}
    if title:
        block["title"] = title
    return block


def call_json(tier, content, schema, max_tokens=8000, effort="low", system=None):
    """Ask for output that must match a JSON schema. content is a list of blocks
    (text and/or PDF). Returns (text of the JSON, cost)."""
    import json  # noqa: F401  (callers parse the text)
    model = model_for(tier)
    kwargs = dict(model=model, max_tokens=max_tokens,
                  output_config={"effort": effort,
                                 "format": {"type": "json_schema", "schema": schema}},
                  messages=[{"role": "user", "content": content}])
    if system:
        kwargs["system"] = system
    with _explain_errors(), client().messages.stream(**kwargs) as stream:
        response = stream.get_final_message()
    _check_finished(response)
    text = next(b.text for b in response.content if b.type == "text")
    return text, cost(model, response.usage)


def call_text(tier, system, messages, max_tokens=4000, effort="low"):
    """Plain chat answer. system may be a string or a list of blocks. Returns (text, cost)."""
    model = model_for(tier)
    with _explain_errors():
        response = client().messages.create(model=model, max_tokens=max_tokens,
                                            output_config={"effort": effort},
                                            system=system, messages=messages)
    _check_finished(response)
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    return text, cost(model, response.usage)
