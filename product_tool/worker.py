"""Bounded background worker for LG official regions, the trusted LG
supplier (Sulpak), the HyperX official adapter (Stage 14), the Samsung
official adapter (Stage 26), and the DNS
dealer fallback (available for any brand/category, per explicit user
authorization -- Stage 11.3/11.4)."""
from __future__ import annotations
import argparse, json, logging, os, re, time
from contextlib import contextmanager,ExitStack
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
from . import bosch_pipeline, card_evidence, discovery_trace, jobs, lg_discovery_pipeline, samsung_pipeline, lenovo_pipeline
from .adapters.common import ProductDocument, SourceDocument
from .adapters.dns import DnsAdapter
from .adapters.bosch_home import BoschHomeAdapter
from .adapters.hyperx import HyperXAdapter
from .adapters.lg import LGAdapter, LGRUAdapter, _augment_with_browser_search, lg_article_components, lg_base_model, normalize_lg_sku
from .adapters.lg_global import LGGlobalAdapter
from .lg_identity import source_relation, structured_sales_relation
from .adapters.lg_policy import default_lg_adapters
from .adapters.lg_support import LGSupportAdapter, is_official_support_url, observed_product_support_urls
from .adapters.samsung_source import default_samsung_adapter
from .fetch_history import latest_source_snapshot, record_fetch_attempt, save_source_snapshot
from .readiness import DEALER_CONFIRMED_LEVELS, DEALER_KEYS, OFFICIAL_KEYS, card_readiness, readiness_text
from .adapters.sulpak import SulpakAdapter

LOGGER=logging.getLogger(__name__)
PROJECT_DIR=Path(__file__).resolve().parents[1]
TOTAL_BUDGET_SECONDS=60
# Stage 43: was 20s; a row whose sitemap lookup does not reach full_sku now also gets one bounded LG
# site-search attempt (adapters/lg_browser_search.py) inside this same window -- a real browser render
# takes a few seconds per query, so the shared KZ+RU budget needed room for it. Rows the sitemap already
# resolves to full_sku are unaffected: find_source() returns before this budget is ever pressured.
OFFICIAL_BUDGET_SECONDS=45
FALLBACK_BUDGET_SECONDS=30
DNS_BUDGET_SECONDS=10
# Brand labels (case-folded) that select an adapter branch in run_once(). Exposed
# so the offline coverage planner reads the real dispatch table instead of a copy.
LG_BRAND_ALIASES=frozenset({"lg","lg electronics","лджи","элджи"})
HYPERX_BRAND_ALIASES=frozenset({"hyperx"})
BOSCH_HOME_BRAND_ALIASES=frozenset({"bosch"})
SAMSUNG_BRAND_ALIASES=frozenset({"samsung","samsung electronics","самсунг"})

def _save(database, product_id, document, stages):
    jobs.save_source_document(database,product_id,document,update_description=2 in stages,update_attributes=3 in stages,update_photos=4 in stages)


def _save_lg_support_relation(database: Path, product_id: int, document: SourceDocument) -> None:
    """Keep an exact support page when a later manual lookup lands on a sibling."""
    previous = next(
        (page for page in jobs.get_source_pages(database, product_id)
         if page["source_key"] == document.source_key), None,
    )
    if previous and previous["match_level"] == "full_sku" and document.match_level != "full_sku":
        candidate_key = document.source_key + "_candidate"
        attempt_id = record_fetch_attempt(
            database, product_id, candidate_key, status="success",
            requested_url=document.url, final_url=document.url,
        )
        save_source_snapshot(
            database, product_id, candidate_key, attempt_id,
            source_url=document.url, content=document.html,
            extracted={"found_model": document.found_model,
                       "match_level": document.match_level, "evidence": document.evidence},
        )
        return
    jobs.save_source_document(
        database, product_id, document,
        update_description=False, update_attributes=False, update_photos=False,
    )

def _model_tokens_from_name(name: str) -> list[str]:
    """Latin-script tokens from the catalog name (e.g. 'QuadCast', '2S',
    'Black' out of 'Микрофон для пк игровой QuadCast 2S Black') -- this
    catalog's convention keeps model/variant words in Latin script inside
    otherwise-Cyrillic descriptive names."""
    return [tok for tok in re.findall(r"[A-Za-z0-9]+", name or "") if len(tok) >= 2]


def _effective_product_name(product: dict) -> str:
    """Older imports sometimes put a descriptive name in 'alternate_code'."""
    name = (product.get("discovery_name") or product.get("name") or "").strip()
    alternate = (product.get("alternate_code") or "").strip()
    if name:
        return name
    if len(alternate.split()) >= 2 and re.search(r"[А-Яа-яЁё]", alternate):
        return alternate
    return ""


def _lg_model_candidates_from_name(name: str, article: str) -> tuple[str, ...]:
    """A shorter code printed in the name may locate a page, never prove its variant."""
    components = lg_article_components(article)
    models = []
    for candidate in re.findall(r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9-]{3,})(?![A-Za-z0-9])", name or ""):
        code = candidate.upper()
        if re.search(r"[A-Z]", code) and re.search(r"\d", code) and any(part.startswith(code) for part in components):
            models.append(code)
    return tuple(dict.fromkeys(models))

def _compute_missing_fields(database, product_id, stages: list[int]) -> list[str]:
    """Concrete, per-row check of which categories the job actually
    requested (stages) still have zero data from any source already saved
    for this product -- never a hardcoded assumption. Called AFTER any
    official/Sulpak stage-1 processing for this same run, so a field
    those already found is correctly excluded before DNS is even asked
    about it, and re-running the job for a row that has since been filled
    (by any source) stops asking about that field."""
    missing = []
    if 3 in stages and not jobs.get_facts(database, product_id):
        missing.append("характеристики")
    if 4 in stages and not jobs.get_photo_candidates(database, product_id, include_excluded=False):
        missing.append("фото")
    if 6 in stages and not jobs.get_documents(database, product_id):
        missing.append("инструкция")
    return missing

