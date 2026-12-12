"""paper-trends — Streamlit UI. Run with:  uv run streamlit run app.py"""

from __future__ import annotations

import os
import threading
from datetime import date, datetime, timezone
from html import escape
from urllib.parse import urlencode
from pathlib import Path

import pandas as pd
import streamlit as st

from paper_trends import compare, frames
from paper_trends.branding import FAVICON, logo_svg
from paper_trends.i18n import language, tr, chart_labels, field_label
from paper_trends.report import charts
from paper_trends.background import field_of
from paper_trends.coverage import abstract_coverage, coverage_details, default_period
from paper_trends.fetch import coverage_table, default_fetch_years, fetch_conference, resolve_venue
from paper_trends.keywords import compute_trends
from paper_trends.openalex import OpenAlex, OpenAlexError
from paper_trends.rank import ENTITIES, compute_ranking
from paper_trends.report.analysis import analyze_corpus, analysis_version
from paper_trends.report.build import build_explorer_data, build_report, country_name, inst_rank_rows, inst_topic_rows
from paper_trends.report.render import FULL, SHORT, TAGLINE, asset_version as report_asset_version, nav_for, render_explorer_page, render_page
from paper_trends.store import filter_years, metadata_path, provenance_label, read_jsonl, read_provenance, write_jsonl
from paper_trends.text import load_stopwords
from paper_trends.topics import InsufficientTopicData, compute_nmf, compute_openalex

DATA_DIR = Path("data")
from paper_trends.presets import PRESETS
FETCH_YEARS = default_fetch_years()

st.set_page_config(page_title="paper-trends", page_icon=str(FAVICON), layout="wide", initial_sidebar_state="collapsed")
LANG = language(st.query_params.get("lang"), st.context.headers.get("Accept-Language", ""))


def t(text: str, **values) -> str:
    return tr(text, LANG, **values)


_STATIC = Path(__file__).resolve().parent / "paper_trends" / "report" / "static"
st.html("<style>" + (_STATIC / "report.css").read_text(encoding="utf-8")
        + (_STATIC / "app.css").read_text(encoding="utf-8") + "</style>")


def home_page(available: dict[str, dict]) -> str:
    parts = [
        f'<div class="pt-home" lang="{LANG}"><div class="kicker">{t(TAGLINE)}</div>',
        f'<h1>{t("What a field talks about, year by year")}</h1>',
        f'<p class="lede">{escape(t("Follow keyword and topic trends, and see who publishes."))}</p>',
        f'<p class="collection-note">{escape(t("Curated conferences, growing over time."))}</p>',
        '<nav class="domain-jump" aria-label="' + ("研究领域" if LANG == "zh" else "Research domains") + '">',
    ]
    navigation = nav_for(available)
    for index, (domain, _) in enumerate(navigation):
        parts.append(f'<a href="#domain-{index}">{escape(t(domain))}</a>')
    parts.append('</nav><div class="domains">')
    for index, (domain, directions) in enumerate(navigation):
        parts.append(f'<section class="domain-section" id="domain-{index}"><h2>{escape(t(domain))}</h2><div class="directions">')
        for direction, items in directions:
            parts.append('<section class="direction">' + (f'<h3>{escape(t(direction))}</h3>' if direction else '') + '<ul>')
            for slug_, short, name, n in items:
                tail = f"{n:,} {t('papers')}" if n else ("尚未获取数据，点击获取" if LANG == 'zh' else "not fetched yet — open to fetch")
                parts.append(f'<li><a href="?conference={escape(slug_)}&amp;lang={LANG}" target="_self"><em>{escape(short)}</em> — {escape(name)}</a><span class="n">{tail}</span></li>')
            parts.append("</ul></section>")
        parts.append("</div></section>")
    parts.append("</div>")
    parts.append('<h2>探索其他会议</h2><p>输入 OpenAlex 使用的会议英文名并按回车；若无法匹配，可在“选项”中添加 DOI 前缀。获取的数据会缓存，供后续使用。在会议页面切换到“探索”，可查看数据表、关键词对应论文，以及跨会议比较。</p>' if LANG == 'zh' else (
        "<h2>Your own conference</h2><p>Type any conference name in the search box above, as OpenAlex spells it, and press Enter; if the name "
        "does not match an OpenAlex source, add its DOI prefix under Options. Fetching takes a minute or two for most venues, and the data stays "
        "cached on this machine. On a conference page, switch the view to <b>Explore</b> for tables, the papers behind any term, and cross-conference comparison.</p>"
    ))
    parts.append(
        f'<footer class="collection-footer"><p>{escape(t("Data source"))}{"：" if LANG == "zh" else ": "}'
        '<a href="https://openalex.org" target="_blank" rel="noopener">OpenAlex</a></p>'
        f'<details><summary>{escape(t("About this collection"))}</summary>'
        f'<p>{escape(t("This directory features selected conferences, not a complete list. Paper counts reflect available OpenAlex records and may differ from official proceedings; the number of listed conferences does not indicate the size of a field."))}</p>'
        '</details></footer></div>'
    )
    return "".join(parts)


def masthead(on_conference: bool) -> str:
    """Brand and tagline; on a conference page, a way back to the list. The conferences
    themselves live on the home page (the tool is for any venue, the presets are examples)."""
    # the home page says the tagline in its kicker, so the masthead carries it only elsewhere
    rest = f'<span class="tagline">{t(TAGLINE)}</span><a class="all" href="?lang={LANG}" target="_self">{t("All conferences →")}</a>' if on_conference else ""
    languages = '<span class="pt-language" aria-label="Language / 语言">' + links_row([('中文', link(lang='zh'), LANG == 'zh'), ('English', link(lang='en'), LANG == 'en')]) + '</span>'
    return f'<nav class="pt-masthead"><a class="brand" href="?lang={LANG}" target="_self">{logo_svg()}<span>paper-trends</span></a>{rest}{languages}</nav>'

