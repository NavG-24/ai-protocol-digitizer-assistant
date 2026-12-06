"""Streamlit app: load a clinical protocol, extract its study identification fields,
study design and Schedule of Activities with a page citation on every item, review them
against the PDF, export CDISC USDM v4.0, and ask questions with citations.
Run with:  py -m streamlit run app.py

Layout (the stakeholder asked to "start simple"): a start screen with sample protocols,
then one guided flow of three tabs (1 Extract, 2 Review, 3 Ask) plus the audit log.
The expert tools (USDM file and rule checks, registry comparison, schedule calendar and
burden views, scoring against an answer key) are behind "Show advanced tools"."""

import datetime as dt
import hashlib
import hmac
import importlib
import io
import json
import os
import re
import zipfile
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

import answer_key
import audit
import ctgov
import design as D
import fields as F
import llm
import parse
import rules
import soa
import usdm
import views

# A redeploy pulls new files into the running app, but Python keeps the old version of
# any module it already imported, so app.py could call a function that is not there
# yet. Reload a local module once per process and again whenever its file changes.
for _mod in [llm, parse, audit, F, usdm, D, soa, rules, views, ctgov, answer_key]:
    _stamp = os.path.getmtime(_mod.__file__)
    if getattr(_mod, "_loaded_stamp", None) != _stamp:
        importlib.reload(_mod)
    _mod._loaded_stamp = _stamp

NO_KEY = "Enter the demo password or your own Anthropic API key in the sidebar first."
HERE = Path(__file__).parent
CACHE = HERE / "cache"          # saved extractions, so a protocol is only paid for once
PROTOCOLS = HERE / "protocols"  # public protocols shipped with the app (free to open)
COST_HINT = {"fields": "a few cents", "design": "about $0.25", "soa": "about $0.35"}
SAMPLE_NOTES = {"NCT04736199": "prostate cancer (oncology)", "NCT04701983": "COPD (respiratory)",
                "NCT04959032": "schizophrenia (psychiatry)", "NCT06238817": "atopic dermatitis (dermatology)",
                "NCT06195930": "heart failure (cardiology)",
                "NCT06192108": "schedule only", "NCT05882357": "schedule only"}

st.set_page_config(page_title="Protocol Assistant", layout="wide")

if "spent" not in st.session_state:
    st.session_state.spent = 0.0


# ---------------- access and settings ----------------

def _setting(name):
    """A setting from Streamlit secrets (Streamlit Cloud) or, failing that, the environment."""
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:  # no secrets.toml when run locally
        pass
    return os.environ.get(name)


def access_panel():
    """Who pays for model calls. With APP_PASSWORD set (the hosted demo), the owner's key
    is used only after the password is entered; anyone can paste their own key instead.
    Without APP_PASSWORD (local run), the owner's key is used directly."""
    owner_key, password = _setting("ANTHROPIC_API_KEY"), _setting("APP_PASSWORD")
    if not password:
        st.session_state.api_key = owner_key
        if not owner_key:
            st.caption("No API key is set, so only saved protocols and the free checks work.")
        return
    st.markdown("**Access**")
    entered = st.text_input("Demo password", type="password")
    own_key = st.text_input("...or your own Anthropic API key", type="password")
    if own_key:
        st.session_state.api_key = own_key.strip()
        st.caption("Using your key for this session only; it is not stored.")
    elif entered and hmac.compare_digest(entered, password):
        st.session_state.api_key = owner_key
        st.caption("Unlocked: new extractions and questions are enabled.")
    else:
        st.session_state.api_key = None
        if entered:
            st.error("Wrong password.")
        st.caption("Without a password or key you can open the sample protocols, review them "
                   "and run the free checks.")


def who():
    return st.session_state.get("reviewer", "")


def has_key():
    return bool(st.session_state.get("api_key"))


# ---------------- saved files ----------------

def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    except ValueError:
        return None  # a damaged save is treated as missing, not as a crash