def _save_dns_documents(database, product_id, dns_documents: list[dict]) -> None:
    jobs.save_documents(database, product_id, "dns", [
        ProductDocument(
            title=d["title"], language=d["language"], document_date="", size="",
            direct_url=d["direct_url"], source_url=d["source_url"],
            product_model=d["product_model"], support_model=d["support_model"],
            relation_url=d["relation_url"], primary=bool(d.get("primary", False)),
        )
        for d in dns_documents
    ])

def _has_retained_documents(database: Path, product_id: int, source_key: str) -> bool:
    """A prior verified document remains tied to the same saved source page."""
    page = next((item for item in jobs.get_source_pages(database, product_id)
                 if item["source_key"] == source_key), None)
    return bool(page and page["url"] and not page["error"]
                and any(item["source_key"] == source_key
                        and item["relation_url"] == page["url"]
                        for item in jobs.get_documents(database, product_id)))


def run_once(
    database: Path, adapter_factory=None, *,
    clock: Callable[[],float]=time.monotonic,
    dns_adapter_factory: Callable[[], DnsAdapter] | None = None,
    hyperx_adapter_factory: Callable[[], HyperXAdapter] | None = None,
    samsung_adapter_factory: Callable[[], object] | None = None,
    bosch_adapter_factory: Callable[[], BoschHomeAdapter] | None = None,
    lg_support_adapter_factory: Callable[[], LGSupportAdapter] | None = None,
    lg_global_adapter_factory: Callable[[], LGGlobalAdapter] | None = None,
    lg_sitemap_discovery_factory: Callable[[], object] | None = None,
    lenovo_adapter_factory: Callable[[], object] | None = None,
    jbl_adapter_factory: Callable[[], object] | None = None,
    apple_adapter_factory: Callable[[], object] | None = None,
    playstation_adapter_factory: Callable[[], object] | None = None,
    xbox_adapter_factory: Callable[[], object] | None = None,
    razer_adapter_factory: Callable[[], object] | None = None,
    xiaomi_adapter_factory: Callable[[], object] | None = None,
    dreame_adapter_factory: Callable[[], object] | None = None,
    electrolux_adapter_factory: Callable[[], object] | None = None,
) -> bool:
    job=jobs.claim_next(database)
    if job is None: return False
    job_id,product_id=job["id"],job["product_id"]
    from .job_progress import CURRENT
    CURRENT.set((database,job_id))
    lg_browser_search = None  # Stage 43: initialized before every early return so the closing finally below is always safe
    try:
        product=jobs.get_product(database,product_id)
        if not product:
            jobs.finish(database,job_id,"error","Подтверждённый товар не найден."); return True
        discovery_trace.initialize(database)
        def runtime_trace(event, **fields):
            from datetime import datetime, timezone
            discovery_trace.record(database,job_id,product_id,dict(timestamp=datetime.now(timezone.utc).isoformat(),event=event,**fields))
        from .runtime_diagnostics import runtime_identity
        runtime_trace('production_dispatch',runtime=runtime_identity(),brand=product.get('brand',''),name=product.get('name',''),
                      input_article=product.get('input_search_code',product.get('search_code','')),
                      effective_article=product.get('search_code',''),fallback=product.get('alternate_code',''),stages=job['stages'])
        if product.get('input_resolution'):
            runtime_trace('input_search_resolution',**product['input_resolution'])
            jobs.progress(database,job_id,1,'Поиск: '+product['input_resolution']['reason']+' → '+product['search_code'])
        if product.get('input_interpretation'):
            runtime_trace('input_interpretation',interpretation=product['input_interpretation'],queries=product['search_queries'],
                          discovery_name=product['discovery_name'],supplier_article=product['supplier_article'])
        from .xiaomi_identity import BRANDS as XIAOMI_BRANDS
        if product['brand'].strip().casefold() == 'electrolux':
            from . import electrolux_pipeline
            electrolux_pipeline.run_job(database,job_id,product_id,product,stages=job['stages'],adapter_factory=electrolux_adapter_factory,dns_adapter_factory=dns_adapter_factory,clock=clock)
            return True
        if product['brand'].strip().casefold() == 'dreame':
            from . import xiaomi_pipeline
            from .adapters.dreame import DreameAdapter
            factory=dreame_adapter_factory or (lambda:DreameAdapter(clock=clock,fetch_log_path=Path(database).parent/'dreame_fetch_log.json'))
            xiaomi_pipeline.run_job(database,job_id,product_id,product,stages=job['stages'],adapter_factory=factory,dns_adapter_factory=dns_adapter_factory,clock=clock,family='dreame')
            return True
        if product['brand'].strip().casefold() in XIAOMI_BRANDS:
            from . import xiaomi_pipeline
            xiaomi_pipeline.run_job(database,job_id,product_id,product,stages=job['stages'],adapter_factory=xiaomi_adapter_factory,dns_adapter_factory=dns_adapter_factory,clock=clock)
            return True
        if product['brand'].strip().casefold() == 'razer':
            from . import razer_pipeline
            razer_pipeline.run_job(database,job_id,product_id,product,stages=job['stages'],adapter_factory=razer_adapter_factory,dns_adapter_factory=dns_adapter_factory,clock=clock)
            return True
        from .xbox_identity import BRANDS as XBOX_BRANDS
        if product['brand'].strip().casefold() in XBOX_BRANDS:
            from . import xbox_pipeline
            xbox_pipeline.run_job(database,job_id,product_id,product,stages=job['stages'],adapter_factory=xbox_adapter_factory,dns_adapter_factory=dns_adapter_factory,clock=clock)
            return True
        from .playstation_identity import BRANDS as PLAYSTATION_BRANDS
        if product["brand"].strip().casefold() in PLAYSTATION_BRANDS:
            from . import playstation_pipeline
            playstation_pipeline.run_job(database,job_id,product_id,product,stages=job["stages"],adapter_factory=playstation_adapter_factory,dns_adapter_factory=dns_adapter_factory,clock=clock)
            return True
        if product["brand"].strip().casefold() in BOSCH_HOME_BRAND_ALIASES:
            bosch_pipeline.run_job(database, job_id, product_id, product, stages=job["stages"],
                                   adapter_factory=bosch_adapter_factory,
                                   dns_adapter_factory=dns_adapter_factory, clock=clock)
            return True
        if product["brand"].strip().casefold() == "apple":
            from . import apple_pipeline
            apple_pipeline.run_job(database, job_id, product_id, product, stages=job["stages"], adapter_factory=apple_adapter_factory, dns_adapter_factory=dns_adapter_factory, clock=clock)
            return True
        if product["brand"].strip().casefold() == "lenovo":
            lenovo_pipeline.run_job(database, job_id, product_id, product, stages=job["stages"],
                                    adapter_factory=lenovo_adapter_factory,
                                    dns_adapter_factory=dns_adapter_factory, clock=clock)
            return True
        if product["brand"].strip().casefold() == "jbl":
            from . import jbl_pipeline
            jbl_pipeline.run_job(database, job_id, product_id, product, stages=job["stages"],
                adapter_factory=jbl_adapter_factory, dns_adapter_factory=dns_adapter_factory, clock=clock)
            return True
        is_lg = product["brand"].strip().casefold() in LG_BRAND_ALIASES
        is_hyperx = product["brand"].strip().casefold() in HYPERX_BRAND_ALIASES
        is_samsung = product["brand"].strip().casefold() in SAMSUNG_BRAND_ALIASES
        effective_name = _effective_product_name(product)
        start=clock(); total_deadline=start+TOTAL_BUDGET_SECONDS; stages=job["stages"]
        official_docs: list[SourceDocument] = []
        lg_ru = None
        lg_support = support_doc = None
        lg_browser_search = None
        base = ""
        hyperx_doc = None
        samsung_doc = samsung = samsung_code = samsung_budget = None

        if is_lg:
            full=normalize_lg_sku(product["search_code"]); base=lg_base_model(full)
            components=lg_article_components(full)
            name_models=_lg_model_candidates_from_name(effective_name,full)
            if product.get('input_interpretation'):
                name_models=tuple(dict.fromkeys((*product['input_interpretation']['model_candidates'],*name_models)))
            detail=(f"Комплект из {', '.join(components)}; общая модель {base}. Страница одной модели не подтверждает весь комплект."
                    if len(components)>1 else f"Полный артикул {full}; базовая модель {base}.")
            jobs.progress(database,job_id,1,f"LG: {detail}")
            if adapter_factory:
                supplied=tuple(adapter_factory())
                if len(supplied)==2: lg_kz,sulpak=supplied; lg_ru=None
                elif len(supplied)==3: lg_kz,lg_ru,sulpak=supplied
                else: lg_kz,lg_ru,sulpak,lg_browser_search=supplied  # Stage 43: optional 4th element, adapters.lg_browser_search.LGBrowserSearch
            else:
                lg_kz,lg_ru,sulpak,lg_browser_search=default_lg_adapters(database.parent,clock=clock)
            if lg_browser_search is not None and hasattr(lg_browser_search, "trace_callback"):
                discovery_trace.initialize(database)
                lg_browser_search.trace_callback = lambda event: discovery_trace.record(
                    database, job_id, product_id, event)
            runtime_trace('lg_adapter_selected',effective_article=full,base_model=base,name_models=name_models,
                          adapters=[type(x).__name__ for x in (lg_kz,lg_ru) if x is not None],
                          injected_factory=bool(adapter_factory))
            google_support_urls = ()
            official_deadline=min(total_deadline,start+OFFICIAL_BUDGET_SECONDS)
            regional_deadline = min(official_deadline, start + 30)
            sitemap_outcome = lg_discovery_pipeline.SitemapFallbackOutcome(stop_reason="official_sitemap_not_run")
            web_stop = "external_search_not_run"
            for adapter in (lg_kz,lg_ru):
                if adapter is None: continue
                if isinstance(adapter,(LGAdapter,LGRUAdapter)):
                    adapter.trace_callback=lambda event:runtime_trace(event['event'],**{k:v for k,v in event.items() if k!='event'})
                    if product.get('model'):adapter.input_model=product['model']
                runtime_trace('lg_discovery_start',provider=adapter.source_key,query=full,base_model=base)
                if clock()>=regional_deadline:
                    doc=SourceDocument(adapter.source_key,adapter.site_name,"",error="Регион не проверен: исчерпан бюджет регионального поиска.")
                elif isinstance(adapter,(LGAdapter,LGRUAdapter)):
                    doc=adapter.find_source(full,deadline=regional_deadline,fallback_models=name_models, support_search=False)
                else: doc=adapter.find_source(full,deadline=regional_deadline)
                official_docs.append(doc); _save(database,product_id,doc,stages)
                runtime_trace('lg_discovery_end',provider=adapter.source_key,query=full,url=doc.url,
                              region=adapter.source_key.removeprefix("lg_"), candidate_type="product",
                              identity=doc.match_level,reason=doc.error or doc.evidence,specs=len(doc.attributes),photos=len(doc.photo_candidates),
                              accepted=not doc.error and doc.match_level in {'full_sku','base_model'})
                jobs.progress(database,job_id,1,f"{doc.site_name}: {doc.match_level}. {doc.error or doc.evidence}",level="warning" if doc.error or doc.match_level not in {"full_sku","base_model"} else "info",source_url=doc.url)
            # A validated KZ/RU page short-circuits every fallback. Otherwise
            # use LG's own advertised sitemaps before public web search.
            exact_current = any(doc.match_level == "full_sku" and not doc.error
                                and doc.source_key in {"lg_kz", "lg_ru"}
                                for doc in official_docs)
            exact_saved = any(page["source_key"] in {"lg_kz", "lg_ru", "lg_global"}
                              and page["match_level"] == "full_sku"
                              and page["url"] and not page["error"]
                              for page in jobs.get_source_pages(database, product_id))
            can_fallback = not (exact_current or exact_saved) and clock() < official_deadline
            runtime_trace('lg_fallback_gate',accepted=can_fallback,exact_current=exact_current,exact_saved=exact_saved,
                          reason='Exact official PDP already verified' if exact_current or exact_saved else 'Official miss; remaining budget checked',
                          remaining_seconds=max(0,official_deadline-clock()))
            if can_fallback:
                global_adapter = ((lg_global_adapter_factory or
                                   (lambda: LGGlobalAdapter(lg_kz.http, clock=clock)))()
                                  if (lg_global_adapter_factory is not None or
                                      isinstance(lg_kz, LGAdapter)) else None)
                sitemap = None
                if lg_sitemap_discovery_factory is not None:
                    sitemap = lg_sitemap_discovery_factory()
                elif isinstance(lg_kz, LGAdapter):
                    from .lg_sitemap_discovery import LGOfficialSitemapDiscovery
                    discovery_trace.initialize(database)
                    sitemap = LGOfficialSitemapDiscovery(
                        lg_kz.http, Path(database).parent / "lg_sitemap_cache", clock=clock,
                        trace_callback=lambda event: discovery_trace.record(
                            database, job_id, product_id, event))
                sitemap_outcome = lg_discovery_pipeline.run_sitemap_fallback(
                    database, job_id, product_id, full, sitemap, kz=lg_kz, ru=lg_ru,
                    global_adapter=global_adapter, deadline=official_deadline,
                    stages=stages, clock=clock)
                if sitemap_outcome.product_document is not None:
                    doc = sitemap_outcome.product_document
                    official_docs.append(doc)
                    jobs.progress(database, job_id, 1,
                                  f"{doc.site_name} (official sitemap PDP verified): {doc.match_level}. {doc.evidence}",
                                  source_url=doc.url)
                    if lg_browser_search is not None and hasattr(lg_browser_search, "_trace"):
                        lg_browser_search._trace(event="provider_skip", provider="external_search",
                                                 query="", decision="skipped",
                                                 reason="exact_official_sitemap_product_page_found")
                else:
                    # Give the official support search its own slice before public search.
                    support_search_deadline = min(total_deadline - DNS_BUDGET_SECONDS,
                                                  max(official_deadline - 6, clock() + 4))
                    for index, doc in enumerate(official_docs):
                        adapter = lg_kz if doc.source_key == "lg_kz" else lg_ru
                        if (not isinstance(adapter, (LGAdapter, LGRUAdapter)) or adapter.browser_search is None
                                or clock() >= support_search_deadline):
                            continue
                        augmented = _augment_with_browser_search(
                            doc, adapter, full, base, support_search_deadline,
                            region=doc.source_key.removeprefix("lg_"))
                        if augmented.evidence != doc.evidence:
                            official_docs[index] = augmented
                            _save(database, product_id, augmented, stages)
                if (sitemap_outcome.product_document is None and lg_browser_search is not None
                        and hasattr(lg_browser_search, "search_google")):
                    web_outcome = lg_discovery_pipeline.run_web_fallback(
                        database, job_id, product_id, full, effective_name,
                        lg_browser_search, kz=lg_kz, ru=lg_ru,
                        global_adapter=global_adapter, deadline=official_deadline,
                        stages=stages, clock=clock)
                    google_support_urls = web_outcome.support_urls
                    web_stop = web_outcome.stop_reason or "exact_product_identity"
                    if web_outcome.product_document is not None:
                        doc = web_outcome.product_document
                        official_docs.append(doc)
                        jobs.progress(database, job_id, 1,
                                      f"{doc.site_name} (web candidate verified on page): {doc.match_level}. {doc.evidence}",
                                      source_url=doc.url,
                                      level="info" if doc.match_level == "full_sku" else "warning")
                    if web_outcome.stop_reason:
                        jobs.progress(database, job_id, 1,
                                      "LG web search fallback stopped: " + web_outcome.stop_reason,
                                      level="warning")
            elif lg_browser_search is not None and hasattr(lg_browser_search, "_trace"):
                saved_regional = any(page["source_key"] in {"lg_kz", "lg_ru"}
                                     and page["match_level"] == "full_sku" and page["url"]
                                     and not page["error"]
                                     for page in jobs.get_source_pages(database, product_id))
                reason = ("exact_kz_ru_product_page_present" if exact_current or saved_regional else
                          "exact_official_global_product_page_present" if exact_saved else
                          "official_deadline_exhausted")
                for provider in ("lg_sitemap", "external_search"):
                    lg_browser_search._trace(event="provider_skip", provider=provider,
                                             query="", decision="skipped", reason=reason)
            # Reuse observed URLs already saved for this row and content-tied hits
            # from the existing LG browser search. No per-SKU URL table or new discovery.
            saved_support = [page for page in jobs.get_source_pages(database, product_id)
                             if page["source_key"] in {"lg_kz_support", "lg_ru_support", "lg_global_support"}
                             and is_official_support_url(page["url"])]
            observed_support = []
            # An injected product adapter may be a fully offline test double.
            # Never add a new live support fetch behind that double unless the
            # caller also supplied a support adapter. Production uses both.
            if adapter_factory is None or lg_support_adapter_factory is not None:
                for page in jobs.get_source_pages(database, product_id):
                    if page["source_key"] not in OFFICIAL_KEYS or not page["url"] or page["error"]:
                        continue
                    snapshot = latest_source_snapshot(database, product_id, page["source_key"])
                    if snapshot and snapshot["source_url"] == page["url"] and snapshot["content"]:
                        observed_support.extend(observed_product_support_urls(snapshot["content"], page["url"]))
            support_urls = tuple(dict.fromkeys(
                [page["url"] for page in saved_support] + observed_support + list(sitemap_outcome.support_urls)
                + list(google_support_urls)
                + [url for adapter in (lg_kz, lg_ru) if adapter is not None
                   for url in getattr(adapter, "support_candidate_urls", ()) if is_official_support_url(url)]
            ))
            if support_urls or lg_support_adapter_factory:
                support_pages = {}
                support_payloads = {}
                for page in saved_support:
                    snapshot = latest_source_snapshot(database, product_id, page["source_key"])
                    if snapshot and snapshot["source_url"] == page["url"] and snapshot["content"]:
                        support_pages[page["url"]] = snapshot["content"]
                    api_snapshot = latest_source_snapshot(database, product_id, page["source_key"] + "_api")
                    if api_snapshot and api_snapshot["extracted"].get("support_url") == page["url"]:
                        try:
                            support_payloads[page["url"]] = json.loads(api_snapshot["content"])
                        except (ValueError, TypeError):
                            pass
                support_pages.update({url: html for adapter in (lg_kz, lg_ru) if adapter is not None
                                      for url, html in getattr(adapter, "support_candidate_pages", {}).items()})
                lg_support=(lg_support_adapter_factory or (lambda: LGSupportAdapter(
                    log_path=database.parent / "lg_fetch_log.json", clock=clock,
                    candidate_urls=support_urls, candidate_pages=support_pages,
                    candidate_payloads=support_payloads)))()
                if lg_support_adapter_factory:
                    lg_support.candidate_urls = support_urls
                    lg_support.candidate_pages = {**support_pages, **lg_support.candidate_pages}
                    lg_support.candidate_payloads = {**support_payloads, **lg_support.candidate_payloads}
                if lg_browser_search is not None and hasattr(lg_browser_search, "_trace") and hasattr(lg_support, "decision_callback"):
                    def trace_support(url, final_url, identity, decision, reason, opened):
                        parsed = urlsplit(url)
                        lg_browser_search._trace(
                            event="decision", provider="lg_support_page", query="",
                            position=0, title="", snippet="", url=url, final_url=final_url,
                            domain=parsed.hostname or "", region=parsed.path.split("/")[1],
                            candidate_type="support", opened=opened, decision=decision,
                            reason=reason, identity=identity,
                        )
                    lg_support.decision_callback = trace_support
                support_doc=lg_support.find_source(full,deadline=total_deadline - DNS_BUDGET_SECONDS)
                if support_doc.url:
                    official_docs.append(support_doc)
                    if not support_doc.error:
                        _save_lg_support_relation(database, product_id, support_doc)
                    jobs.progress(database,job_id,1,f"{support_doc.site_name}: {support_doc.match_level}. {support_doc.error or support_doc.evidence}",
                                  level="info" if support_doc.match_level=="full_sku" else "warning",source_url=support_doc.url)
            # The LG-only supplier fallback (Sulpak) -- unchanged scope, per standing instructions.
            fallback_deadline=min(total_deadline,clock()+FALLBACK_BUDGET_SECONDS)
            if clock()>=fallback_deadline:
                doc=SourceDocument(sulpak.source_key,sulpak.site_name,"",error="Источник не проверен: исчерпан 30-секундный бюджет fallback.")
            else: doc=sulpak.find_source(full,deadline=fallback_deadline)
            _save(database,product_id,doc,stages)
            jobs.progress(database,job_id,1,f"{doc.site_name}: {doc.match_level}. {doc.error or doc.evidence}",level="warning" if doc.error or doc.match_level!="full_sku" else "info",source_url=doc.url)
            dns_query = full
        elif is_hyperx:
            # HyperX (Stage 14): a single official adapter, no regional
            # split, no supplier fallback -- KNOWN_URLS is empty in
            # production (no real per-SKU URL is human-verified yet), so
            # this is a genuine no-op except for rows a human has supplied
            # a verified URL for, exactly like DNS's own KNOWN_URLS.
            hyperx_code = (product["search_code"] or "").strip().upper()
            # Stage 16: the default factory colocates the persisted fetch
            # log with whatever jobs database this run uses, so a host
            # stop (403/429/challenge) survives a fresh worker.run_once()
            # call, not just this one's lifetime -- see adapters/hyperx.py
            # and adapters/policy_fetch.py.
            hyperx = (hyperx_adapter_factory or (
                lambda: HyperXAdapter(clock=clock, fetch_log_path=database.parent / "hyperx_fetch_log.json", discovery_enabled=True)
            ))()
            if getattr(hyperx,'discovery_enabled',False):
                discovery_trace.initialize(database)
                hyperx.trace_callback=lambda e:discovery_trace.record(database,job_id,product_id,e)
            hyperx_deadline = min(total_deadline, start+OFFICIAL_BUDGET_SECONDS)
            if clock()>=hyperx_deadline:
                hyperx_doc=SourceDocument(hyperx.source_key,hyperx.site_name,"",error="Товар не проверен: исчерпан общий 20-секундный бюджет официального поиска.")
            else:
                hyperx_doc=hyperx.find_source(hyperx_code,deadline=hyperx_deadline,**({'name':product['name'],'category':product['category']} if getattr(hyperx,'discovery_enabled',False) else {}))
            had_photos=any(p['source_key']=='hyperx' for p in jobs.get_photo_candidates(database,product_id))
            official_docs.append(hyperx_doc); _save(database,product_id,hyperx_doc,stages)
            if getattr(hyperx,'discovery_enabled',False):
                ev=hyperx.reports.get(hyperx_code,{})
                previous_hyperx=card_evidence.load(database,product_id,'hyperx') or {}
                if previous_hyperx.get('manual_status')=='Проверена':
                    ev['previous_manual_evidence']={k:previous_hyperx[k] for k in ('manual_status','manuals','manual_checks','manual_reason') if k in previous_hyperx}
                if previous_hyperx.get('byte_verified_gallery'):
                    ev['byte_verified_gallery']=previous_hyperx['byte_verified_gallery']
                card_evidence.save(database,product_id,'hyperx',ev)
                if 4 in stages and not had_photos and ev.get('exact_photo_assets'):
                    jobs.set_photo_selection(database,product_id,ev['exact_photo_assets'],mode='exact')
            jobs.progress(
                database,job_id,1,f"{hyperx_doc.site_name}: {hyperx_doc.match_level}. {hyperx_doc.error or hyperx_doc.evidence}",
                level="warning" if hyperx_doc.error or hyperx_doc.match_level!="exact_variant" else "info",
                source_url=hyperx_doc.url,
            )
            dns_query = hyperx_code
        elif is_samsung:
            # Samsung (Stage 26): one official adapter (samsung.com/kz_ru) on the observed routes only, every request through the policy session (a persisted
            # log of stops, a per-row request budget). The stages themselves live in samsung_pipeline.py; the instruction stage runs BEFORE the dealer fallback
            # so the dealer is asked only about what is still missing. The dealer gets no values into the card unless its match is exact model AND variant.
            samsung = (samsung_adapter_factory or (lambda: default_samsung_adapter(database.parent, clock=clock)))()
            samsung_code = (product["search_code"] or "").strip().upper()
            samsung_budget = samsung_pipeline.new_budget(product_id)
            samsung_doc = samsung_pipeline.official_stage(database, job_id, product_id, product, samsung, samsung_code, stages=stages, deadline=min(total_deadline, start+OFFICIAL_BUDGET_SECONDS), clock=clock, budget=samsung_budget, documents_deadline=total_deadline)
            official_docs.append(samsung_doc)
            if 6 in stages:
                samsung_pipeline.documents_stage(database, job_id, product_id, samsung, samsung_doc, samsung_code, deadline=total_deadline, budget=samsung_budget)
            dns_query = samsung_code
        else:
            # No official adapter exists yet for this brand in the production
            # pipeline. adapter_factory (the LG 2/3-tuple convention) is
            # intentionally never invoked here -- the Sulpak fallback stays LG-only.
            jobs.progress(database,job_id,1,f"Бренд «{product['brand']}» вне конвейера официальных источников; проверяем только резервный источник DNS.")
            dns_query = (product["search_code"] or "").strip().upper()

        # DNS dealer fallback -- available for ANY brand/category (explicit
        # user authorization, Stage 11.3/11.4), always checked AFTER whatever
        # official/Sulpak stage above ran, never before. It only ever
        # acts on a pre-verified URL (adapters/dns.py KNOWN_URLS/KNOWN_DOCUMENT_URLS)
        # -- there is no discovery/crawl method, so this is a genuine no-op
        # for every catalog row except the ones explicitly seeded there.
        dns_model_tokens = _model_tokens_from_name(effective_name)
        dns_missing_fields = samsung_pipeline.dealer_missing_fields(database, product_id, stages) if is_samsung else _compute_missing_fields(database, product_id, stages)
        dns = (dns_adapter_factory or (lambda: DnsAdapter(clock=clock, fetch_log_path=database.parent / "dns_fetch_log.json")))()
        dns_deadline = min(total_deadline, clock()+DNS_BUDGET_SECONDS)
        dns_doc = dns.find_source(
            dns_query, deadline=dns_deadline, model_tokens=dns_model_tokens,
            brand=product["brand"], name=effective_name, missing_fields=dns_missing_fields,
        )
        if is_samsung: dns_doc=samsung_pipeline.gate_dealer(dns_doc)
        _save(database,product_id,dns_doc,stages)
        if is_samsung: samsung_pipeline.dealer_check(database,product_id,dns_doc)
        jobs.progress(
            database,job_id,1,
            f"{dns_doc.site_name} (дилер, резервный источник): {dns_doc.match_level}. {dns_doc.error or dns_doc.evidence}",
            level="warning" if dns_doc.error or dns_doc.match_level!="model_and_code_confirmed" else "info",
            source_url=dns_doc.url,
        )

        if 3 in stages:
            jobs.progress(database,job_id,3,"Нормализуем и сравниваем характеристики."); jobs.resolve_product(database,product_id)

        if 6 in stages:
            jobs.progress(database,job_id,6,"Проверяем инструкции.")
            if is_lg:
                ru=next((x for x in official_docs if x.source_key=="lg_ru"),None)
                if ru and lg_ru and ru.url and not ru.error and clock()<total_deadline:
                    documents,error=lg_ru.find_documents(ru,base,deadline=total_deadline)
                    report = lg_ru.reports[-1] if getattr(lg_ru, "reports", None) else {}
                    if report.get("_support_html") and report.get("support_page_url"):
                        printed = report.get("support_page_sales_code", "")
                        relation = structured_sales_relation(full, printed)
                        level = ("full_sku" if relation == "exact" else
                                 "base_model" if relation in {"family_of", "regional_variant_of"} else "unknown")
                        support_source = SourceDocument(
                            "lg_ru_support", "LG RU support", report["support_page_url"],
                            found_model=printed, match_level=level,
                            evidence=f"Support page printed sales code: {printed or 'none'}; relation: {relation}.",
                            html=report["_support_html"],
                        )
                        _save_lg_support_relation(database, product_id, support_source)
                    retry_failed = (report.get("outcome") == "support_page_unreachable"
                                    or any(item.get("state") == "candidate_link_unreachable"
                                           for item in report.get("files", [])))
                    retained = _has_retained_documents(database, product_id, "lg_ru")
                    if documents or not retained:
                        jobs.save_documents(database,product_id,"lg_ru",documents)
                    russian=sum(1 for d in documents if d.language=="Русский")
                    message=(f"Инструкций подтверждено по содержимому: {len(documents)}; русских: {russian}."+("" if russian else " "+error)) if documents else (
                        "Ранее проверенная инструкция сохранена; новая попытка: " + error if retained else error)
                    if getattr(lg_ru, "reports", None) and not russian:
                        files = lg_ru.reports[-1].get("files", [])
                        unreadable = sum(1 for item in files if item.get("error", "").startswith("pdf:"))
                        if unreadable:
                            message += f" PDF не удалось прочитать: {unreadable}."
                else:
                    retained = _has_retained_documents(database, product_id, "lg_ru")
                    if not retained:
                        jobs.save_documents(database,product_id,"lg_ru",[])
                    message=("Ранее проверенная инструкция сохранена; текущая страница LG Россия недоступна." if retained else
                             "Инструкции не проверены: официальная страница LG Россия недоступна.")
                jobs.progress(database,job_id,6,message,level="info" if jobs.get_documents(database,product_id) else "warning",source_url=ru.url if ru else "")
            if is_lg and support_doc and lg_support and support_doc.url and not support_doc.error:
                support_documents, support_report = lg_support.find_documents(support_doc, full, deadline=total_deadline)
                retry_failed = any(item.get("state") == "unreachable"
                                   for item in support_report.get("files", []))
                retained = _has_retained_documents(database, product_id, support_doc.source_key)
                if support_documents or not retained:
                    jobs.save_documents(database, product_id, support_doc.source_key, support_documents)
                checked = support_report.get("files", [])
                detail = "; ".join(
                    f"{item.get('state')}: {item.get('url')}; models={item.get('assessment', {}).get('model_references', [])}"
                    for item in checked
                )
                retained_documents = [d for d in jobs.get_documents(database, product_id)
                                      if d["source_key"] == support_doc.source_key]
                outcome = ("Ранее проверенная русская инструкция сохранена; "
                           f"новая попытка: {support_report['outcome']}"
                           if retained and not support_documents else support_report["outcome"])
                jobs.progress(database,job_id,6,
                              f"{support_doc.site_name} — инструкция: {outcome}; {detail}",
                              level="info" if retained_documents else "warning",
                              source_url=retained_documents[0]["direct_url"] if retained_documents else support_doc.url)
                runtime_trace("lg_manual_result", candidate_type="manual", provider=support_doc.source_key,
                              url=support_doc.url, reason=outcome, candidates=checked)
            if is_hyperx:
                # A genuine downloadable link is the only thing that counts
                # -- a Quick Start Guide named in "what's in the box" text
                # is never turned into a document (see adapters/hyperx.py
                # and adapters/structured_page.py's dom-table extraction).
                hyperx_documents, hyperx_doc_reason = hyperx.find_documents(hyperx_code, deadline=total_deadline)
                hx_report=hyperx.reports.get(hyperx_code,{}) if getattr(hyperx,'discovery_enabled',False) else {}
                retained_hx=[d for d in jobs.get_documents(database,product_id) if d['source_key']=='hyperx']
                previous_hx=hx_report.get('previous_manual_evidence',{})
                if not hyperx_documents and retained_hx and previous_hx.get('manual_status')=='Проверена':
                    hx_report['manual_current_attempt']={k:hx_report.get(k) for k in ('manual_status','manuals','manual_checks','manual_reason','manual_technical_limitations')}
                    hx_report.update(previous_hx)
                else:jobs.save_documents(database, product_id, "hyperx", hyperx_documents)
                jobs.progress(
                    database,job_id,6,f"HyperX: {hyperx_doc_reason}",
                    level="info" if hyperx_documents else "warning",
                    source_url=hyperx_doc.url,
                )
            if is_hyperx and getattr(hyperx,'discovery_enabled',False):
                ev=hyperx.reports.get(hyperx_code,{})
                ev['dealer_fallback']={'url':dns_doc.url,'accepted':dns_doc.match_level=='model_and_code_confirmed' and not dns_doc.error,'reason':dns_doc.error or dns_doc.evidence,'match_level':dns_doc.match_level}
                card_evidence.save(database,product_id,'hyperx',ev)
            # DNS documents: full-content verification before acceptance --
            # a matching filename/label is never enough (see adapters/
            # document_verification.py). This is where the Stage 11.3
            # negative fixture (the original QuadCast manual, wrong model)
            # gets rejected rather than silently attached to the card.
            dns_documents, dns_doc_reason = dns.find_documents(dns_query, model_tokens=dns_model_tokens, deadline=total_deadline)
            if dns_documents:
                _save_dns_documents(database, product_id, dns_documents)
            else:
                jobs.save_documents(database, product_id, "dns", [])
            jobs.progress(
                database,job_id,6,f"DNS (дилер): {dns_doc_reason}",
                level="info" if dns_documents else "warning",
                source_url=dns.document_urls.get(dns_query, ""),
            )

        sources=jobs.get_source_pages(database,product_id)
        counts=jobs.result_counts(database,product_id)
        dns_confirmed = any(x["source_key"]=="dns" and x["match_level"]=="model_and_code_confirmed" for x in sources)
        dns_summary = " DNS (дилер, резервный источник): " + ("модель и код подтверждены." if dns_confirmed else "кандидат не подтверждён или не задан.")

        if is_lg:
            usable = [source for source in sources if source["url"] and not source["error"]]
            official_exact = any(source["source_key"] in OFFICIAL_KEYS and source["match_level"] == "full_sku"
                                 for source in usable)
            support_exact = any(source_relation(source["source_key"], source["match_level"]) == "support_for"
                                for source in usable)
            dealer_exact = any(source["source_key"] in DEALER_KEYS and source["match_level"] in DEALER_CONFIRMED_LEVELS
                               for source in usable)
            card = card_readiness(database, product_id)
            status, reason = "official_pdp_unverified", sitemap_outcome.stop_reason
            if official_exact:
                status, reason = "exact_official_pdp", "validated_official_product_identity"
            elif sitemap_outcome.searched and card["identity_confirmed"] and web_stop != "lg_access_stopped":
                status, reason = "official_pdp_unavailable", "bounded_official_catalog_miss_with_verified_identity"
            identity = jobs.identification_status(sources)
            if not official_exact and support_exact:
                identity = "Официальная поддержка LG подтверждает модель/комплект. Для карточки отдельно проверяются источники с характеристиками и фото"
            elif not official_exact and dealer_exact:
                identity = "Дилер подтверждает полный артикул"
            elif not official_exact and card["identity_confirmed"]:
                identity = "Официальная инструкция LG подтверждает полный артикул"
            pdp_discovery = {"article": product["search_code"], "status": status, "reason": reason,
                             "sitemap_stop": sitemap_outcome.stop_reason, "external_stop": web_stop,
                             "job_id": job_id}
            card_evidence.save(database, product_id, "lg_pdp_discovery", pdp_discovery)
            card.update(official_pdp_status=status, official_pdp_reason=reason)
            runtime_trace("lg_pdp_discovery_result", **{key: value for key, value in pdp_discovery.items() if key != "job_id"})
            for source in sources:
                if source["source_key"] in DEALER_KEYS:
                    runtime_trace("lg_dealer_result", provider=source["source_key"], candidate_type="dealer",
                                  url=source["url"], identity=source["match_level"],
                                  reason=source["error"] or source["evidence"])
            summary=f" Реальных конфликтов: {counts['conflicts']}; только базовая модель LG: {counts['official_base_only']}; подтверждено поставщиком: {counts['supplier_confirmed']}."
            card_text=" "+readiness_text(card)
            runtime_trace('production_readiness',verdict=card['verdict'],gaps=card.get('gaps',[]),identity=identity)
            jobs.progress(database,job_id,max(stages),card_text.strip(),level="info" if card["verdict"]=="export_ready" else "warning")
            if sources and all(x["error"] for x in sources): jobs.finish(database,job_id,"error","Все источники недоступны. "+identity+summary+dns_summary+card_text)
            elif (counts["conflicts"] or "input_model_ambiguous" in card["blocking_gaps"]
                  or (not (official_exact or dealer_exact) and card["verdict"] == "not_ready")):
                jobs.finish(database,job_id,"needs_review",identity+"."+summary+dns_summary+card_text)
            else: jobs.finish(database,job_id,"done",identity+"."+summary+dns_summary+card_text)
        elif is_samsung:
            samsung_pipeline.finish(database,job_id,product_id,stages,samsung_doc,dns_doc,dns_summary,samsung_budget)
        elif is_hyperx:
            summary=f" Реальных конфликтов: {counts['conflicts']}."
            if hyperx_doc.match_level=="exact_variant" and not counts["conflicts"]:
                jobs.finish(database,job_id,"done",f"HyperX: {hyperx_doc.match_level}."+summary+dns_summary)
            elif dns_confirmed:
                # Mirrors the non-official-brand priority order: a DNS
                # confirmation is never discarded just because the official
                # HyperX adapter itself found nothing this run (no URL yet,
                # or a real error) -- it still needs human review, not error.
                jobs.finish(database,job_id,"needs_review","HyperX (официальный источник): "+hyperx_doc.match_level+"."+dns_summary+" Требуется проверка человеком перед принятием.")
            elif hyperx_doc.error:
                jobs.finish(database,job_id,"error",f"Официальная страница HyperX недоступна: {hyperx_doc.error}"+summary+dns_summary)
            elif hyperx_doc.match_level=="official_url_needed":
                jobs.finish(database,job_id,"error",hyperx_doc.evidence)
            else:
                # base_code_confirmed / mismatch / unknown / a real
                # conflict -- never silently accepted, always to review.
                jobs.finish(database,job_id,"needs_review",f"HyperX: {hyperx_doc.match_level}. {hyperx_doc.evidence}"+summary+dns_summary)
        else:
            # Official-source priority is preserved by construction: no
            # official adapter ran for this brand, so DNS never had an
            # official value it could have overwritten. A DNS-only result
            # always needs human review before being trusted (never
            # silently confirmed from a single dealer source), matching
            # resolve_attributes()'s existing single-unconfirmed-source rule.
            if dns_confirmed:
                jobs.finish(database,job_id,"needs_review","Официального адаптера для этого бренда пока нет; DNS (дилер) нашёл и подтвердил кандидата -- требуется проверка человеком перед принятием."+dns_summary)
            elif dns_doc.match_level == "dealer_url_needed":
                # Surface the ready-to-ask request verbatim -- brand, model,
                # missing fields -- instead of a generic "not found" message.
                jobs.finish(database,job_id,"error",dns_doc.evidence)
            else:
                jobs.finish(database,job_id,"error","Официальный источник для этого бренда не подключён, и подтверждённого DNS-кандидата для этого товара нет."+dns_summary)
    except Exception:
        LOGGER.exception("Unexpected source comparison failure for job %s",job_id)
        jobs.finish(database,job_id,"error","Ошибка сравнения источников. Подробности смотрите в консоли worker.")
    finally:
        from .job_progress import CURRENT
        CURRENT.set(None)
        # Stage 43: a real browser subprocess (if one was opened for the LG site-search fallback) gets a
        # bounded, one-product lifetime -- never a long-lived cross-call singleton.
        if lg_browser_search is not None:
            lg_browser_search.close()
    return True