# OpenAlex credentials: environment first, then Streamlit secrets (hosted demo).
for _var in ("OPENALEX_MAILTO", "OPENALEX_API_KEY"):
    if not os.environ.get(_var):
        try:
            os.environ[_var] = st.secrets[_var]
        except Exception:
            pass


# ---- data access -------------------------------------------------------------------


@st.cache_resource
def fetch_lock() -> threading.Lock:
    return threading.Lock()


def corpus_path(slug: str) -> Path:
    return DATA_DIR / f"{slug}.jsonl"


@st.cache_data(show_spinner=False, max_entries=8)
def load_records(path: str, mtime: float) -> list[dict]:
    return read_jsonl(Path(path))


@st.cache_data(show_spinner=False)
def corpus_size(path: str, mtime: float) -> int:
    with open(path, "rb") as fh:
        return sum(1 for line in fh if line.strip())


def available_corpora() -> dict[str, dict]:
    """Every preset conference, for the masthead and the home page; `n_papers` is 0 until
    its data has been fetched on this machine (the page then offers the fetch)."""
    out = {}
    for label, cfg in PRESETS.items():
        cp = corpus_path(cfg["slug"])
        n = corpus_size(str(cp), cp.stat().st_mtime) if cp.exists() else 0
        out[cfg["slug"]] = {"name": cfg["query"] if cfg["slug"] not in FULL else FULL[cfg["slug"]], "n_papers": n}
    return out


def records_for(slug: str) -> list[dict] | None:
    p = corpus_path(slug)
    if not p.exists():
        return None
    return load_records(str(p), p.stat().st_mtime)


def run_fetch(query: str, doi_prefixes: list[str], slug: str) -> None:
    lock = fetch_lock()
    if not lock.acquire(blocking=False):
        st.warning(t("Another fetch is running on this server. Please retry in a minute."))
        return
    try:
        with st.status(t("Fetching “{query}” from OpenAlex…", query=query), expanded=True) as status:
            lines: list[str] = []
            box = st.empty()

            def log(msg: str) -> None:
                lines.append(msg)
                box.code("\n".join(lines[-12:]))

            client = OpenAlex()
            records = fetch_conference(client, query, doi_prefix=doi_prefixes, years=FETCH_YEARS, log=log)
            write_jsonl(records, corpus_path(slug), fetched_at=datetime.now(timezone.utc))
            status.update(label=t("Fetched {count:,} papers → {path}", count=len(records), path=corpus_path(slug)), state="complete", expanded=False)
        st.code(coverage_table(records))
        load_records.clear()
        st.rerun()
    except OpenAlexError as e:
        st.error(t("Unable to fetch data from OpenAlex. Details: {error}", error=str(e)))
    except Exception as e:  # never dump a traceback (it would include request URLs) into the UI
        st.error(t("Fetch failed: {error}. Check your network and try again in a minute.", error=type(e).__name__))
    finally:
        lock.release()


# ---- cached analyses ---------------------------------------------------------------


@st.cache_data(show_spinner=t("Counting keywords…"), max_entries=12)
def _cached_keywords(path: str, mtime: float, years: tuple[int, int], text: str, ngram: tuple[int, int], extra_stop: str,
                     basis: str, keep_common: bool, revision: tuple[tuple[str, int], ...]):
    """Count phrases with reviewed boilerplate and case-aware plurals (revision 5)."""
    recs = filter_years(load_records(path, mtime), years)
    stop = load_stopwords(extra_stop.split())
    return compute_trends(recs, text=text, n_min=ngram[0], n_max=ngram[1], stopwords=stop, basis=basis,
                          field=field_of(Path(path).stem), keep_common=keep_common)


def cached_keywords(path: str, mtime: float, years: tuple[int, int], text: str, ngram: tuple[int, int], extra_stop: str,
                    basis: str = "topical", keep_common: bool = False):
    return _cached_keywords(path, mtime, years, text, ngram, extra_stop, basis, keep_common, analysis_version())


@st.cache_data(show_spinner=t("Fitting topic model…"), max_entries=8)
def _cached_topics(path: str, mtime: float, years: tuple[int, int], method: str, n_topics: int, extra_stop: str,
                   revision: tuple[tuple[str, int], ...]):
    recs = filter_years(load_records(path, mtime), years)
    if method == "nmf":
        return compute_nmf(recs, n_topics=n_topics, stopwords=load_stopwords(extra_stop.split()))
    return compute_openalex(recs, level="subfield" if method.endswith("subfield") else "topic")


def cached_topics(path: str, mtime: float, years: tuple[int, int], method: str, n_topics: int, extra_stop: str):
    return _cached_topics(path, mtime, years, method, n_topics, extra_stop, analysis_version())


@st.cache_data(show_spinner=False, max_entries=64)
def cached_abstract_coverage(path: str, mtime: float, years: tuple[int, int]) -> float | None:
    return abstract_coverage(filter_years(load_records(path, mtime), years))


@st.cache_data(show_spinner=t("Looking the conference up in OpenAlex…"), ttl=3600, max_entries=128)
def cached_resolve(text: str, years: tuple[int, int]) -> dict | None:
    """Use conservative short-name and DOI-prefix matching (resolver revision 2)."""
    return resolve_venue(OpenAlex(), text, years=years)


@st.cache_resource(show_spinner=False, max_entries=4)
def cached_analysis(path: str, mtime: float, years: tuple[int, int], slug: str, extra_stop: str,
                    revision: tuple[tuple[str, int], ...]):
    """Share a read-only fitted analysis, avoiding copies of large tokenized corpora."""
    return analyze_corpus(filter_years(load_records(path, mtime), years), slug=slug,
                          stopwords=load_stopwords(extra_stop.split()))


@st.cache_data(show_spinner=False, max_entries=16)
def cached_report_data(path: str, mtime: float, years: tuple[int, int], name: str, slug: str, extra_stop: str,
                       provenance: dict | None = None, default_span: int | None = None,
                       calendar_year: int | None = None,
                       revision: tuple[tuple[str, int], ...] = ()) -> dict:
    """Share the same analysis between languages (report data revision 1)."""
    recs = load_records(path, mtime)
    return build_report(recs, name=name, slug=slug, years=years, stopwords=load_stopwords(extra_stop.split()),
                         provenance=provenance, default_span=default_span, current_year=calendar_year,
                         analysis=cached_analysis(path, mtime, years, slug, extra_stop, revision))


