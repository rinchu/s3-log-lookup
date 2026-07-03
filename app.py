"""
S3 Log Lookup — Streamlit utility
Search application logs stored in S3 (bucket/<api>/<pod>/<year>/<month>/<day>/files)
by x-id or any text, scoped to a date range and optional API/pod filters.

Auth: boto3 default credential chain (IAM task role in AWS, or local profile/env vars).
"""

import gzip
import io
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

import boto3
import streamlit as st
from botocore.config import Config
from botocore.exceptions import ClientError, NoCredentialsError

# ---------------------------------------------------------------- settings
MAX_SCAN_FILES = 500          # hard cap on files scanned per x-id search
MAX_FILE_MB = 50              # skip files larger than this during content scan
SCAN_WORKERS = 16             # concurrent S3 downloads
MATCH_CONTEXT_LINES = 2       # lines of context around each x-id match
VIEWER_MAX_MB = 20            # max file size rendered in the viewer

st.set_page_config(page_title="S3 Log Lookup", page_icon="🔎", layout="wide")


# ---------------------------------------------------------------- s3 helpers
@st.cache_resource
def get_s3():
    return boto3.client("s3", config=Config(max_pool_connections=SCAN_WORKERS + 4,
                                            retries={"max_attempts": 3}))


@st.cache_data(ttl=300, show_spinner=False)
def list_prefixes(bucket: str, prefix: str) -> list[str]:
    """Return immediate 'subfolders' under a prefix."""
    s3 = get_s3()
    out, token = [], None
    while True:
        kw = dict(Bucket=bucket, Prefix=prefix, Delimiter="/")
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        out += [p["Prefix"] for p in resp.get("CommonPrefixes", [])]
        token = resp.get("NextContinuationToken")
        if not token:
            break
    return sorted(out)


@st.cache_data(ttl=120, show_spinner=False)
def list_files(bucket: str, prefix: str, max_keys: int = 5000) -> list[dict]:
    s3 = get_s3()
    out, token = [], None
    while len(out) < max_keys:
        kw = dict(Bucket=bucket, Prefix=prefix)
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        for o in resp.get("Contents", []):
            if not o["Key"].endswith("/"):
                out.append({"key": o["Key"], "size": o["Size"],
                            "modified": o["LastModified"]})
        token = resp.get("NextContinuationToken")
        if not token:
            break
    return out


def fetch_text(bucket: str, key: str, max_mb: int) -> str | None:
    """Download an object and return decoded text (handles .gz). None if too big."""
    s3 = get_s3()
    head = s3.head_object(Bucket=bucket, Key=key)
    if head["ContentLength"] > max_mb * 1024 * 1024:
        return None
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    if key.endswith(".gz") or body[:2] == b"\x1f\x8b":
        try:
            body = gzip.GzipFile(fileobj=io.BytesIO(body)).read()
        except OSError:
            pass
    return body.decode("utf-8", errors="replace")


def leaf(prefix_path: str) -> str:
    return prefix_path.rstrip("/").split("/")[-1]


def fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


# ---------------------------------------------------------------- sidebar
st.sidebar.title("🔎 S3 Log Lookup")
bucket = st.sidebar.text_input("S3 bucket", key="bucket").strip()
base_prefix = st.sidebar.text_input("Base prefix (optional)", key="base",
                                    help="If APIs are not at the bucket root, e.g. `logs/`").strip()
if base_prefix and not base_prefix.endswith("/"):
    base_prefix += "/"

if not bucket:
    st.info("Enter an S3 bucket in the sidebar to begin.")
    st.stop()

try:
    api_prefixes = list_prefixes(bucket, base_prefix)
except NoCredentialsError:
    st.error("No AWS credentials found. Attach an IAM role (in AWS) or configure a profile.")
    st.stop()
except ClientError as e:
    st.error(f"S3 error: {e.response['Error']['Code']} — {e.response['Error']['Message']}")
    st.stop()

if not api_prefixes:
    st.warning("No API folders found under this bucket/prefix.")
    st.stop()

api_names = {leaf(p): p for p in api_prefixes}

# ---------------------------------------------------------------- content search
st.subheader("🔍 Search logs (x-id / any text)")
xid = st.text_input("Search term (x-id, order ID, error text — any string)", key="x_id",
                    help="Every file within the chosen scope is scanned for this value.").strip()
c1, c2, c3 = st.columns(3)
api_x = c1.selectbox("API", ["(all APIs)"] + list(api_names), key="x_api")
if api_x != "(all APIs)":
    pods_x = {leaf(p): p for p in list_prefixes(bucket, api_names[api_x])}
    pod_x = c2.selectbox("Pod", ["(all pods)"] + list(pods_x), key="x_pod")
else:
    pods_x, pod_x = {}, "(all pods)"