def _write(path, obj):
    CACHE.mkdir(exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def log(action, item="", before="", after="", **details):
    data = st.session_state.get("protocol")
    if data:
        audit.log(CACHE, data["key"], who(), action, item, before, after, **details)


# ---------------- loading ----------------

def load(pdf_bytes, name):
    """Open a protocol and pick up anything already extracted for it. Nothing is sent
    to the model until an extract button is pressed. Returns False (after showing why)
    when the file cannot be used."""
    try:
        info = parse.inspect(pdf_bytes)
    except parse.BadPDF as e:
        st.session_state.load_error = str(e)
        return False
    st.session_state.pop("load_error", None)
    key = hashlib.sha256(pdf_bytes).hexdigest()[:16]
    data = {"key": key, "name": name, "soa": None, "pages": [], "reviewed": [],
            "soa_done": False, "fields": None, "fields_reviewed": [], "design": None,
            "design_reviewed": [], "models": {}, "info": info}
    saved = _read(CACHE / f"{key}.json")
    if saved:
        data.update(soa=saved.get("soa"), pages=saved.get("pages", []), soa_done=True)
        data["name"] = saved.get("name", name)
        data["models"]["soa"] = saved.get("model")
    reviewed = _read(CACHE / f"{key}.reviewed.json")
    if reviewed:  # corrections saved in review mode replace the raw extraction
        data["soa"], data["reviewed"] = reviewed["soa"], reviewed["reviewed"]
    saved_fields = _read(CACHE / f"{key}.fields.json")
    if saved_fields:
        data["fields"], data["fields_reviewed"] = saved_fields["fields"], saved_fields["reviewed"]
        data["models"]["fields"] = saved_fields.get("model")
    saved_design = _read(CACHE / f"{key}.design.json")
    if saved_design:
        data["design"], data["design_reviewed"] = saved_design["design"], saved_design["reviewed"]
        data["models"]["design"] = saved_design.get("model")
    st.session_state.protocol = data
    st.session_state.pdf = pdf_bytes
    st.session_state.texts = None
    st.session_state.chat = []
    return True


def open_by_id(text):
    """An NCT ID or ClinicalTrials.gov link. A copy shipped with the app opens without the
    network; anything else is downloaded from the registry."""
    m = re.search(r"NCT\d{8}", (text or "").upper())
    if not m:
        st.session_state.load_error = "Enter an NCT ID like NCT04736199 or a ClinicalTrials.gov study link."
        return
    nct = m.group(0)
    local = PROTOCOLS / f"{nct}.pdf"
    if local.exists():
        load(local.read_bytes(), nct)
        return
    try:
        nct, pdf = soa.fetch_from_registry(nct)
    except ValueError as e:
        st.session_state.load_error = str(e)
    except Exception as e:
        code = getattr(e, "code", None)
        st.session_state.load_error = (
            f"{nct} was not found on ClinicalTrials.gov. Check the number." if code == 404 else
            "Could not reach ClinicalTrials.gov. Check the internet connection, or upload the PDF instead.")
    else:
        load(pdf, nct)


def page_texts():
    if st.session_state.get("texts") is None:
        st.session_state.texts = parse.page_texts(st.session_state.pdf)
    return st.session_state.texts


def n_pages():
    return st.session_state.protocol["info"]["pages"]


# ---------------- extraction ----------------

def note_model(data, part):
    """Remember which model read this part; it is saved with the extraction."""
    data.setdefault("models", {})[part] = llm.model_for("strong")


def show_model(data, part):
    model = data.get("models", {}).get(part)
    st.caption(f"Read by model: {model}" if model else
               "Read by model: not recorded (saved before the model setting was added)")


def has_visits(data):
    """False when no schedule was found or the model returned one with no visits."""
    return bool(data["soa"] and data["soa"].get("visits"))


def blocked(part, data):
    """Why a part cannot be extracted for this PDF, or None."""
    info = data["info"]
    if part in ("fields", "design") and info["scanned"]:
        return ("This PDF looks scanned (it has almost no text layer), and this step reads the text. "
                "Run it through OCR first, or use a text PDF of the protocol.")
    if part == "soa" and (info["pages"] > llm.MAX_PDF_PAGES or info["megabytes"] > 30):
        return (f"This PDF has {info['pages']} pages ({info['megabytes']} MB); the model accepts at most "
                f"{llm.MAX_PDF_PAGES} pages and 32 MB in one request, so the schedule search cannot run on it.")
    return None


def extract_soa(data):
    with st.spinner("Finding the Schedule of Activities and extracting it (about a minute)..."):
        table, pages, spent = soa.process(st.session_state.pdf)
    st.session_state.spent += spent
    data.update(soa=table, pages=pages, soa_done=True, reviewed=[])
    note_model(data, "soa")
    _write(CACHE / f"{data['key']}.json", {"name": data["name"], "pages": pages, "soa": table,
                                           "model": data["models"]["soa"]})
    (CACHE / f"{data['key']}.reviewed.json").unlink(missing_ok=True)
    n = len(table["assessments"]) if table else 0
    log("Extracted schedule", "Schedule of Activities", after=f"{n} rows on pages {pages}",
        model=data["models"]["soa"], cost_usd=round(spent, 3))


def extract_fields(data):
    with st.spinner("Reading the title page, synopsis and objectives (about 20 seconds)..."):
        found, spent = F.extract(st.session_state.pdf)
    st.session_state.spent += spent
    data.update(fields=found, fields_reviewed=[])
    note_model(data, "fields")
    save_fields(data)
    log("Extracted study fields", "12 study fields",
        after=f"{sum(f['value'] != F.NOT_STATED for f in found.values())} of 12 found",
        model=data["models"]["fields"], cost_usd=round(spent, 3))


def extract_design(data):
    with st.spinner("Reading objectives, eligibility and study design sections (about a minute)..."):
        found, spent = D.extract(st.session_state.pdf)
    st.session_state.spent += spent
    data.update(design=found, design_reviewed=[])
    note_model(data, "design")
    save_design(data)
    log("Extracted study design", "Study design", after=f"{len(found['eligibility'])} criteria, "
        f"{len(found['arms'])} arms, {len(found['epochs'])} epochs",
        model=data["models"]["design"], cost_usd=round(spent, 3))


EXTRACTORS = {"fields": extract_fields, "design": extract_design, "soa": extract_soa}
PART_NAMES = {"fields": "Study fields", "design": "Study design", "soa": "Schedule of Activities"}


def run_step(extract, data):
    """Run one paid step. A failure is shown in plain words; it never leaves a traceback."""
    try:
        extract(data)
        return True
    except llm.LLMError as e:
        st.error(str(e))
    except Exception as e:  # anything unexpected: say so, keep the details for whoever debugs it
        st.error("Something went wrong in this step, so nothing was saved. Try again; if it happens "
                 "again, note the protocol and the message below.")
        with st.expander("Technical details"):
            st.code(f"{type(e).__name__}: {e}")
    return False


def paid_button(label, part, data, box=st, **kw):
    """A button that spends API credit. It is off without a key or when the PDF cannot be
    used for this step, and says why."""
    why = NO_KEY if not has_key() else blocked(part, data)
    if not box.button(label, disabled=bool(why), help=why, **kw):
        return
    if run_step(EXTRACTORS[part], data):
        st.rerun()


def done(part, data):
    return {"fields": bool(data["fields"]), "design": bool(data["design"]), "soa": data["soa_done"]}[part]


# ---------------- saving reviews ----------------

def save_design(data):
    _write(CACHE / f"{data['key']}.design.json",
           {"name": data["name"], "design": data["design"], "reviewed": data["design_reviewed"],
            "model": data.get("models", {}).get("design")})


def save_fields(data):
    _write(CACHE / f"{data['key']}.fields.json",
           {"name": data["name"], "fields": data["fields"], "reviewed": data["fields_reviewed"],
            "model": data.get("models", {}).get("fields")})


def save_review(data):
    _write(CACHE / f"{data['key']}.reviewed.json", {"soa": data["soa"], "reviewed": data["reviewed"]})


# ---------------- pages and warnings ----------------

@st.cache_data(show_spinner=False, max_entries=64)
def page_image(pdf_bytes, page, highlight=None):
    return parse.render(pdf_bytes, page, highlight)


def show_page(page, highlight=None, caption=None, box=st):
    """A PDF page as an image, or a note when the cited page does not exist."""
    try:
        page = int(page or 0)
    except (TypeError, ValueError):
        page = 0
    if not 1 <= page <= n_pages():
        box.info(f"No page to show: the citation is page {page or 'none'}, and this PDF has "
                 f"{n_pages()} pages. Check the item against the PDF.")
        return
    try:
        box.image(page_image(st.session_state.pdf, page, highlight), width="stretch",
                  caption=caption or f"PDF page {page}")
    except Exception:
        box.info(f"PDF page {page} could not be drawn. Open the PDF itself to check it.")


def missing_criteria(data):
    """Warnings about eligibility criteria that look missing from the extracted design."""
    if not data["design"]:
        return []
    try:
        return D.completeness_warnings(data["design"], page_texts())
    except Exception:
        return []


def usdm_doc(data):
    include = st.session_state.get("include_soa", True) and has_visits(data)
    return usdm.build(data["fields"], data["soa"] if include else None, name=data["name"], design=data["design"])


def warnings(data):
    """Everything a reviewer should look at first, most serious first: (level, text)."""
    out = []
    info = data["info"]
    if info["scanned"]:
        out.append(("error", "This PDF looks scanned (almost no text layer). Study fields and study "
                             "design read the text, so they are switched off until the PDF has been OCR'd."))
    for m in missing_criteria(data):
        out.append(("error", f"Eligibility may be incomplete. {m}"))
    if data["fields"]:
        low = [F.LABELS[k] for k, f in data["fields"].items() if not f.get("verified")]
        if low:
            out.append(("warning", f"{len(low)} study field(s) could not be matched to the cited page: "
                                   + ", ".join(low) + ". Check them first."))
        if not data["fields"].get("nct_number", {}).get("value", "").upper().startswith("NCT"):
            out.append(("info", "No NCT number was found in the protocol, so the registry comparison cannot run."))
    if data["design"]:
        unv = [i for i in D._items(data["design"]) if not i.get("verified")]
        if unv:
            out.append(("warning", f"{len(unv)} study design item(s) are not on their cited page."))
    if data["soa_done"] and not data["soa"]:
        out.append(("warning", "No Schedule of Activities table was found."))
    elif data["soa_done"] and not has_visits(data):
        out.append(("warning", "The schedule was found but no visits were read from it."))
    if data["fields"]:
        try:
            found = rules.check(usdm_doc(data)[0], missing_criteria(data))
            errs = [r for r in found if r["Severity"] == "Error" and r["Rule"] != "Eligibility complete"]
            if errs:
                out.append(("warning", f"{len(errs)} rule check(s) failed on the USDM file, for example: "
                                       f"{errs[0]['Detail']}"))
        except Exception:
            pass
    return out


def review_counts(data):
    n_f = len(F.FIELDS) if data["fields"] else 0
    n_d = sum(len(data["design"].get(k, [])) for k in D.SECTIONS) if data["design"] else 0
    n_s = len(data["soa"]["assessments"]) if has_visits(data) else 0
    return {"Study fields": (len(data["fields_reviewed"]), n_f),
            "Study design": (len(data["design_reviewed"]), n_d),
            "Schedule rows": (len(data["reviewed"]), n_s)}


# ---------------- export ----------------

def export_zip(data):
    """Everything for this protocol in one download: USDM JSON, an Excel workbook, the raw
    extractions, the audit log and a note on what to check."""
    out = io.BytesIO()
    name = data["name"]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        sheets = {}
        if data["fields"]:
            doc, notes = usdm_doc(data)
            z.writestr(f"{name}-usdm-v4.json", json.dumps(doc, indent=2, ensure_ascii=False))
            sheets["Study fields"] = pd.DataFrame(usdm.provenance(data["fields"]))
            try:
                sheets["Rule checks"] = pd.DataFrame(rules.check(doc, missing_criteria(data)) or
                                                     [{"Severity": "", "Rule": "All rules passed", "Detail": ""}])
            except Exception:
                pass
            z.writestr(f"{name}-fields.json", json.dumps(data["fields"], indent=2, ensure_ascii=False))
        if data["design"]:
            d = data["design"]
            sheets["Objectives"] = pd.DataFrame([{"Level": o["level"], "Objective": o["text"],
                                                  "Endpoints": "; ".join(e["text"] for e in o["endpoints"]),
                                                  "Page": o["page"]} for o in d["objectives"]])
            sheets["Eligibility"] = pd.DataFrame([{"Category": c["category"], "#": c["number"],
                                                   "Criterion": c["text"], "Page": c["page"]} for c in d["eligibility"]])
            sheets["Arms"] = pd.DataFrame([{"Arm": a["name"], "Type": a["type"],
                                            "Interventions": ", ".join(a["interventions"]), "Page": a["page"]}
                                           for a in d["arms"]])
            sheets["Epochs"] = pd.DataFrame([{"Epoch": e["name"], "Type": e["type"], "Page": e["page"]}
                                             for e in d["epochs"]])
            z.writestr(f"{name}-design.json", json.dumps(d, indent=2, ensure_ascii=False))
        if has_visits(data):
            sheets["Schedule"] = views.grid(data["soa"])
            sheets["Visits"] = pd.DataFrame(data["soa"]["visits"])
            z.writestr(f"{name}-schedule.json", json.dumps(data["soa"], indent=2, ensure_ascii=False))
        log_df = audit.events(CACHE, data["key"])
        sheets["Audit log"] = log_df
        z.writestr(f"{name}-audit-log.csv", log_df.to_csv(index=False))
        if sheets:
            z.writestr(f"{name}-all.xlsx", views.df_excel(sheets))
        counts = review_counts(data)
        z.writestr("README.txt", "\n".join([
            f"Protocol Assistant export for {name}",
            f"Exported {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC by {who() or '(no name entered)'}",
            "",
            "These are AI-drafted extractions. Every item cites a PDF page; check it before use.",
            "Reviewed by a person: " + ", ".join(f"{k} {a} of {b}" for k, (a, b) in counts.items()),
            "",
            "Files: *-usdm-v4.json (CDISC USDM v4.0), *-all.xlsx (every table), *-fields.json,",
            "*-design.json and *-schedule.json (raw extractions), *-audit-log.csv (who changed what, when).",
        ]))
    return out.getvalue()


# ---------------- sidebar ----------------

with st.sidebar:
    access_panel()
    st.text_input("Your name (for the audit log)", key="reviewer",
                  help="Saved with every extraction, edit and review tick you make.")
    st.divider()
    st.markdown("**Load a protocol**")
    upload = st.file_uploader("Upload a protocol PDF", type="pdf")
    if upload and st.button("Open upload"):
        if load(upload.getvalue(), Path(upload.name).stem):
            log("Opened protocol", upload.name)
    source = st.text_input("...or a ClinicalTrials.gov NCT ID or link", placeholder="NCT04736199")
    if st.button("Fetch from ClinicalTrials.gov") and source:
        open_by_id(source)
    if st.session_state.get("load_error"):
        st.error(st.session_state.load_error)
    st.divider()
    st.selectbox("Claude model for new extractions and questions", list(llm.CHOICES),
                 format_func=llm.CHOICES.get, key="model",
                 help="Saved extractions keep the model that made them. The quick search for the "
                      "schedule pages always uses Claude Haiku 5.5. Prices on buttons are for the default.")
    st.metric("API cost this session", f"${st.session_state.spent:.2f}")
    st.toggle("Show advanced tools", key="advanced",
              help="USDM file and rule checks, ClinicalTrials.gov comparison, schedule calendar and "
                   "burden views, and scoring against an answer key.")

st.title("Clinical Protocol Assistant")
data = st.session_state.get("protocol")


# ---------------- start screen ----------------

if not data:
    st.markdown("Turn a clinical trial protocol PDF into structured, page-cited data: the study "
                "fields, the study design and the Schedule of Activities, exported as CDISC USDM v4.0. "
                "Every item links back to its PDF page so a person can check it.")
    c1, c2, c3 = st.columns(3)
    c1.markdown("**1. Extract**  \nOne button reads the protocol (about 2 to 3 minutes).")
    c2.markdown("**2. Review**  \nCheck each item next to its PDF page; fix and tick it.")
    c3.markdown("**3. Ask and export**  \nAsk questions with page citations; download everything.")
    st.subheader("Start with a sample protocol (free, already extracted)")
    samples = sorted(PROTOCOLS.glob("NCT*.pdf"))
    cols = st.columns(3)
    for i, path in enumerate(samples):
        nct = path.stem
        if cols[i % 3].button(f"{nct}  ·  {SAMPLE_NOTES.get(nct, '')}", key=f"sample-{nct}", width="stretch"):
            if load(path.read_bytes(), nct):
                st.rerun()
    st.caption("Or upload your own protocol PDF, or type an NCT ID, in the sidebar. Use public "
               "protocols only: text and pages are sent to Anthropic's API when you extract.")
    if st.session_state.get("load_error"):
        st.error(st.session_state.load_error)
    st.stop()


# ---------------- protocol header and warnings ----------------

info = data["info"]
st.subheader(data["name"])
st.caption(f"{info['pages']} pages, {info['megabytes']} MB"
           + (" · scanned (no text layer)" if info["scanned"] else ""))
for level, text in warnings(data):
    getattr(st, level)(text)

tab_names = ["1. Extract", "2. Review", "3. Ask", "Audit log"]
if st.session_state.get("advanced"):
    tab_names += ["USDM & checks", "Schedule tools", "Accuracy vs answer key"]
tabs = dict(zip(tab_names, st.tabs(tab_names)))


# ---------------- 1. Extract ----------------

with tabs["1. Extract"]:
    todo = [p for p in EXTRACTORS if not done(p, data) and not blocked(p, data)]
    cols = st.columns(3)
    for col, part in zip(cols, EXTRACTORS):
        with col:
            st.markdown(f"**{PART_NAMES[part]}**")
            if done(part, data):
                st.success("Done")
                show_model(data, part)
            elif blocked(part, data):
                st.warning("Can't run on this PDF")
                st.caption(blocked(part, data))
            else:
                st.info(f"Not extracted yet ({COST_HINT[part]})")
    if todo:
        why = NO_KEY if not has_key() else None
        label = f"Extract everything ({', '.join(PART_NAMES[p].lower() for p in todo)}; 2 to 3 minutes)"
        if st.button(label, type="primary", disabled=bool(why), help=why):
            ok = True
            for part in todo:
                ok = run_step(EXTRACTORS[part], data) and ok
                if not ok:
                    break
            if ok:
                st.rerun()
        st.caption("With Claude Opus 5.5 a full protocol costs about $0.60. Saved results are free to reopen.")
    else:
        st.write("Everything that can be extracted for this PDF is done. Next: **2. Review**.")

    if data["fields"] or data["design"] or has_visits(data):
        st.markdown("#### At a glance")
        m = st.columns(4)
        if data["fields"]:
            fl = data["fields"]
            m[0].metric("Study fields found", f"{sum(f['value'] != F.NOT_STATED for f in fl.values())} of 12")
        if data["design"]:
            d = data["design"]
            n_inc = sum(c["category"] == "inclusion" for c in d["eligibility"])
            m[1].metric("Inclusion / exclusion", f"{n_inc} / {len(d['eligibility']) - n_inc}")
            m[2].metric("Arms / epochs", f"{len(d['arms'])} / {len(d['epochs'])}")
        if has_visits(data):
            m[3].metric("Visits / schedule rows", f"{len(data['soa']['visits'])} / {len(data['soa']['assessments'])}")
        st.markdown("#### Reviewed by a person")
        r = st.columns(3)
        for col, (label, (a, b)) in zip(r, review_counts(data).items()):
            col.metric(label, f"{a} of {b}")
        st.download_button("Download everything (ZIP: USDM JSON, Excel, raw data, audit log)",
                           export_zip(data), file_name=f"{data['name']}-protocol-assistant.zip",
                           mime="application/zip", type="primary",
                           on_click=lambda: log("Exported everything", "ZIP download"))


# ---------------- 2. Review ----------------

def review_fields(data):
    if not data["fields"]:
        st.info("Extract the study fields on the **1. Extract** tab first.")
        if blocked("fields", data):
            st.caption(blocked("fields", data))
        return
    fl = data["fields"]
    show_model(data, "fields")
    rows = [{"#": i + 1, "Field": label, "Value": fl[k]["value"] + (
                f"  [acronym: {fl[k]['acronym']}]" if fl[k].get("acronym") else ""),
             "Page": int(fl[k]["page"] or 0), "Confidence": fl[k]["confidence"],
             "Method": fl[k].get("method", ""), "On page": bool(fl[k].get("verified", False)),
             "Reviewed": k in data["fields_reviewed"]}
            for i, (k, label, target, _) in enumerate(F.FIELDS)]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
        "On page": st.column_config.CheckboxColumn(help="The quoted source text was found on the cited page"),
        "Reviewed": st.column_config.CheckboxColumn()})
    pick = st.selectbox("Field to check", [k for k, *_ in F.FIELDS], format_func=lambda k: F.LABELS[k],
                        key="pick_field")
    f = fl[pick]
    left, right = st.columns([1, 1])
    with left:
        if f["page"]:
            show_page(f["page"], f.get("source_text") or f["value"],
                      f"PDF page {f['page']}, source text highlighted")
        else:
            st.info("The model reported this field as not stated, so there is no page to show.")
    with right:
        st.caption(f"USDM target: {dict((k, t) for k, _, t, _ in F.FIELDS)[pick]}  |  "
                   f"method: {f.get('method', '')}  |  confidence: {f['confidence']}")
        st.text_area("Source text (as quoted)", f.get("source_text", ""), disabled=True, height=100)
        with st.form(f"review-{pick}"):
            value = st.text_area("Value", f["value"], height=100)
            acronym = st.text_input("Acronym", f.get("acronym", "")) if pick == "short_title" else None
            page = st.number_input("PDF page", min_value=0, max_value=n_pages(),
                                   value=min(int(f["page"] or 0), n_pages()))
            ok = st.checkbox("Checked against the PDF", value=pick in data["fields_reviewed"])
            if st.form_submit_button("Save field", type="primary"):
                before = f"{f['value']} (p. {f['page']})"
                changed = value.strip() != f["value"] or int(page) != int(f["page"] or 0) or (
                    acronym is not None and acronym.strip() != f.get("acronym", ""))
                if changed:
                    f.update(value=value.strip(), page=int(page), corrected=True,
                             confidence="high", method=f.get("method", "") + "+reviewer")
                    if acronym is not None:
                        f["acronym"] = acronym.strip()
                    log("Edited field", F.LABELS[pick], before, f"{f['value']} (p. {f['page']})")
                was = pick in data["fields_reviewed"]
                if ok != was:
                    log("Marked reviewed" if ok else "Unmarked reviewed", F.LABELS[pick])
                reviewed = set(data["fields_reviewed"])
                (reviewed.add if ok else reviewed.discard)(pick)
                data["fields_reviewed"] = [k for k, *_ in F.FIELDS if k in reviewed]
                save_fields(data)
                st.rerun()