@st.cache_data(show_spinner=False, max_entries=16)
def cached_report_html(path: str, mtime: float, years: tuple[int, int], name: str, slug: str, extra_stop: str,
                       provenance: dict | None = None, default_span: int | None = None,
                       report_day: str = "", lang: str = "en", explore_href: str = "",
                       asset_version: tuple[tuple[str, int], ...] = ()) -> str:
    """Render a language-specific report without changing analysis (revision 13)."""
    r = cached_report_data(path, mtime, years, name, slug, extra_stop, provenance, default_span,
                           int(report_day[:4]) if report_day else None, analysis_version())
    return render_page(r, None, embedded=True, app_links=True, lang=lang, explore_href=explore_href,
                       generated_on=report_day or None)


@st.cache_data(show_spinner=False, max_entries=12)
def cached_explorer_html(path: str, mtime: float, years: tuple[int, int], name: str, slug: str, extra_stop: str,
                         provenance: dict | None = None, default_span: int | None = None,
                         calendar_year: int | None = None, lang: str = "en", initial_term: str = "",
                         asset_version: tuple[tuple[str, int], ...] = ()) -> str:
    """Focused time-window workspace, sharing exactly the report's analysis data."""
    analysis = cached_analysis(path, mtime, years, slug, extra_stop, analysis_version())
    r = build_explorer_data(analysis, name=name, slug=slug, initial_term=initial_term)
    return render_explorer_page(r, lang=lang, initial_term=r["explore_term"])


@st.cache_data(show_spinner=t("Ranking…"), max_entries=12)
def _cached_ranking(path: str, mtime: float, years: tuple[int, int], entity: str, roll_up: bool,
                    revision: tuple[tuple[str, int], ...]):
    return compute_ranking(filter_years(load_records(path, mtime), years), entity, roll_up=roll_up)


def cached_ranking(path: str, mtime: float, years: tuple[int, int], entity: str, roll_up: bool = False):
    return _cached_ranking(path, mtime, years, entity, roll_up, analysis_version())


# ---- charts: the report's Vega-Lite specs, rendered by Streamlit -------------------------


def vl(spec: dict, key: str | None = None) -> None:
    st.vega_lite_chart(chart_labels(spec, LANG), width="stretch", theme=None, key=key)


def source_line() -> None:
    st.markdown('<p class="pt-source">' + ('来源：' if LANG == 'zh' else 'Source: ') + 'OpenAlex · paper-trends</p>', unsafe_allow_html=True)


def figure_head(title: str, sub: str | None = None) -> None:
    st.markdown(f'<div class="pt-fig"><span class="headline">{escape(t(title))}</span>' + (f'<span class="sub">{escape(t(sub))}</span>' if sub else "") + "</div>", unsafe_allow_html=True)


def ranking_rows(rk, keys: list[str], value: str = "papers") -> list[dict]:
    rows = []
    for k in keys:
        e, l, d = rk.momentum(k)
        rows.append({"name": rk.names[k], "papers": rk.total(k), "citations": rk.citations.get(k, 0), "early": e, "late": l, "delta": d})
    return rows


