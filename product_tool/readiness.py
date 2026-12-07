"""Compute export readiness from identity, specifications, photos and documents."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import card_evidence, jobs, manual_status
from .lg_identity import (allows_evidence, document_tied_to_article, photo_tied_to_article,
                          source_relation, structured_sales_relation)

OFFICIAL_KEYS = frozenset({"lg_kz", "lg_ru", "lg_global"})
DEALER_KEYS = frozenset({"sulpak", "dns"})
DEALER_CONFIRMED_LEVELS = frozenset({"full_sku", "model_and_code_confirmed"})

def _card_readiness(database: Path, product_id: int) -> dict[str, Any]:
    product = jobs.get_product(database, product_id) or {}
    result=_resolved_card_readiness(database,product_id,product)
    if product.get('input_interpretation',{}).get('fields',{}).get('model',{}).get('confidence')=='ambiguous':
        result=dict(result)
        result['blocking_gaps']=list(dict.fromkeys(result.get('blocking_gaps',[])+['input_model_ambiguous']))
        result['gaps']=list(dict.fromkeys(result.get('gaps',[])+['input_model_ambiguous']))
        result['verdict']='not_ready'
    return result


def _resolved_card_readiness(database: Path, product_id: int, product: dict) -> dict[str, Any]:
    if product.get('brand','').strip().casefold()=='jbl':
        from .jbl_pipeline import card_readiness as brand_readiness
        return brand_readiness(database,product_id)
    if product.get('brand','').strip().casefold()=='samsung':
        from .samsung_readiness import card_readiness as brand_readiness
        return brand_readiness(database,product_id)
    if product.get('brand','').strip().casefold()=='electrolux':
        from .electrolux_pipeline import card_readiness as electrolux_readiness
        return electrolux_readiness(database,product_id)
    if product.get('brand','').strip().casefold()=='dreame':
        from .xiaomi_pipeline import card_readiness as model_readiness
        return model_readiness(database,product_id,family='dreame')
    from .xiaomi_identity import BRANDS as XIAOMI_BRANDS
    if product.get('brand','').strip().casefold() in XIAOMI_BRANDS:
        from .xiaomi_pipeline import card_readiness as xiaomi_readiness
        return xiaomi_readiness(database,product_id)
    if product.get('brand','').strip().casefold()=='hyperx':
        from .hyperx_audit import card_readiness as hyperx_readiness
        return hyperx_readiness(database,product_id)
    if product.get('brand','').strip().casefold() == 'razer':
        from . import razer_pipeline
        return razer_pipeline.card_readiness(database,product_id)
    from .xbox_identity import BRANDS as XBOX_BRANDS
    if product.get('brand','').strip().casefold() in XBOX_BRANDS:
        from . import xbox_pipeline
        return xbox_pipeline.card_readiness(database,product_id)
    from .playstation_identity import BRANDS as PLAYSTATION_BRANDS
    if product.get('brand','').strip().casefold() in PLAYSTATION_BRANDS:
        from . import playstation_pipeline
        return playstation_pipeline.card_readiness(database,product_id)
    if product.get('brand','').strip().upper() == 'APPLE':
        from . import apple_pipeline
        result=apple_pipeline.card_readiness(database,product_id)
        result.update(gaps=result['blocking_gaps']+result['advisory_gaps'],official_exact_regions=['apple_model'] if result['identity'].get('model')=='model_confirmed' else [],instruction={'russian':result['manual_status']=='Проверена'})
        return result
    sources = jobs.get_source_pages(database, product_id)
    facts = jobs.get_facts(database, product_id)
    photos = jobs.get_photo_candidates(database, product_id, include_excluded=False)
    product = jobs.get_product(database, product_id) or {}
    article = product.get("search_code", "")
    from .worker import LG_BRAND_ALIASES
    is_lg = product.get("brand", "").strip().casefold() in LG_BRAND_ALIASES
    documents = (manual_status.effective_documents(database, product_id, article)
                 if is_lg else jobs.get_documents(database, product_id))
    conflicts = jobs.result_counts(database, product_id)["conflicts"]

    exact_regions = sorted(s["source_key"] for s in sources if s["source_key"] in OFFICIAL_KEYS and s["match_level"] == "full_sku" and not s["error"])
    product_relations = {s["source_key"]: source_relation(s["source_key"], s["match_level"])
                         for s in sources if not s["error"]}
    official_facts = sum(1 for f in facts if f["source_key"] in OFFICIAL_KEYS)
    exact_facts = sum(1 for f in facts if f["source_key"] in OFFICIAL_KEYS and
                      allows_evidence(product_relations.get(f["source_key"], "unknown"), "specs"))
    gallery = sum(1 for p in photos if p["source_key"] in OFFICIAL_KEYS and p["kind"] == "product_gallery" and p["selected"])
    gallery_exact = sum(1 for p in photos if p["source_key"] in OFFICIAL_KEYS and
                        allows_evidence(product_relations.get(p["source_key"], "unknown"), "photo") and
                        p["kind"] == "product_gallery" and p["selected"])
    languages = sorted({d["language"] for d in documents if d["language"]})
    tied_documents = [d for d in documents if d.get("identity_confirmed",
                       document_tied_to_article(article, d, sources))]
    tied_languages = {d["language"] for d in tied_documents if d["language"]}
    dealer_confirmed = sorted(s["source_key"] for s in sources if s["source_key"] in DEALER_KEYS and s["match_level"] in DEALER_CONFIRMED_LEVELS and s["url"] and not s["error"])

    support_confirmed = any(relation == "support_for" for relation in product_relations.values())
    manual_confirmed = is_lg and any(
        d["source_key"].startswith("lg_") and structured_sales_relation(article, d["support_model"]) == "exact"
        and urlsplit(d["source_url"]).hostname == "www.lg.com"
        and urlsplit(d["direct_url"]).hostname in {"www.lg.com", "gscs-b2c.lge.com"}
        for d in tied_documents
    )
    identity_confirmed = bool(exact_regions or (is_lg and (support_confirmed or manual_confirmed or dealer_confirmed)))
    alternate_evidence = is_lg and not (exact_regions and exact_facts and gallery_exact)
    dealer_specs = dealer_photos = 0
    if alternate_evidence and dealer_confirmed:
        dealer_specs = sum(1 for row in jobs.get_resolved(database, product_id)
                           if row["selected_source"] in dealer_confirmed and row["selected_value"]
                           and row["full_sku_confirmed"] and not row["conflict"])
        dealer_photos = sum(1 for p in photos if p["source_key"] in dealer_confirmed
                            and p["kind"] == "product_gallery" and p["selected"]
                            and photo_tied_to_article(p, sources))
    has_specs = bool(exact_facts or dealer_specs)
    has_photos = bool(gallery_exact or dealer_photos)

    blocking: list[str] = []
    if not identity_confirmed:
        blocking.append("no_confirmed_identity" if is_lg else "no_official_full_sku_page")
    if not has_specs:
        blocking.append("no_verified_specifications" if is_lg and not exact_regions else "no_official_specifications")
    if not has_photos:
        blocking.append("no_verified_gallery_photo" if is_lg and not exact_regions else "no_official_gallery_photo")
    if conflicts:
        blocking.append("unresolved_conflicts")
    if not documents:
        blocking.append("instruction_missing")
    elif "Русский" in languages and "Русский" not in tied_languages:
        blocking.append("instruction_variant_link_unconfirmed")
    elif "Русский" not in tied_languages:
        blocking.append("instruction_language_not_russian")
    advisory = [] if dealer_confirmed else ["dealer_cross_check_missing"]

    basics = identity_confirmed and has_specs and has_photos
    verdict = "not_ready" if not basics else ("export_ready_with_gaps" if blocking else "export_ready")
    discovery = card_evidence.load(database, product_id, "lg_pdp_discovery") if is_lg and not exact_regions else None
    if discovery and discovery.get("article") != article:
        discovery = None
    return {
        "verdict": verdict, "blocking_gaps": blocking, "advisory_gaps": advisory, "gaps": blocking + advisory,
        "official_exact_regions": exact_regions, "official_facts": official_facts, "official_facts_from_exact_pages": exact_facts, "official_gallery_selected": gallery, "official_gallery_from_exact_pages": gallery_exact,
        "real_conflicts": conflicts, "instruction": {"found": len(documents), "languages": languages, "russian": "Русский" in tied_languages, "russian_file_found": "Русский" in languages, "verified_for_article": len(tied_documents)},
        "dealer_confirmed": dealer_confirmed,
        "identity_confirmed": identity_confirmed,
        "official_pdp_status": "exact_official_pdp" if exact_regions else (discovery or {}).get("status", "official_pdp_unverified"),
        "official_pdp_reason": (discovery or {}).get("reason", ""),
    }


def card_readiness(database: Path, product_id: int, *, manuals_required: bool=True) -> dict[str, Any]:
    result=_card_readiness(database,product_id)
    if manuals_required:return result
    result=dict(result)
    document_gaps=lambda g:g.startswith(('instruction_','manual_'))
    blocking=list(result.get('blocking_gaps',[]))
    moved=[g for g in blocking if document_gaps(g)]
    result['blocking_gaps']=[g for g in blocking if not document_gaps(g)]
    result['advisory_gaps']=list(dict.fromkeys(result.get('advisory_gaps',[])+moved))
    result['gaps']=result['blocking_gaps']+result['advisory_gaps']
    if moved and not result['blocking_gaps'] and result['verdict'] in {'not_ready','export_ready_with_gaps'}:result['verdict']='export_ready'
    result['readiness_scope']='attributes_photos';result['manuals_required']=False
    return result


def readiness_text(readiness: dict[str, Any]) -> str:
    gaps = ", ".join(readiness["gaps"]) or "нет"
    return f"Готовность карточки к выгрузке: {readiness['verdict']}; пробелы: {gaps}."