@contextmanager
def single_worker(directory: Path):
    """Hold a nonblocking process lock before recovering interrupted jobs."""
    directory.mkdir(parents=True, exist_ok=True)
    handle = (directory / "worker.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            handle.write(b"0")
            handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("Another worker is already running for this data directory.") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("Another worker is already running for this data directory.") from exc
        yield
    finally:
        if os.name == "nt":
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()

def main():
    parser=argparse.ArgumentParser(description="Worker сравнения источников LG")
    parser.add_argument("--data-dir",type=Path); parser.add_argument("--poll-interval",type=float,default=3.0); parser.add_argument("--once",action="store_true")
    parser.add_argument("--electrolux-browser-profile",type=Path,help="Opt-in controlled Electrolux flow: visible persistent Chrome, bounded driver and permanent telemetry")
    args=parser.parse_args()
    root=(args.data_dir or Path(os.environ.get("PRODUCT_CARDS_DATA_DIR") or PROJECT_DIR/"data")).resolve(); database=root/"batches.sqlite3"
    jobs.initialize(database); logging.basicConfig(level=logging.INFO,format="%(levelname)s %(message)s")
    with single_worker(root),ExitStack() as controlled:
        jobs.recover_interrupted(database)
        browser=electrolux_adapter=None
        try:
            if args.electrolux_browser_profile:
                from .adapters.electrolux import controlled_browser_adapter
                electrolux_adapter=controlled.enter_context(controlled_browser_adapter(root,args.electrolux_browser_profile.resolve()))
            while True:
                processed=run_once(database,**({'electrolux_adapter_factory':lambda:electrolux_adapter} if electrolux_adapter else {}))
                if args.once: break
                if not processed: time.sleep(args.poll_interval)
        except KeyboardInterrupt: LOGGER.info("Worker остановлен.")
if __name__=="__main__": main()