def html_table(df: pd.DataFrame, pct: list[str] | None = None, links: list[str] | None = None, max_rows: int | None = None, signed: list[str] | None = None) -> None:
    """A table in the report's style (hairline rows, small-caps header, tabular figures).
    `pct` columns hold fractions; signed changes print as percentage points;
    `links` columns hold URLs; numeric columns right-align."""
    import html as _html

    pct, links, signed = set(pct or []), set(links or []), set(signed or [])
    plain = {c for c in df.columns if any(w in str(c).lower() for w in ("year", "seen"))} | {c for c in df.columns if str(c).isdigit()}  # years: no thousands separator
    shown = df if max_rows is None else df.head(max_rows)
    numeric = {c for c in df.columns if c in pct or pd.api.types.is_numeric_dtype(df[c])}
    head = "".join(f'<th class="{"num" if c in numeric else ""}">{_html.escape(field_label(str(c), LANG))}</th>' for c in df.columns)
    rows = []
    for _, r in shown.iterrows():
        cells = []
        for c in df.columns:
            v = r[c]
            if c in pct:
                if pd.isna(v):
                    txt = "—"
                elif c in signed:
                    txt = f"{v * 100:+.1f}" + (" 个百分点" if LANG == "zh" else " pp")
                else:
                    txt = f"{v:.1%}"
            elif c in links and isinstance(v, str) and v:
                txt = f'<a href="{_html.escape(v)}" target="_blank" rel="noopener">{_html.escape(v.replace("https://doi.org/", ""))}</a>'
            elif isinstance(v, float):
                txt = "—" if pd.isna(v) else (f"{v:.0f}" if c in plain else f"{v:,.0f}")
            elif isinstance(v, (int,)) or (hasattr(v, "item") and not isinstance(v, str)):
                try:
                    txt = f"{int(v)}" if c in plain else f"{int(v):,}"
                except (TypeError, ValueError):
                    txt = _html.escape(str(v))
            else:
                txt = _html.escape("" if v is None else str(v))
            cells.append(f'<td class="{"num" if c in numeric else ""}">{txt}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    more_text = f'显示 {len(shown):,} / {len(df):,} 行。' if LANG == 'zh' else f'Showing {len(shown):,} of {len(df):,} rows.'
    more = f'<p class="pt-source">{more_text}</p>' if max_rows is not None and len(df) > max_rows else ""
    st.markdown(f'<div class="pt-table-wrap"><table class="pt-table"><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>{more}', unsafe_allow_html=True)


def pct_cols(df: pd.DataFrame, cols) -> dict:
    return {c: st.column_config.NumberColumn(format="%.1f%%") for c in cols}


def as_pct(df: pd.DataFrame, cols) -> pd.DataFrame:
    out = df.copy()
    for c in cols:
        out[c] = out[c] * 100
    return out


# ---- sidebar -----------------------------------------------------------------------

# ---- selection: ?conference=<preset slug> | ?q=<custom name>[&prefix=...] | nothing = home ---------
wanted = st.query_params.get("conference", "")
custom_q = st.query_params.get("q", "")
custom_prefix = st.query_params.get("prefix", "")
available = available_corpora()

masthead_slot = st.empty()  # filled after the search row is resolved, so a new search un-highlights the old venue

# search row: any conference in OpenAlex (the only Streamlit widget on the page)
with st.container(key="controls_search"):
    typed = st.text_input(t("Search"), value=custom_q, placeholder=t("Any conference in OpenAlex — an acronym like DAC or ISCAS, or the name as OpenAlex spells it"),
                          label_visibility="collapsed", key="search")
    search_changed = typed.strip() != st.session_state.get("search_last_handled", custom_q)
    if search_changed:
        st.session_state["search_last_handled"] = typed.strip()
    if typed.strip() and search_changed:
        # a new search replaces whatever was selected; update the URL in this run (no st.rerun —
        # a rerun issued right after changing query params can drop the URL update)
        st.query_params.clear()
        st.query_params["lang"] = LANG
        shortcut = next((v["slug"] for k, v in PRESETS.items() if typed.strip().lower() in {
            v["slug"], k.split(" — ")[0].split("· ")[-1].lower(), v["query"].lower(),
            *(alias.lower() for alias in v.get("aliases", [])),
        }), None)
        if shortcut:
            st.query_params["conference"] = shortcut
            wanted, custom_q, custom_prefix = shortcut, "", ""
        else:
            st.query_params["q"] = typed.strip()
            custom_q, wanted, custom_prefix = typed.strip(), "", ""

# URL state beyond the selection
period_key = st.query_params.get("period", "10")
view_key = st.query_params.get("view", "report")
show_options = st.query_params.get("options") == "1"


def link(**changes: str | None) -> str:
    """Current URL with some query parameters changed; None removes one."""
    params = {k: st.query_params.get_all(k) for k in st.query_params}
    params["lang"] = LANG
    for k, v in changes.items():
        if v is None:
            params.pop(k, None)
        else:
            params[k] = v
    # Bound widgets update browser history independently of Python query params.
    # Links rendered in this run must use the actual slider value immediately.
    if params.get("period") in ("custom", ["custom"]) and "years" in st.session_state:
        params["years"] = list(st.session_state["years"])
    return "?" + urlencode(params, doseq=True) if params else "?"


def links_row(items: list[tuple[str, str, bool]]) -> str:
    """items: (label, href, is_current)."""
    return "".join(f'<a href="{escape(h)}" target="_self" class="{"current" if c else ""}">{escape(t(l))}</a>' for l, h, c in items)


# options form (DOI prefix, stopwords, refresh) — shown only when asked for
extra_stop = st.session_state.get("extra_stop_saved", "")
doi_prefix_in = custom_prefix
opt_refresh = False
if show_options:
    with st.container(key="options_form"):
        st.markdown('<div class="pt-options-head">' + t('Options') + ' <a href="' + escape(link(options=None)) + '" target="_self">' + t('close') + '</a></div>', unsafe_allow_html=True)
        o1, o2 = st.columns([1, 1])
        doi_prefix_in = o1.text_input(t("DOI prefix(es) for a custom conference, space-separated"), value=custom_prefix, placeholder="10.1109/dac")
        if doi_prefix_in.strip() != custom_prefix:
            st.query_params["prefix"] = doi_prefix_in.strip()
        stop_in = o2.text_area(t("Extra stopwords, one per line"), value=extra_stop, height=68, help=t("Words to ignore in keyword and topic analyses, e.g. your field's boilerplate."))
        if stop_in != extra_stop:
            st.session_state["extra_stop_saved"] = stop_in
            extra_stop = stop_in
        opt_refresh = st.button(t("Refresh data from OpenAlex"), key="refresh_btn")

masthead_slot.markdown(masthead(bool(wanted or custom_q)), unsafe_allow_html=True)
preset = next((v for v in PRESETS.values() if v["slug"] == wanted), None)
if preset:
    query, doi_prefixes, slug = preset["query"], preset["doi_prefixes"], preset["slug"]
elif custom_q:
    try:
        resolved = cached_resolve(custom_q, FETCH_YEARS) or {}
    except OpenAlexError as exc:
        st.markdown(f'<div class="pt-note">{escape(t("Unable to look up this conference. Details: {error}", error=str(exc)))}</div>', unsafe_allow_html=True)
        resolved = {}
    query = resolved.get("name") or custom_q
    doi_prefixes = (doi_prefix_in or custom_prefix).split() or resolved.get("doi_prefixes", [])
    slug = resolved.get("slug") or "".join(ch for ch in custom_q.lower().replace(" ", "-") if ch.isalnum() or ch == "-")[:40]
else:
    query = slug = ""
    doi_prefixes = []

records = records_for(slug) if slug else None

if opt_refresh and slug:
    run_fetch(query, doi_prefixes, slug)

if not records:
    if slug and custom_q and not resolved:
        st.markdown(f'<div class="pt-found"><div class="kicker">{t("Not found")}</div><div class="name">{escape(custom_q)}</div>'
                    f'<div class="meta">{t("We could not identify this conference reliably. Try its full name, or add a known DOI prefix under Options.")}</div></div>', unsafe_allow_html=True)
        if doi_prefixes:
            with st.container(key="fetch_row"):
                if st.button(t("Fetch by DOI prefix"), key="fetch_prefix_btn"):
                    run_fetch(query, doi_prefixes, slug)
    elif slug:
        if custom_q and resolved:
            meta = t("About {count:,} papers in {start}–{end}", count=resolved["n_papers"], start=FETCH_YEARS[0], end=FETCH_YEARS[1])
            if resolved.get("doi_prefixes"):
                meta += (" · DOI 前缀 " if LANG == "zh" else " · DOI prefix ") + " ".join(resolved["doi_prefixes"])
            meta += t(" · not on this machine yet")
            warn = ""
            if resolved.get("ambiguous"):
                warn = '<div class="warn"><b>' + t("Shared prefix.") + '</b> ' + t("This DOI prefix is used by several venues: ") + "; ".join(f"{escape(n)} ({sh:.0%})" for n, sh in resolved["candidates"]) + t(". The fetch will include all of them.") + '</div>'
            card = f'<div class="pt-found"><div class="kicker">{t("Found in OpenAlex")}</div><div class="name">{escape(resolved["name"])}</div><div class="meta">{escape(meta)}</div>{warn}</div>'
        else:
            card = f'<div class="pt-found"><div class="kicker">{t("Not fetched yet")}</div><div class="name">{escape(query)}</div><div class="meta">{t("Not on this machine yet.")}</div></div>'
        st.markdown(card, unsafe_allow_html=True)
        with st.container(key="fetch_row"):
            b1, b2 = st.columns([1, 4])
            if b1.button(t("Fetch from OpenAlex"), key="fetch_btn"):
                run_fetch(query, doi_prefixes, slug)
            b2.markdown('<div style="font-family: IBM Plex Sans, system-ui, sans-serif; color: var(--faint); font-size: 13px; padding-top: 8px">' + t("One to fifteen minutes depending on the venue's size; the data is then cached on this machine.") + '</div>', unsafe_allow_html=True)
    st.markdown(home_page(available), unsafe_allow_html=True)
    st.stop()

@st.cache_data(show_spinner=False)
def cached_provenance(path: str, mtime: float, metadata_mtime: int | None) -> dict:
    return read_provenance(Path(path))


# ---- controls row: period and view as links, not widgets ---------------------------
all_years = sorted({r["publication_year"] for r in records if r.get("publication_year")})
if not all_years:
    st.info(t("No papers with a publication year are available in this corpus."))
    st.stop()
recommended = default_period(records)
fallback = (all_years[0], all_years[-1])
periods = {
    "10": ("Last 10 years", recommended or fallback),
    "5": ("Last 5 years", default_period(records, 5) or fallback),
    "all": (f"{'全部' if LANG == 'zh' else 'All'} {all_years[0]}–{all_years[-1]}", (all_years[0], all_years[-1])),
    "custom": ("Custom", None),
}
if period_key not in periods:
    period_key = "10"
mode = "Explore" if view_key == "explore" else "Report"
controls_slot = st.empty()
if period_key == "custom" and len(all_years) > 1:
    with st.container(key="custom_period"):
        years = st.slider(t("Years"), all_years[0], all_years[-1], fallback,
                          label_visibility="collapsed", key="years", bind="query-params")
elif period_key == "custom":
    years = fallback
else:
    years = periods[period_key][1]
# Render links after bound widgets have synchronized the URL, including both range endpoints.
masthead_slot.markdown(masthead(True), unsafe_allow_html=True)
row = (
    f'<nav class="pt-controls" aria-label="{escape(t("Report controls"))}">'
    + f'<div class="pt-control-group"><span class="lbl">{t("Period")}</span><span class="pt-control-links">'
    + links_row([(lbl, link(period=k), k == period_key) for k, (lbl, _) in periods.items()]) + '</span></div>'
    + f'<div class="pt-control-group"><span class="lbl">{t("View")}</span><span class="pt-control-links">'
    + links_row([("Report", link(view=None), mode == "Report"), ("Explore", link(view="explore"), mode == "Explore")]) + '</span></div>'
    + '<div class="pt-control-actions">' + links_row([("Options", link(options="1"), show_options)]) + '</div>'
    + "</nav>"
)
controls_slot.markdown(row, unsafe_allow_html=True)
path, mtime = str(corpus_path(slug)), corpus_path(slug).stat().st_mtime
meta_path = metadata_path(Path(path))
provenance = cached_provenance(path, mtime, meta_path.stat().st_mtime_ns if meta_path.exists() else None)
default_span = int(period_key) if period_key in {"10", "5"} else None
recs = filter_years(records, years)
if not recs:
    st.info(t("No papers in the selected period. Choose another range."))
    st.stop()
cov_y = frames.coverage_frame(recs)

if mode == "Report":
    loading_slot = st.empty()
    with loading_slot.container(key="report_loading"):
        st.markdown(
            f'<div class="pt-report-loading"><div class="kicker">{escape(t("Generating report"))}</div>'
            f'<h2>{escape(SHORT.get(slug) or query)}</h2><p>{escape(t("Analyzing keywords, topics and publishing institutions. Large conferences may take tens of seconds."))}</p></div>',
            unsafe_allow_html=True,
        )
        with st.skeleton(height=360):
            report_html = cached_report_html(path, mtime, years, query, slug, extra_stop, provenance, default_span,
                                             date.today().isoformat(), LANG, link(view="explore", section=None, term=None),
                                             report_asset_version())
    loading_slot.empty()
    st.iframe(report_html, height="content")
    st.stop()

data_coverage = coverage_details(records, years, default_span=default_span)
coverage_open = st.query_params.get("coverage") == "1"
section = st.query_params.get("section", "trends")
section = {"overview": "trends", "keywords": "trends", "rankings": "institutions", "data": "papers"}.get(section, section)
SECTIONS = [("trends", "Trends & evidence"), ("topics", "Topic analysis"), ("institutions", "Institution analysis"),
            ("compare", "Compare conferences"), ("papers", "Papers & export")]
if section not in dict(SECTIONS):
    section = "trends"
short_name = SHORT.get(slug)
display_name = short_name or query
full_name = f'<div class="full-name">{escape(query)}</div>' if short_name and short_name != query else ""
coverage_href = link(coverage=None if coverage_open else "1")
coverage_label = t("Hide data details" if coverage_open else "Data definition and annual coverage")
coverage_marker = "↑" if coverage_open else "›"
st.markdown(
    f'<header class="pt-head"><div class="pt-head-grid"><div class="pt-head-identity">'
    f'<div class="kicker">{escape(t("Explore"))} · {years[0]}–{years[1]}</div>'
    f'<h1>{escape(display_name)}</h1>{full_name}</div>'
    f'<div class="pt-head-stats" aria-label="{escape(t("Conference summary"))}">'
    f'<span><b>{len(recs):,}</b><small>{escape(t("papers"))}</small></span>'
    f'<span><b>{len(cov_y)}</b><small>{escape(t("editions"))}</small></span>'
    f'<span><b>{cov_y["abstracts"].sum() / max(len(recs), 1):.0%}</b><small>{escape(t("with abstracts"))}</small></span>'
    f'</div></div><div class="pt-head-provenance"><span>{escape(t(provenance_label(provenance)))}</span>'
    f'<span>{escape(t(data_coverage["selection"]))}</span>'
    f'<a href="{escape(coverage_href, quote=True)}" target="_self" aria-expanded="{str(coverage_open).lower()}">{escape(coverage_label)} {coverage_marker}</a>'
    f'</div></header>',
    unsafe_allow_html=True,
)
if data_coverage["notices"] or coverage_open:
    with st.container(key="explore_context"):
        for message in data_coverage["notices"]:
            st.markdown(f'<p class="pt-coverage-notice">{escape(t(message))}</p>', unsafe_allow_html=True)
        if coverage_open:
            table_rows = "".join(
                f'<tr><td>{row["year"]}</td><td>{row["papers"]:,}</td><td>{row["abstracts"]:,}</td>'
                f'<td>{row["coverage"]:.0%}</td></tr>' if row["coverage"] is not None else
                f'<tr><td>{row["year"]}</td><td>{row["papers"]:,}</td><td>{row["abstracts"]:,}</td><td>—</td></tr>'
                for row in data_coverage["rows"]
            )
            exclusions = "".join(
                f'<p class="exclusion">{escape(t(item["message"]))}</p>'
                for item in data_coverage["exclusions"]
            )
            st.markdown(
                f'<section class="pt-coverage-panel"><h2>{escape(t("Data definition and annual coverage"))}</h2>'
                f'<p class="caveat">{escape(t(data_coverage["caveat"]))}</p>{exclusions}'
                f'<table class="pt-coverage-table"><thead><tr>'
                f'<th>{escape(field_label("year", LANG))}</th><th>{escape(field_label("papers", LANG))}</th>'
                f'<th>{escape(field_label("abstracts", LANG))}</th><th>{escape(field_label("coverage", LANG))}</th>'
                f'</tr></thead><tbody>{table_rows}</tbody></table></section>',
                unsafe_allow_html=True,
            )
st.markdown(
    f'<nav class="pt-sections" aria-label="{escape(t("Explore sections"))}">'
    + links_row([(lbl, link(section=None if k == "trends" else k), k == section) for k, lbl in SECTIONS])
    + "</nav>",
    unsafe_allow_html=True,
)


def h2(text: str, lede: str | None = None) -> None:
    st.markdown(f'<h2 class="pt-h2">{t(text)}</h2>' + (f'<p class="pt-lede">{t(lede)}</p>' if lede else ""), unsafe_allow_html=True)


def note(text: str) -> None:
    st.markdown(f'<p class="pt-lede">{t(text)}</p>', unsafe_allow_html=True)


def section_head(title: str, description: str) -> None:
    st.markdown(
        f'<header class="pt-section-head"><h2 class="pt-h2">{escape(t(title))}</h2>'
        f'<p class="pt-lede">{escape(t(description))}</p></header>', unsafe_allow_html=True,
    )


with st.container(key="explore_body"):
    if len(cov_y) < 2 and section == "compare":
        st.info(t("Comparisons over time need at least two years. Open Papers & export to see the papers in this period."))
        st.stop()

    if section == "trends":
        section_head("Trends & evidence", "Follow keywords over time and read the papers behind their trends.")
        # This search adds a phrase to the observatory; the observatory owns the one
        # active term/window/rule used by its chart, complete evidence and CSV export.
        def find_phrase():
            phrase = st.session_state.get("phrase_search_input", "").strip()
            if phrase:
                st.query_params["term"] = phrase

        with st.container(key="phrase_tool"):
            with st.form("phrase_search", clear_on_submit=True):
                st.markdown(f'<div class="pt-phrase-label">{escape(t("Custom phrase"))}</div>', unsafe_allow_html=True)
                phrase_input, phrase_action = st.columns([6, 1.15], gap="small", vertical_alignment="bottom")
                with phrase_input:
                    phrase = st.text_input(
                        t("Custom phrase"), placeholder=t("Type a two- or three-word phrase"),
                        key="phrase_search_input", label_visibility="collapsed",
                    )
                with phrase_action:
                    st.form_submit_button(t("Analyze phrase"), on_click=find_phrase, width="stretch", key="phrase_submit")
        initial_term = st.query_params.get("term", "")
        loading_slot = st.empty()
        with loading_slot.container(key="explore_loading"):
            st.markdown(
                f'<div class="pt-explore-loading"><span class="kicker">{escape(t("Preparing exploration"))}</span>'
                f'<p>{escape(t("Building trends, paper evidence and interactive charts…"))}</p></div>',
                unsafe_allow_html=True,
            )
            with st.skeleton(height=360):
                explorer_html = cached_explorer_html(
                    path, mtime, years, query, slug, extra_stop, provenance, default_span,
                    date.today().year, LANG, initial_term, report_asset_version(),
                )
        loading_slot.empty()
        st.iframe(explorer_html, height="content")

    if section == "topics":
        section_head("Topic analysis", "Choose a topic method and follow how the research mix changes over time.")
        with st.container(key="explore_controls"):
            o1, o2 = st.columns([1, 1], vertical_alignment="bottom")
            method = o1.selectbox(t("Method"), ["nmf", "openalex", "openalex-subfield"], format_func=lambda m: t({"nmf": "NMF on titles + abstracts", "openalex": "OpenAlex topic labels", "openalex-subfield": "OpenAlex subfields"}[m]))
            n_topics = o2.slider(t("Topics (NMF)"), 6, 20, 8, disabled=method != "nmf")
        try:
            tt = cached_topics(path, mtime, years, method, n_topics, extra_stop)
        except InsufficientTopicData as exc:
            st.info(t(str(exc)))
            st.stop()
        ordered = tt.ordered()
        if not ordered:
            st.info(t("No topic data is available for the selected papers."))
            st.stop()
        topic_rows = [{"topic": t.label, "year": y, "share": tt.share(t.id, y)} for t in ordered for y in tt.years]
        figure_head("Share of papers by dominant topic", "Each paper assigned to its strongest topic; smaller topics folded into “Other”")
        if len(tt.years) > 1:
            vl(charts.streamgraph(topic_rows, [t.label for t in ordered], tt.years), key="topics-stream")
        source_line()
        ttab = frames.topic_table(tt)
        if len(tt.years) < 2:
            ttab = ttab.drop(columns=["early", "late", "delta"], errors="ignore")
        html_table(ttab, pct=["early", "late", "delta"], signed=["delta"])
        if method == "nmf":
            note("Topics are fitted with NMF on TF-IDF (fixed seed, reproducible). Labels are the top terms; each paper is assigned to its strongest topic.")

    if section == "institutions":
        section_head("Institution analysis", "Compare publication rankings and changes in research participation.")
        with st.container(key="explore_controls"):
            o1, o2 = st.columns(2, vertical_alignment="bottom")
            entity = o1.selectbox(t("Rank"), ENTITIES, format_func=lambda value: t(value) if LANG == 'zh' else value.title())
            sort_by = o2.selectbox(t("Sort by"), ["papers", "citations"], format_func=lambda value: field_label(value, LANG))
            o3, o4 = st.columns(2, vertical_alignment="bottom")
            top_n = o3.slider(t("Show top"), 10, 50, 20)
            with o4:
                st.markdown(f'<div class="pt-control-label">{escape(t("Affiliation grouping"))}</div>', unsafe_allow_html=True)
                roll_up = st.toggle(t("Roll up to parent institutions"), value=True, disabled=entity != "institution",
                                    help=t("Credit the top-level parent from OpenAlex's lineage: A*STAR instead of IME, Chinese Academy of Sciences instead of its institutes."))
        rk = cached_ranking(path, mtime, years, entity, roll_up and entity == "institution")
        keys = rk.top(top_n, by=sort_by)
        table = frames.ranking_table(rk, keys)
        figure_head(f"{t(entity)}排名 · 按{field_label(sort_by, LANG)}" if LANG == 'zh' else f"Top {entity}s by {sort_by}", "前三名标红；箭头表示前后半时段的论文占比变化" if LANG == 'zh' else "Top three in red; the arrow is the change in share of papers between the two halves of the period")
        rows_r = ranking_rows(rk, keys)
        if entity == "country":
            rows_r = [{**r, "name": country_name(r["name"])} for r in rows_r]
        vl(charts.ranked_bars(rows_r, value=sort_by, show_change=len(cov_y) > 1), key=f"rank-{entity}-{sort_by}")
        source_line()
        html_table(table.assign(**({entity: table[entity].map(country_name)} if entity == "country" else {})))
        if entity == "institution" and st.toggle(t("More institution analysis"), key="institution_details"):
            detail_keys = keys[:8]
            st.caption("以下分析展示当前排名的前 8 家机构。" if LANG == "zh" else "The analyses below show up to eight institutions from the current ranking.")
            if len(rk.years) > 1 and detail_keys:
                figure_head("Institution rank over time", "Ranks use a centered three-year paper count among the displayed institutions, regardless of the table sort order.")
                rank_rows = inst_rank_rows(rk, detail_keys, rk.years)
                vl(charts.bump_chart(rank_rows, rk.years, len(detail_keys)), key="institution-rank-history")
                with st.expander(t("Institution rank over time")):
                    html_table(pd.DataFrame(rank_rows)[["name", "year", "rank", "papers"]], max_rows=None)
            figure_head("Institution research profiles", "Each row shows the topic mix among an institution's papers with topic assignments. Parent roll-up follows the switch above.")
            try:
                institution_topics = cached_topics(path, mtime, years, "nmf", 8, extra_stop)
            except InsufficientTopicData as exc:
                st.info(t(str(exc)))
            else:
                ordered = institution_topics.ordered()
                if ordered and detail_keys:
                    mix = inst_topic_rows(recs, institution_topics, rk, detail_keys, ordered, roll_up=roll_up)
                    labels = [topic.label for topic in ordered[:len(charts.TOPIC_COLORS)]]
                    if len(ordered) > len(charts.TOPIC_COLORS):
                        labels.append("Other")
                    vl(charts.inst_topic_heatmap(mix, [rk.names[k] for k in detail_keys], labels), key="institution-topic-mix")
                    with st.expander(t("Institution research profiles")):
                        html_table(pd.DataFrame(mix), pct=["share"], max_rows=None)
                else:
                    st.info(t("No topic data is available for the selected papers."))
        if len(cov_y) < 2:
            st.info(t("Changes in share need at least two years."))
            st.stop()
        for col, rising in zip(st.columns(2), (True, False)):
            with col:
                h2("Gaining share" if rising else "Losing share")
                movers = rk.movers(10, 10, rising=rising)
                if movers:
                    html_table(frames.ranking_movers(rk, movers), pct=["early", "late", "delta"], signed=["delta"])
                else:
                    st.caption(t("No matching changes among entries with at least 10 papers."))
        note("A paper counts once per entity (full counting). Institution ids come from OpenAlex affiliation matching, which is imperfect: treat close ranks as ties.")

    if section == "compare":
        section_head("Compare conferences", "Compare the share of the same phrase across conferences.")
        local = {k: v for k, v in PRESETS.items() if v["slug"] != slug and corpus_path(v["slug"]).exists()}
        with st.container(key="explore_controls"):
            others = st.multiselect(t("Compare with"), list(local), default=list(local)[:2], format_func=lambda k: " · ".join(t(part) for part in k.split(" — ")[0].split(" · ")))
            sources = {}
            coverage = {display_name: abstract_coverage(recs)}
            for k in others:
                other_slug = local[k]["slug"]
                cp = corpus_path(other_slug)
                name = SHORT[other_slug]
                sources[name] = (str(cp), cp.stat().st_mtime)
                coverage[name] = cached_abstract_coverage(*sources[name], years)
            text_mode = compare.comparison_text_mode(coverage)
            kt_here = cached_keywords(path, mtime, years, text_mode, (2, 3), extra_stop, "topical", True)
            top_terms = kt_here.top_terms(300)
            default_terms = [term for term, *_ in kt_here.rising(4, min_total=10)] or top_terms[:4]
            options = list(dict.fromkeys(default_terms + top_terms))
            cmp_terms = st.multiselect(t("Terms"), options, default=default_terms, key="cmp_terms")
        basis = t("Title only (abstract coverage below 60% in at least one conference)." if text_mode == "title"
                  else "Phrase in the title or at least twice in the abstract.")
        details = " · ".join(f"{name} {c:.1%}" if c is not None else f"{name} —" for name, c in coverage.items())
        st.markdown(
            f'<p class="pt-method-note"><b>{escape(t("Comparison basis"))}</b>'
            f'{escape(basis)} {escape(t("Missing editions remain missing."))} '
            f'{escape(t("Only conferences with cached data are available."))}<br>'
            f'{escape(t("Abstract coverage"))} · {escape(details)}</p>', unsafe_allow_html=True,
        )
        if others and cmp_terms:
            trends = {display_name: kt_here}
            for name, source in sources.items():
                trends[name] = cached_keywords(*source, years, text_mode, (2, 3), extra_stop, "topical", True)
            df = pd.DataFrame(compare.term_shares(trends, cmp_terms, years=list(range(years[0], years[1] + 1))))
            names = list(trends)
            yrs = sorted(df["year"].unique().tolist())
            cols = st.columns(2)
            for i, term in enumerate(cmp_terms):
                rows_t = [{"name": r["conference"], "year": r["year"], "share": r["share"], "papers": r["papers"]} for r in df[df["term"] == term].to_dict("records")]
                with cols[i % 2]:
                    vl(charts.multi_line(rows_t, names, yrs, title=term), key=f"cmp-{term}")
            source_line()
            wide = df.pivot(index=["term", "conference"], columns="year", values="share").reset_index()
            wide.columns = [str(c) for c in wide.columns]
            ycols = [c for c in wide.columns if c.isdigit()]
            html_table(wide, pct=ycols)
            common = compare.shared_risers(trends, k=12, years=years)
            if common:
                h2("Rising everywhere")
                html_table(pd.DataFrame([{"term": t, **{n: d for n, d in ds.items()}} for t, ds in common]), pct=names, signed=names)
                note("Terms whose share rose in every selected conference, ranked by their smallest gain.")
        elif not others:
            st.info(t("Fetch another preset conference to enable comparison."))

    if section == "papers":
        size_mb = corpus_path(slug).stat().st_size / 1e6
        section_head("Papers & export", "Search titles and abstracts within the selected period, then sort or export the current results.")
        with st.container(key="explore_controls"):
            paper_search, paper_order = st.columns([3, 1.5], vertical_alignment="bottom")
            paper_query = paper_search.text_input(t("Search paper titles and abstracts"), type="search", placeholder=t("Type a phrase, method or application"), key="paper_filter")
            sort_papers = paper_order.segmented_control(t("Sort papers"), ["newest", "cited"], default="newest", format_func=t, key="paper_sort") or "newest"
        needle = paper_query.strip().lower()
        matching = [rec for rec in recs if not needle or needle in f"{rec.get('title') or ''} {rec.get('abstract') or ''}".lower()]
        listing = pd.DataFrame(
            [{"year": rec.get("publication_year"), "title": rec.get("title"), "citations": rec.get("cited_by_count", 0), "doi": rec.get("doi")} for rec in matching],
            columns=["year", "title", "citations", "doi"],
        )
        listing = listing.sort_values(["citations", "year"], ascending=[False, False]) if sort_papers == "cited" else listing.sort_values(["year", "citations"], ascending=[False, False])
        figure_head("Papers in the current result", t("{count:,} papers; sortable and scrollable", count=len(listing)))
        st.dataframe(listing, hide_index=True, width="stretch", height=480,
                     column_config={**{c: field_label(c, LANG) for c in ("year", "title", "citations")}, "doi": st.column_config.LinkColumn(t("doi"))})
        h2("Export")
        note(t('Full corpus: {path} ({size:.0f} MB). Current-result export follows the selected period and paper search.', path=f'<span class="mono">{escape(str(corpus_path(slug)))}</span>', size=size_mb))
        # Downloads are generated on click (callables), so large corpora are never pushed to the browser on every rerun.
        d0, d1, d2, d3 = st.columns(4)
        d0.download_button(t("Current results (CSV)"), frames.csv_text(listing), file_name=f"{slug}_{years[0]}-{years[1]}_papers.csv", mime="text/csv", key="dl_results")
        d1.download_button(t("Full corpus (JSONL)"), lambda: corpus_path(slug).read_bytes(), file_name=f"{slug}.jsonl", mime="application/jsonl", key="dl_corpus")
        d2.download_button(
            t("Keyword table (CSV)"),
            lambda: (lambda kt: frames.csv_text(frames.keyword_table(kt, kt.top_terms(200))))(cached_keywords(path, mtime, years, "title+abstract" if cov_y["abstracts"].sum() / max(len(recs), 1) >= 0.6 else "title", (2, 3), extra_stop)),
            file_name=f"{slug}_keywords.csv", mime="text/csv", key="dl_keywords",
        )
        d3.download_button(
            t("Institution ranking (CSV)"),
            lambda: (lambda rk: frames.csv_text(frames.ranking_table(rk, rk.top(200))))(cached_ranking(path, mtime, years, "institution", True)),
            file_name=f"{slug}_institutions.csv", mime="text/csv", key="dl_institutions",
        )
