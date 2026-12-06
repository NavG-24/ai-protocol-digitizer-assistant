"""Crash test for the Streamlit app. Spends nothing: every model call is answered by a
fake Anthropic client, and the app runs on a throwaway copy so the real cache/ is not touched.

    py tests/crash_test.py            # all scenarios
    py tests/crash_test.py upload     # only scenarios whose name contains "upload"

Each scenario drives the real app.py headlessly (Streamlit's AppTest), the way a user
would: load a protocol, press the buttons, open every tab. A scenario passes when the
page never shows a Python traceback, and, where it says so, shows the expected message.
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent          # the prototype folder
WORK = Path(tempfile.mkdtemp(prefix="protocol-crash-test-"))
APP = WORK / "app"
FIX = WORK / "fixtures"

HARNESS = r'''
import json, os, runpy, sys, types
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import streamlit as st
import anthropic, httpx2

import io
class _Upload(io.BytesIO):
    def __init__(self, path):
        super().__init__(open(path, "rb").read())
        self.name = os.path.basename(path)
        self.size = os.path.getsize(path)

_orig_uploader = st.file_uploader
def _uploader(label, *a, **k):
    for prefix, var in [("Upload a protocol", "TEST_UPLOAD"), ("Upload the filled answer key", "TEST_KEY")]:
        if label.startswith(prefix):
            p = os.environ.get(var)
            return _Upload(p) if p else None
    return _orig_uploader(label, *a, **k)
st.file_uploader = _uploader
st.sidebar.file_uploader = _uploader

def _mode():   # read on every call: llm.py keeps clients between scenarios
    return os.environ.get("FAKE_LLM", "ok")
CALLS = []
_req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")

def _status(code, msg):
    cls = {400: anthropic.BadRequestError, 401: anthropic.AuthenticationError,
           403: anthropic.PermissionDeniedError, 404: anthropic.NotFoundError,
           413: anthropic.APIStatusError, 429: anthropic.RateLimitError,
           500: anthropic.InternalServerError}.get(code, anthropic.APIStatusError)
    return cls(msg, response=httpx2.Response(code, request=_req), body={"error": {"message": msg}})

def _raise_for_mode():
    m = _mode()
    if m == "auth": raise _status(401, "invalid x-api-key")
    if m == "ratelimit": raise _status(429, "rate_limit_error")
    if m == "credit": raise _status(400, "Your credit balance is too low to access the Anthropic API.")
    if m == "overloaded": raise _status(529, "Overloaded")
    if m == "badrequest": raise _status(400, "messages.0.content.0: A maximum of 600 PDF pages may be provided.")
    if m == "toolarge": raise _status(413, "request_too_large")
    if m == "notfound": raise _status(404, "model: claude-x not found")
    if m == "connection": raise anthropic.APIConnectionError(request=_req)
    if m == "timeout": raise anthropic.APITimeoutError(request=_req)

def _fill(sc, root, mode):
    if "enum" in sc: return sc["enum"][0]
    t = sc.get("type"); t = t[0] if isinstance(t, list) else t
    if t == "object":
        return {k: _fill(v, root, mode) for k, v in sc.get("properties", {}).items()}
    if t == "array":
        if mode == "empty": return []
        n = 2
        return [_fill(sc["items"], root, mode) for _ in range(n)]
    if t == "integer": return 9999 if mode == "odd" else 1
    if t == "boolean": return True
    return "" if mode == "odd" else "x"

class _U: input_tokens = 1000; output_tokens = 100; cache_creation_input_tokens = 0; cache_read_input_tokens = 0
class _R:
    usage = _U
    def __init__(self, text, stop="end_turn"):
        self.content = [types.SimpleNamespace(type="text", text=text)]
        self.stop_reason = stop

def _answer(k):
    CALLS.append(k.get("model"))
    _raise_for_mode()
    MODE = _mode()
    stop = {"maxtokens": "max_tokens", "refusal": "refusal"}.get(MODE, "end_turn")
    fmt = (k.get("output_config") or {}).get("format")
    if not fmt:
        return _R("A short answer (p. 1).", stop)
    if MODE == "badjson":
        return _R("{not json", stop)
    sc = fmt["schema"]
    props = sc.get("properties", {})
    if "pages" in props and len(props) == 1:          # the SoA page finder
        pages = {"ok": [1, 2], "empty": [], "odd": [0, 2, 99999]}.get(MODE, [1])
        return _R(json.dumps({"pages": pages}), stop)
    if "visits" in props and "assessments" in props and MODE == "ok":
        soa = {"study": "x", "visits": [
            {"visit": "Screening", "period": "Screening", "timing": "Day -28 to -1", "window": "", "page": 1},
            {"visit": "Day 1", "period": "Treatment", "timing": "Day 1", "window": "", "page": 1},
            {"visit": "Week 4", "period": "Treatment", "timing": "Week 4", "window": "+3 days", "page": 2},
            {"visit": "Week 4", "period": "Follow-up", "timing": "Week 4", "window": "±3 days", "page": 2},
            {"visit": "ET", "period": "", "timing": "", "window": "", "page": 2}],
            "assessments": [
            {"assessment": "Informed consent", "category": "Admin", "visits": ["Screening"], "notes": "", "page": 1},
            {"assessment": "Blood sample", "category": "Lab", "visits": ["Day 1", "Week 4", "Nope"], "notes": "fasting", "page": 2},
            {"assessment": "", "category": "", "visits": [], "notes": "", "page": 0}]}
        return _R(json.dumps(soa), stop)
    return _R(json.dumps(_fill(sc, sc, MODE)), stop)

class _Stream:
    def __init__(self, k): self.k = k
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def get_final_message(self): return _answer(self.k)

class _Messages:
    def stream(self, **k): return _Stream(k)
    def create(self, **k): return _answer(k)

class _Fake:
    def __init__(self, **k): self.messages = _Messages()

if os.environ.get("REAL_API") != "1":
    anthropic.Anthropic = _Fake

if os.environ.get("NO_NETWORK") == "1":
    import urllib.request
    def _blocked(*a, **k):
        raise OSError("network blocked for the test")
    urllib.request.urlopen = _blocked

runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py"), run_name="__main__")
'''


def setup():
    sys.path.insert(0, str(HERE))
    shutil.copytree(HERE, APP, ignore=shutil.ignore_patterns(".git", "__pycache__", "tests", "secrets.toml"))
    (APP / "_harness_app.py").write_text(HARNESS, encoding="utf-8")
    FIX.mkdir()
    import pymupdf
    src = (HERE / "protocols" / "NCT04736199.pdf").read_bytes()
    (FIX / "fresh.pdf").write_bytes(src + b"\n% crash-test copy, new hash\n")   # same protocol, never extracted
    with pymupdf.open(stream=src, filetype="pdf") as doc:            # a scanned copy: images only
        out = pymupdf.open()
        for page in list(doc)[:12]:
            pix = page.get_pixmap(matrix=pymupdf.Matrix(0.8, 0.8))
            p = out.new_page(width=page.rect.width, height=page.rect.height)
            p.insert_image(p.rect, pixmap=pix)
        out.save(FIX / "scanned.pdf")
        enc = pymupdf.open(stream=src, filetype="pdf")
        enc.save(FIX / "locked.pdf", encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")
    one = pymupdf.open()
    one.new_page().insert_text((72, 72), "A one-page note with no protocol in it.")
    one.save(FIX / "onepage.pdf")
    big = pymupdf.open()
    for _ in range(650):
        big.new_page().insert_text((72, 72), "Filler page.")
    big.save(FIX / "650pages.pdf")
    (FIX / "notapdf.pdf").write_bytes(b"This is a text file renamed to .pdf\n" * 50)
    (FIX / "empty.pdf").write_bytes(b"")
    (FIX / "bad-key.xlsx").write_bytes(b"not a spreadsheet")


def new_app(env):
    from streamlit.testing.v1 import AppTest
    for k in ["TEST_UPLOAD", "TEST_KEY", "FAKE_LLM", "REAL_API", "NO_NETWORK", "ANTHROPIC_API_KEY", "APP_PASSWORD"]:
        os.environ.pop(k, None)
    os.environ.update({"ANTHROPIC_API_KEY": "fake-key-for-tests", **env})
    shutil.rmtree(APP / "cache", ignore_errors=True)       # each scenario starts from the real saved extractions
    shutil.copytree(HERE / "cache", APP / "cache", ignore=shutil.ignore_patterns("*.audit.jsonl"))
    at = AppTest.from_file(str(APP / "_harness_app.py"), default_timeout=120)
    at.run()
    return at


SEEN = {"exceptions": [], "errors": []}


def record(at):
    """Keep every traceback and error message shown after each action, not only the last page."""
    SEEN["exceptions"] += [e for e in at.exception]
    SEEN["errors"] += [str(e.value) for e in at.error]


def problems(at):
    record(at)
    return [e.message + "\n" + "".join(e.stack_trace[-3:]) if hasattr(e, "stack_trace") else str(e.value)
            for e in SEEN["exceptions"]]


def texts(at):
    out = []
    for kind in ["error", "warning", "info", "success", "caption", "markdown"]:
        out += [str(x.value) for x in getattr(at, kind)]
    return out


def press(at, prefix):
    """Click the first enabled button whose label starts with prefix. Returns False if none."""
    for b in at.button:
        if b.label.startswith(prefix) and not b.disabled:
            b.click()
            at.run()
            record(at)
            return True
    return False


def button_states(at):
    return {b.label: b.disabled for b in at.button}


def open_upload(at, path):
    os.environ["TEST_UPLOAD"] = str(path)
    at.run()
    press(at, "Open")


def run_everything(at):
    for label in ["Extract everything", "Extract study fields", "Extract study design", "Extract the Schedule"]:
        press(at, label)


def tick_soa(at):
    for cb in at.checkbox:
        if cb.label.startswith("Include the Sch") and not cb.disabled:
            cb.check()
            at.run()


def walk(at):
    """Touch the interactive parts a user would: the chat, the SoA in USDM, the review saves and
    every toggle. (All tabs render on every run, so each tab's content is exercised too.)"""
    tick_soa(at)
    for ci in at.chat_input:
        if not ci.disabled:
            ci.set_value("What is the primary objective?").run()
    for label in ["Save field", "Save item", "Save this page"]:
        press(at, label)
    for i in range(len(at.toggle)):
        if i < len(at.toggle) and not at.toggle[i].value:
            at.toggle[i].set_value(True).run()


SCENARIOS = {}


def scenario(name):
    def wrap(fn):
        SCENARIOS[name] = fn
        return fn
    return wrap


def expect(cond, why):
    if not cond:
        raise AssertionError(why)


@scenario("start page, no protocol loaded")
def s_start():
    at = new_app({})
    return at


@scenario("fresh upload, every step, fake model OK")
def s_fresh():
    at = new_app({"FAKE_LLM": "ok"})
    open_upload(at, FIX / "fresh.pdf")
    run_everything(at)
    walk(at)
    return at


@scenario("fresh upload, model returns empty lists")
def s_empty_out():
    at = new_app({"FAKE_LLM": "empty"})
    open_upload(at, FIX / "fresh.pdf")
    run_everything(at)
    walk(at)
    return at


@scenario("fresh upload, model returns odd values (page 9999, blank text)")
def s_odd():
    at = new_app({"FAKE_LLM": "odd"})
    open_upload(at, FIX / "fresh.pdf")
    run_everything(at)
    walk(at)
    return at


@scenario("fresh upload, model returns broken JSON")
def s_badjson():
    at = new_app({"FAKE_LLM": "badjson"})
    open_upload(at, FIX / "fresh.pdf")
    run_everything(at)
    return at


for _mode, _msg in [("auth", "key"), ("ratelimit", "limit"), ("credit", "credit"), ("overloaded", "busy"),
                    ("badrequest", ""), ("toolarge", ""), ("notfound", ""), ("connection", "reach"),
                    ("timeout", ""), ("maxtokens", "cut off"), ("refusal", "declined")]:
    def _make(mode=_mode, msg=_msg):
        def fn():
            at = new_app({"FAKE_LLM": mode})
            open_upload(at, FIX / "fresh.pdf")
            run_everything(at)
            walk(at)
            shown = " ".join(SEEN["errors"]).lower()
            expect(SEEN["errors"], f"no error message shown for API failure '{mode}'")
            expect(msg in shown, f"message for '{mode}' does not mention '{msg}': {shown[:200]}")
            return at
        return fn
    scenario(f"API failure: {_mode}")(_make())


@scenario("scanned PDF (no text layer)")
def s_scanned():
    at = new_app({"FAKE_LLM": "ok"})
    open_upload(at, FIX / "scanned.pdf")
    expect(any("scanned" in t.lower() or "no text" in t.lower() for t in texts(at)),
           "no warning that the PDF has no text layer")
    run_everything(at)
    walk(at)
    return at


@scenario("password-protected PDF")
def s_locked():
    at = new_app({"FAKE_LLM": "ok"})
    open_upload(at, FIX / "locked.pdf")
    run_everything(at)
    walk(at)
    return at


@scenario("not a PDF, renamed .pdf")
def s_notpdf():
    at = new_app({"FAKE_LLM": "ok"})
    open_upload(at, FIX / "notapdf.pdf")
    expect(at.error, "no message for a file that is not a PDF")
    return at


@scenario("empty file")
def s_emptyfile():
    at = new_app({"FAKE_LLM": "ok"})
    open_upload(at, FIX / "empty.pdf")
    return at


@scenario("one-page PDF with no protocol in it")
def s_onepage():
    at = new_app({"FAKE_LLM": "ok"})
    open_upload(at, FIX / "onepage.pdf")
    run_everything(at)
    walk(at)
    return at


@scenario("650-page PDF (over the API's 600-page limit)")
def s_big():
    at = new_app({"FAKE_LLM": "ok"})
    open_upload(at, FIX / "650pages.pdf")
    run_everything(at)
    walk(at)
    expect(any("600" in t for t in texts(at)), "no message about the 600-page limit")
    return at


@scenario("no API key: buttons off, saved protocol still opens")
def s_nokey():
    at = new_app({"FAKE_LLM": "ok", "ANTHROPIC_API_KEY": "", "APP_PASSWORD": "pw"})
    open_upload(at, FIX / "fresh.pdf")
    paid = {k: v for k, v in button_states(at).items() if k.startswith(("Extract", "Re-extract"))}
    expect(paid and all(paid.values()), f"paid buttons are not all off without a key: {paid}")
    for ci in at.chat_input:
        expect(ci.disabled, "chat is on without a key")
    os.environ["TEST_UPLOAD"] = str(HERE / "protocols" / "NCT04959032.pdf")
    at.run()
    press(at, "Open")
    walk(at)
    expect(any("NCT04959032" == x.value for x in at.subheader), "saved protocol did not open without a key")
    return at


@scenario("start screen sample buttons open every sample")
def s_samples():
    at = new_app({"FAKE_LLM": "ok", "ANTHROPIC_API_KEY": ""})
    labels = [b.label for b in at.button if b.label.startswith("NCT")]
    expect(len(labels) >= 6, f"expected 6 sample buttons, got {labels}")
    for label in labels:
        at = new_app({"FAKE_LLM": "ok", "ANTHROPIC_API_KEY": ""})
        press(at, label)
        expect(at.subheader and at.subheader[0].value == label.split()[0], f"sample {label} did not open")
        walk(at)
    return at


@scenario("audit log records edits and reviews, and export works")
def s_audit():
    at = new_app({"FAKE_LLM": "ok"})
    at.session_state["reviewer"] = "Test Reviewer"
    open_upload(at, FIX / "fresh.pdf")
    run_everything(at)
    for label in ["Save field", "Save item", "Save this page"]:
        press(at, label)
    import audit
    key = hashlib.sha256((FIX / "fresh.pdf").read_bytes()).hexdigest()[:16]
    ev = audit.events(APP / "cache", key)
    actions = set(ev["Action"])
    expect({"Extracted study fields", "Extracted study design", "Extracted schedule"} <= actions,
           f"extractions missing from the audit log: {actions}")
    expect(set(ev["Who"]) == {"Test Reviewer"}, f"reviewer name not recorded: {set(ev['Who'])}")
    expect(any(b.label.startswith("Download everything") for b in at.get("download_button")),
           "no one-click export button")
    return at


@scenario("wrong demo password")
def s_wrongpw():
    at = new_app({"FAKE_LLM": "ok", "APP_PASSWORD": "pw"})
    at.text_input[0].set_value("nope").run()
    expect(at.error, "wrong password shows no message")
    return at


@scenario("saved protocols open by NCT ID without network")
def s_saved_ids():
    at = new_app({"FAKE_LLM": "ok", "NO_NETWORK": "1"})
    for nct in ["NCT04736199", "NCT04701983", "NCT06238817", "NCT04959032", "NCT06192108", "NCT05882357"]:
        for ti in at.text_input:
            if "NCT" in ti.label:
                ti.set_value(nct).run()
        press(at, "Fetch from ClinicalTrials.gov")
        expect(any(nct == x.value for x in at.subheader), f"{nct} did not open from the saved copy without network")
        walk(at)
        if SEEN["exceptions"]:
            return at
    return at


@scenario("NCT box: nonsense, unknown NCT, no network")
def s_nct_bad():
    at = new_app({"FAKE_LLM": "ok", "NO_NETWORK": "1"})
    for value in ["hello", "NCT00000000", "https://clinicaltrials.gov/study/NCT99999999"]:
        for ti in at.text_input:
            if "NCT" in ti.label:
                ti.set_value(value).run()
        press(at, "Fetch from ClinicalTrials.gov")
        expect(at.error, f"no message for NCT input '{value}'")
    return at


@scenario("answer-key upload: not a spreadsheet")
def s_badkey():
    at = new_app({"FAKE_LLM": "ok", "TEST_KEY": str(FIX / "bad-key.xlsx")})
    os.environ["TEST_UPLOAD"] = str(HERE / "protocols" / "NCT04959032.pdf")
    at.run()
    press(at, "Open")
    for t in at.toggle:
        t.set_value(True).run()
    at.run()
    return at


@scenario("model setting: Haiku for every step")
def s_haiku():
    at = new_app({"FAKE_LLM": "ok"})
    at.session_state["model"] = "claude-haiku-5-5"
    at.run()
    open_upload(at, FIX / "fresh.pdf")
    run_everything(at)
    walk(at)
    return at


def main():
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    setup()
    results = []
    for name, fn in SCENARIOS.items():
        if only and only.lower() not in name.lower():
            continue
        t = time.time()
        SEEN["exceptions"], SEEN["errors"] = [], []
        try:
            at = fn()
            crash = problems(at)
            status, detail = ("FAIL", crash[0][:400]) if crash else ("PASS", "")
        except AssertionError as e:
            status, detail = "FAIL", str(e)
        except Exception:
            status, detail = "FAIL", "test itself crashed: " + " <- ".join(f"{f.name}:{f.lineno}" for f in traceback.extract_tb(sys.exc_info()[2]) if "crash_test" in f.filename) + " " + repr(sys.exc_info()[1])[:300]
        results.append((status, name, round(time.time() - t, 1), detail))
        print(f"{status}  {name}  ({results[-1][2]}s)" + (f"\n      {detail}" if detail else ""), flush=True)
    passed = sum(r[0] == "PASS" for r in results)
    print(f"\n{passed} of {len(results)} scenarios passed. Work folder: {WORK}")
    out = os.environ.get("CRASH_TEST_REPORT")
    if out:
        Path(out).write_text(json.dumps([dict(zip(["status", "scenario", "seconds", "detail"], r)) for r in results],
                                        indent=1), encoding="utf-8")
    shutil.rmtree(WORK, ignore_errors=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