d_from, d_to = c3.date_input("Date range", value=(date.today() - timedelta(days=1), date.today()),
                             key="x_range")

if st.button("Search", type="primary", key="x_go", disabled=not xid):
    # build the list of day prefixes in scope
    apis = [api_names[api_x]] if api_x != "(all APIs)" else list(api_names.values())
    day_prefixes = []
    with st.spinner("Resolving pods…"):
        for ap in apis:
            pods_for_api = [pods_x[pod_x]] if (pod_x != "(all pods)" and pods_x) \
                else list_prefixes(bucket, ap)
            d = d_from
            while d <= d_to:
                for pp in pods_for_api:
                    day_prefixes.append(f"{pp}{d.year:04d}/{d.month:02d}/{d.day:02d}/")
                d += timedelta(days=1)

    # list candidate files
    candidates = []
    with st.spinner(f"Listing objects under {len(day_prefixes)} prefixes…"):
        for pfx in day_prefixes:
            candidates += list_files(bucket, pfx)
    if len(candidates) > MAX_SCAN_FILES:
        st.warning(f"{len(candidates)} files in scope — scanning the {MAX_SCAN_FILES} most recent. "
                   "Narrow the date range, API, or pod to scan everything.")
        candidates = sorted(candidates, key=lambda f: f["modified"], reverse=True)[:MAX_SCAN_FILES]

    # concurrent content scan
    results, scanned, skipped = [], 0, 0
    prog = st.progress(0.0, text="Scanning…")

    def scan(f):
        try:
            text = fetch_text(bucket, f["key"], MAX_FILE_MB)
        except ClientError:
            return f, None, "error"
        if text is None:
            return f, None, "too_big"
        if xid not in text:
            return f, None, "no_match"
        lines = text.splitlines()
        hits = [i for i, ln in enumerate(lines) if xid in ln]
        snippets = []
        for i in hits[:50]:
            s = max(0, i - MATCH_CONTEXT_LINES)
            snippets.append("\n".join(lines[s:i + MATCH_CONTEXT_LINES + 1]))
        return f, {"count": len(hits), "snippets": snippets}, "match"

    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as ex:
        futures = [ex.submit(scan, f) for f in candidates]
        for fut in as_completed(futures):
            f, hit, status = fut.result()
            scanned += 1
            if status == "match":
                results.append((f, hit))
            elif status in ("too_big", "error"):
                skipped += 1
            prog.progress(scanned / max(len(candidates), 1),
                          text=f"Scanned {scanned}/{len(candidates)} — {len(results)} match(es)")
    prog.empty()
    st.session_state["x_results"] = sorted(results, key=lambda r: r[0]["modified"])
    st.session_state["x_meta"] = (len(candidates), skipped)

if "x_results" in st.session_state:
    results = st.session_state["x_results"]
    total, skipped = st.session_state["x_meta"]
    st.success(f"**{len(results)}** file(s) contain `{xid}` (scanned {total}, skipped {skipped}).")
    for i, (f, hit) in enumerate(results):
        with st.expander(f"`{f['key']}` — {hit['count']} match(es), "
                         f"{f['modified'].strftime('%Y-%m-%d %H:%M UTC')}, {fmt_size(f['size'])}"):
            for sn in hit["snippets"]:
                st.code(sn, language="log")
            if st.button("View full file", key=f"xv{i}"):
                st.session_state["view_key"] = f["key"]
                st.session_state["view_hl"] = xid

# ---------------------------------------------------------------- file viewer
if st.session_state.get("view_key"):
    key = st.session_state["view_key"]
    hl = st.session_state.get("view_hl")
    st.divider()
    vc1, vc2 = st.columns([8, 1])
    vc1.subheader(f"📄 {key}")
    if vc2.button("Close", key="v_close"):
        st.session_state["view_key"] = None
        st.rerun()
    with st.spinner("Fetching file…"):
        try:
            text = fetch_text(bucket, key, VIEWER_MAX_MB)
        except ClientError as e:
            st.error(f"Could not fetch file: {e}")
            text = None
    if text is None:
        st.warning(f"File exceeds {VIEWER_MAX_MB} MB viewer limit — use the download button.")
        s3 = get_s3()
        st.download_button("Download file", s3.get_object(Bucket=bucket, Key=key)["Body"].read(),
                           file_name=key.split("/")[-1])
    else:
        st.download_button("Download", text, file_name=re.sub(r"\.gz$", "", key.split("/")[-1]))
        only_matches = hl and st.toggle(f"Show only lines containing `{hl}`", value=False, key="v_only")
        lines = text.splitlines()
        if only_matches:
            lines = [ln for ln in lines if hl in ln]
        shown = "\n".join(lines[:5000])
        if len(lines) > 5000:
            st.caption(f"Showing first 5,000 of {len(lines):,} lines — download for the rest.")
        st.code(shown, language="log")