def _ok(flag):
    return "yes" if flag else "check"


def review_design(data):
    if not data["design"]:
        st.info("Extract the study design on the **1. Extract** tab first.")
        if blocked("design", data):
            st.caption(blocked("design", data))
        return
    d = data["design"]
    show_model(data, "design")
    items = list(D._items(d))
    n_end = sum(len(o["endpoints"]) for o in d["objectives"])
    n_inc = sum(1 for c in d["eligibility"] if c["category"] == "inclusion")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Objectives / endpoints", f"{len(d['objectives'])} / {n_end}")
    c2.metric("Inclusion / exclusion", f"{n_inc} / {len(d['eligibility']) - n_inc}")
    c3.metric("Arms", len(d["arms"]))
    c4.metric("Epochs", len(d["epochs"]))
    c5.metric("On cited page", f"{sum(1 for i in items if i.get('verified'))} of {len(items)}")
    des = d.get("design") or {}
    st.info(f"**Design:** {des.get('model', '?')}, {des.get('blinding', '?')}, "
            f"{'randomized' if des.get('randomized') else 'not randomized'}, planned enrollment "
            f"{des.get('planned_enrollment') or 'not stated'}, healthy volunteers "
            f"{'yes' if des.get('healthy_volunteers') else 'no'} (p. {des.get('page', '?')})")

    t_obj, t_elig, t_int, t_arm = st.tabs(["Objectives & endpoints", "Eligibility", "Interventions", "Arms & epochs"])
    with t_obj:
        st.dataframe(pd.DataFrame([{"Level": o["level"], "Objective": o["text"],
                                    "Endpoints": "; ".join(e["text"] for e in o["endpoints"]),
                                    "Page": o["page"], "On page": _ok(o.get("verified"))}
                                   for o in d["objectives"]]), hide_index=True, width="stretch")
    with t_elig:
        st.dataframe(pd.DataFrame([{"Category": c["category"], "#": c["number"], "Criterion": c["text"],
                                    "Page": c["page"], "On page": _ok(c.get("verified"))}
                                   for c in d["eligibility"]]), hide_index=True, width="stretch")
    with t_int:
        st.dataframe(pd.DataFrame([{"Intervention": i["name"], "Role": i["role"], "Type": i["type"],
                                    "Dose": i["dose"], "Route": i["route"], "Frequency": i["frequency"],
                                    "Page": i["page"], "On page": _ok(i.get("verified"))}
                                   for i in d["interventions"]]), hide_index=True, width="stretch")
    with t_arm:
        a1, a2 = st.columns(2)
        a1.dataframe(pd.DataFrame([{"Arm": a["name"], "Type": a["type"],
                                    "Interventions": ", ".join(a["interventions"]), "Page": a["page"]}
                                   for a in d["arms"]]), hide_index=True, width="stretch")
        a2.dataframe(pd.DataFrame([{"#": n, "Epoch": e["name"], "Type": e["type"], "Page": e["page"]}
                                   for n, e in enumerate(d["epochs"], 1)]), hide_index=True, width="stretch")

    sec = st.selectbox("Section to check", list(D.SECTIONS), format_func=D.SECTIONS.get, key="pick_section")
    if not d[sec]:
        st.write("Nothing was extracted for this section.")
        return
    idx = st.selectbox("Item", range(len(d[sec])), key=f"pick_item_{sec}", format_func=lambda i: (
        (f"{d[sec][i]['category'][:3].upper()} {d[sec][i]['number']}: " if d[sec][i].get("number") else "")
        + (d[sec][i].get("text") or d[sec][i].get("name") or "(blank)")[:90]))
    it, rid = d[sec][idx], f"{sec}:{idx}"
    left, right = st.columns([1, 1])
    with left:
        if it.get("page"):
            show_page(it["page"], it.get("source_text") or it.get("text") or it.get("name"),
                      f"PDF page {it['page']}, source text highlighted")
    with right:
        st.caption(f"On cited page: {_ok(it.get('verified'))}")
        st.text_area("Source text (as quoted)", it.get("source_text", ""), disabled=True, height=90)
        with st.form(f"design-{rid}"):
            textkey = "text" if "text" in it else "name"
            value = st.text_area(textkey.title(), it[textkey], height=140)
            page = st.number_input("PDF page", min_value=0, max_value=n_pages(),
                                   value=min(int(it.get("page") or 0), n_pages()))
            ok = st.checkbox("Checked against the PDF", value=rid in data["design_reviewed"])
            if st.form_submit_button("Save item", type="primary"):
                label = f"{D.SECTIONS[sec]} #{idx + 1}"
                if value.strip() != it[textkey] or int(page) != int(it.get("page") or 0):
                    log("Edited design item", label, f"{it[textkey]} (p. {it.get('page')})",
                        f"{value.strip()} (p. {int(page)})")
                    it.update({textkey: value.strip(), "page": int(page), "corrected": True})
                if ok != (rid in data["design_reviewed"]):
                    log("Marked reviewed" if ok else "Unmarked reviewed", label)
                reviewed = set(data["design_reviewed"])
                (reviewed.add if ok else reviewed.discard)(rid)
                data["design_reviewed"] = sorted(reviewed)
                save_design(data)
                st.rerun()
    st.caption(f"{len(data['design_reviewed'])} of {sum(len(d[k]) for k in D.SECTIONS)} items checked by a person")


def review_soa(data):
    if not data["soa_done"]:
        st.info("Extract the Schedule of Activities on the **1. Extract** tab first.")
        return
    if not data["soa"]:
        st.warning("No Schedule of Activities table was found in this protocol.")
        paid_button("Search for the schedule again (about $0.35)", "soa", data)
        return
    if not has_visits(data):
        show_model(data, "soa")
        st.warning("No visits were extracted from the Schedule of Activities, so there is no schedule to "
                   "show. Check the table in the PDF, or try the extraction again.")
        paid_button("Extract the Schedule of Activities again (about $0.35)", "soa", data)
        return
    table = data["soa"]
    show_model(data, "soa")
    st.write(f"Schedule of Activities found on PDF pages {', '.join(map(str, data['pages']))}.")
    n_rows, n_checked = len(table["assessments"]), len(data["reviewed"])
    n_fixed = sum(1 for a in table["assessments"] if a.get("corrected"))
    st.progress(n_checked / n_rows if n_rows else 0,
                text=f"Human review: {n_checked} of {n_rows} rows checked against the PDF, {n_fixed} corrected")
    t_grid, t_review, t_check = st.tabs(["Assessment grid", "Check rows against the PDF", "Visit checklist"])
    with t_grid:
        st.dataframe(views.grid(table), hide_index=True, width="stretch")
        st.download_button("Download the schedule (Excel)", views.excel_bytes(table, data["name"]),
                           file_name=f"{data['name']}-schedule.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    with t_review:
        pages = data["pages"] or [1]
        page = st.selectbox("Schedule page", pages, format_func=lambda p: f"PDF page {p}", key="pick_soa_page")
        left, right = st.columns([1, 1])
        with left:
            show_page(page)
        with right:
            rows = views.review_rows(table, set(data["reviewed"]), page)
            st.caption(f"{len(rows)} rows cite this page. Tick each row once it matches the page, "
                       "or fix it. Visits are comma-separated visit labels.")
            edited = st.data_editor(rows, hide_index=True, width="stretch", key=f"edit-{page}",
                                    disabled=["row"], column_config={
                                        "row": None,
                                        "Checked": st.column_config.CheckboxColumn(width="small"),
                                        "Notes": st.column_config.TextColumn(width="large")})
            if st.button("Save this page", type="primary"):
                before = len(data["reviewed"])
                new, reviewed, changed, unknown = views.apply_review(table, data["reviewed"], edited)
                data["soa"], data["reviewed"] = new, sorted(reviewed)
                save_review(data)
                log("Saved schedule review", f"PDF page {page}",
                    f"{before} rows checked", f"{len(data['reviewed'])} rows checked, {changed} corrected")
                if unknown:
                    st.warning("These visit labels match no visit column: " + ", ".join(unknown))
                st.success(f"Saved. {changed} row(s) corrected on this page.")
                st.rerun()
            with st.expander("Valid visit labels"):
                st.write(", ".join(dict.fromkeys(v["visit"] for v in table["visits"])))
    with t_check:
        cols = views.visit_columns(table)
        pick = st.selectbox("Visit", range(len(cols)), key="pick_visit", format_func=lambda i: (
            f"{cols[i]['name']}  ({cols[i]['period']})" if cols[i]["period"] and cols[i]["period"] not in cols[i]["name"]
            else cols[i]["name"]))
        visit = cols[pick]
        st.caption(f"Timing: {visit['timing'] or 'not stated'}  |  Window: {visit['window'] or 'not stated'}"
                   f"  |  Column on PDF page {visit['page']}")
        items = views.checklist(table, pick)
        st.write(f"**{len(items)} procedures** at this visit.")
        st.dataframe(items, hide_index=True, width="stretch")
        st.download_button("Download printable checklist", views.checklist_markdown(data["name"], visit, items),
                           file_name=f"{data['name']}-{visit['name']}-checklist.md".replace(" ", "_"))


with tabs["2. Review"]:
    st.caption("Check each item next to its PDF page. Fix it if needed and tick 'Checked against the PDF'. "
               "Every save goes into the audit log under your name.")
    r_fields, r_design, r_soa = st.tabs(["Study fields", "Study design", "Schedule of Activities"])
    with r_fields:
        review_fields(data)
    with r_design:
        review_design(data)
    with r_soa:
        review_soa(data)


# ---------------- 3. Ask ----------------

def cited_pages(text):
    """Page numbers cited in an answer, such as (p. 12) or (pp. 31-32)."""
    found = []
    for a, b in re.findall(r"\bpp?\.\s*(\d+)(?:\s*[-–]\s*(\d+))?", text or ""):
        lo, hi = int(a), int(b or a)
        found += list(range(lo, min(hi, lo + 3) + 1))
    return [p for p in dict.fromkeys(found) if 1 <= p <= n_pages()][:4]


def show_answer(reply, n):
    st.write(reply)
    pages = cited_pages(reply)
    if pages:
        with st.expander("Show the cited PDF page" + ("s" if len(pages) > 1 else "") + ": "
                         + ", ".join(map(str, pages))):
            for p in pages:
                show_page(p, caption=f"PDF page {p}")


with tabs["3. Ask"]:
    ask = {}
    if data["fields"]:
        ask["study_fields"] = {F.LABELS[k]: {"value": v["value"], "page": v["page"]} for k, v in data["fields"].items()}
    if data["design"]:
        ask["study_design"] = {k: v for k, v in data["design"].items() if k != "pages_read"}
    if data["soa"]:
        ask["schedule_of_activities"] = data["soa"]
    st.caption("Answers come only from the extracted data, cite the PDF page, and say "
               f"\"{soa.NOT_FOUND}\" when the answer is not there.")
    if not ask:
        st.info("Extract the protocol first; questions are answered from the extracted data.")
    for i, turn in enumerate(st.session_state.chat):
        with st.chat_message(turn["role"]):
            show_answer(turn["content"], i) if turn["role"] == "assistant" else st.write(turn["content"])
    question = st.chat_input("e.g. What is the primary objective? At which visits is an ECG done?",
                             disabled=not ask or not has_key())
    if question:
        st.chat_message("user").write(question)
        reply = None
        with st.spinner("Thinking..."):
            try:
                reply, spent = soa.answer(ask, st.session_state.chat, question)
            except llm.LLMError as e:
                st.error(str(e))
            except Exception as e:
                st.error(f"The question could not be answered ({type(e).__name__}). Try again.")
        if reply is not None:
            st.session_state.spent += spent
            with st.chat_message("assistant"):
                show_answer(reply, len(st.session_state.chat))
            st.session_state.chat += [{"role": "user", "content": question},
                                      {"role": "assistant", "content": reply}]


# ---------------- Audit log ----------------

with tabs["Audit log"]:
    events = audit.events(CACHE, data["key"])
    st.caption("Every extraction, edit, review tick and export for this protocol, oldest first. The name is "
               "what was typed in the sidebar (not a login). On the hosted demo the log lasts until the "
               "app restarts; a production version would keep it in a database.")
    if events.empty:
        st.info("Nothing has been recorded for this protocol yet.")
    else:
        st.dataframe(events, hide_index=True, width="stretch")
        st.download_button("Download the audit log (CSV)", events.to_csv(index=False),
                           file_name=f"{data['name']}-audit-log.csv", mime="text/csv")


# ---------------- advanced: USDM and checks ----------------

if "USDM & checks" in tabs:
    with tabs["USDM & checks"]:
        if not data["fields"]:
            st.info("Extract the study fields first. The USDM file and both checks are built from them "
                    "and cost nothing.")
        else:
            st.checkbox("Include the Schedule of Activities (visits, assessments and the visit timeline)",
                        key="include_soa", value=True, disabled=not has_visits(data))
            doc, notes = usdm_doc(data)
            errors = usdm.validate(doc)
            st.markdown("#### USDM v4.0 file")
            if errors:
                st.error("The USDM file does not pass schema validation yet:")
                st.code("\n".join(errors[:30]))
            else:
                st.success("Valid against the CDISC USDM v4.0.0 schema.")
            for n in notes:
                st.caption("Note: " + n)
            d1, d2 = st.columns(2)
            d1.download_button("Download USDM v4.0 JSON", json.dumps(doc, indent=2, ensure_ascii=False),
                               file_name=f"{data['name']}-usdm-v4.json", mime="application/json")
            d2.download_button("Download provenance (Excel)",
                               views.df_excel({"Provenance": pd.DataFrame(usdm.provenance(data["fields"]))}),
                               file_name=f"{data['name']}-provenance.xlsx")
            with st.expander("View the USDM JSON"):
                st.json(doc, expanded=False)

            st.markdown("#### Rule checks on the USDM file")
            st.caption("Schema validation checks the file's shape. These rules check that it makes sense: "
                       "references point to real objects, visits and epochs are in order, every arm has a "
                       "cell in every epoch, the timeline starts and ends, and key content is present. "
                       "They are modelled on CDISC CORE rules but are not the official engine.")
            found = rules.check(doc, missing_criteria(data))
            failed = {r["Rule"] for r in found}
            c1, c2, c3 = st.columns(3)
            c1.metric("Rules passed", f"{len(rules.RULES) - len(failed)} of {len(rules.RULES)}")
            c2.metric("Errors", sum(r["Severity"] == "Error" for r in found))
            c3.metric("Warnings", sum(r["Severity"] == "Warning" for r in found))
            if found:
                st.dataframe(pd.DataFrame(found), hide_index=True, width="stretch")
            else:
                st.success("Every rule passed.")

            st.markdown("#### Compare with ClinicalTrials.gov")
            nct = data["fields"].get("nct_number", {}).get("value", "")
            typed = st.text_input("NCT number to compare with", value=nct if nct.upper().startswith("NCT") else "",
                                  help="Taken from the protocol when it states one; type it here when it does not.")
            m = re.search(r"NCT\d{8}", typed.upper())
            path = CACHE / f"{data['key']}.ctgov.json"
            saved = _read(path)
            if not m:
                st.info("No NCT number yet. Type one above to compare with the registry.")
            else:
                nct = m.group(0)
                st.caption(f"Reads the public registry record for {nct} (free, no API key) and lines it "
                           "up with what was extracted. A difference is a prompt to look, not proof of an "
                           "error: the registry is often updated after the protocol.")
                if st.button("Fetch the registry record" if not saved else "Fetch again"):
                    try:
                        _write(path, {"nct": nct, "fetched": dt.datetime.now().isoformat(timespec="minutes"),
                                      "record": ctgov.fetch(nct)})
                        st.rerun()
                    except Exception as e:
                        st.error("Could not get the record from ClinicalTrials.gov "
                                 f"({'not found' if getattr(e, 'code', None) == 404 else 'no connection'}).")
                if saved:
                    try:
                        rows = pd.DataFrame(ctgov.compare(data["fields"], data["design"], saved["record"]))
                    except Exception:
                        rows = pd.DataFrame()
                        st.warning("The saved registry record could not be compared. Fetch it again.")
                    if not rows.empty:
                        c1, c2, c3 = st.columns(3)
                        c1.metric("Match", int((rows["Result"] == "Match").sum()))
                        c2.metric("Differs", int((rows["Result"] == "Differs").sum()))
                        c3.metric("Not compared", int(rows["Result"].isin(["Not extracted", "Not on registry"]).sum()))
                        st.dataframe(rows.style.apply(lambda r: ["background-color: #fde2e1" if r["Result"] == "Differs"
                                                                  else ""] * len(r), axis=1),
                                     hide_index=True, width="stretch")
                        st.caption(f"Registry record fetched {saved['fetched']}.")
                        st.download_button("Download comparison (Excel)",
                                           views.df_excel({"vs ClinicalTrials.gov": rows}),
                                           file_name=f"{data['name']}-vs-ctgov.xlsx")
            st.divider()
            paid_button(f"Re-extract study fields ({COST_HINT['fields']})", "fields", data)
            paid_button(f"Re-extract study design ({COST_HINT['design']})", "design", data)
            paid_button(f"Re-extract the schedule ({COST_HINT['soa']})", "soa", data)


# ---------------- advanced: schedule tools ----------------

if "Schedule tools" in tabs:
    with tabs["Schedule tools"]:
        if not has_visits(data):
            st.info("Extract the Schedule of Activities first.")
        else:
            table = data["soa"]
            t_cal, t_burden, t_visits, t_json = st.tabs(["Visit calendar", "Patient burden", "Visits", "Raw JSON"])
            with t_cal:
                first = st.date_input("First dose date (Day 1)", dt.date.today() + dt.timedelta(days=30))
                cal = views.calendar(table, first)
                if cal["Earliest"].notna().any():
                    shown = cal.copy()
                    for col in ["Earliest", "Target", "Latest"]:
                        shown[col] = shown[col].map(lambda d: d.strftime("%a %d %b %Y") if d is not None and not pd.isna(d) else "")
                    st.dataframe(shown, hide_index=True, width="stretch")
                    st.download_button("Add to calendar (.ics)", views.ics_bytes(cal, data["name"]),
                                       file_name=f"{data['name']}-visits.ics", mime="text/calendar")
                    st.caption("Week N is taken as Day 1 + 7N days. Visits tied to an event, such as early "
                               "termination, have no fixed date.")
                else:
                    st.info("This protocol's schedule does not give visit days or weeks that could be read, "
                            "so no dates can be planned.")
            with t_burden:
                b = views.burden(table)
                c1, c2, c3 = st.columns(3)
                c1.metric("Visits", len(b))
                c2.metric("Procedures, all visits", int(b["Procedures"].sum()) if len(b) else 0)
                busiest = str(b.loc[b["Procedures"].idxmax(), "Visit"]) if len(b) else "-"
                c3.metric("Busiest visit", f"Visit {busiest}" if busiest.isdigit() else busiest)
                if len(b):
                    long = b.assign(Other=b["Procedures"] - b["Needle / sample / dose"]).melt(
                        id_vars="Visit", value_vars=["Needle / sample / dose", "Other"],
                        var_name="Type", value_name="Count")
                    st.altair_chart(alt.Chart(long).mark_bar().encode(
                        y=alt.Y("Visit:N", sort=list(b["Visit"]), title=None, axis=alt.Axis(labelLimit=320)),
                        x=alt.X("Count:Q", title="Procedures at this visit"),
                        color=alt.Color("Type:N", sort=["Needle / sample / dose", "Other"],
                                        scale=alt.Scale(range=["#c0392b", "#9db4cc"]),
                                        legend=alt.Legend(orient="top", title=None)),
                        order=alt.Order("Type:N", sort="ascending"),
                        tooltip=["Visit", "Type", "Count"]), width="stretch")
                st.dataframe(b, hide_index=True, width="stretch")
                st.caption("Needle / sample / dose is a keyword match on assessment names "
                           "(blood, PK, biopsy, infusion and so on), so treat it as a rough count.")
            with t_visits:
                st.dataframe(pd.DataFrame(table["visits"]), hide_index=True, width="stretch")
            with t_json:
                st.json(table, expanded=False)


# ---------------- advanced: accuracy ----------------

def all_extracted_fields():
    """Fields of every protocol extracted so far, by protocol name (for the answer key)."""
    out = {}
    for f in sorted(CACHE.glob("*.fields.json")):
        saved = _read(f)
        if saved:
            out[saved["name"]] = dict(saved["fields"])
    for f in sorted(CACHE.glob("*.design.json")):
        saved = _read(f)
        if saved:
            out.setdefault(saved["name"], {}).update(D.summary_values(saved["design"]))
    return out


if "Accuracy vs answer key" in tabs:
    with tabs["Accuracy vs answer key"]:
        extracted = all_extracted_fields()
        st.write("Fill in the answer key by hand from the protocols, without looking at the app's "
                 "output, then upload it to score every protocol extracted so far. "
                 "Target from the stakeholder's plan: at least 90% of fields correct.")
        names = sorted(extracted) or [data["name"]]
        st.download_button("Download blank answer key (Excel)", answer_key.template_bytes(names),
                           file_name="answer-key-template.xlsx")
        key_file = st.file_uploader("Upload the filled answer key", type="xlsx", key="answer_key")
        if key_file:
            try:
                detail, summary = answer_key.score(extracted, pd.read_excel(key_file, sheet_name="Answer key"))
            except Exception:
                st.error("This file could not be read as an answer key. Use the blank answer key above "
                         "(an Excel file with a sheet named 'Answer key').")
            else:
                if detail.empty:
                    st.warning("No filled rows match a protocol extracted so far. Check that the Protocol "
                               "column matches the names here: " + ", ".join(sorted(extracted)))
                else:
                    st.dataframe(summary, hide_index=True, width="stretch")
                    st.dataframe(detail, hide_index=True, width="stretch")
                    st.download_button("Download accuracy report (Excel)",
                                       views.df_excel({"Summary": summary, "Detail": detail}),
                                       file_name="accuracy-report.xlsx")
