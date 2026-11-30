"""Agent SEO interne : analyse de pages (sans réseau), rapport, anti-répétition et lancement depuis l'admin."""
import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import update

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.modules.seo import agent, service as seo
from app.modules.seo.models import SeoRecommendation, SeoReport
from tests.conftest import login

GOOD_HEAD = (
    '<html lang="fr"><head><title>{title}</title>'
    '<meta name="description" content="{desc}"/><meta name="robots" content="index, follow"/>'
    '<link rel="canonical" href="{canonical}"/><meta property="og:title" content="t"/>'
    '<meta property="og:description" content="d"/><meta property="og:image" content="https://xpass.fr/logo.png"/>'
    '<meta name="twitter:card" content="summary_large_image"/>{jsonld}</head>'
    '<body><h1>Titre</h1><img src="a.png" alt="photo"/></body></html>'
)


def good_page(path: str) -> str:
    return GOOD_HEAD.format(
        title=f"Une page XPASS bien titrée pour {path} – XPASS",
        desc=f"Une description unique et assez longue pour la page {path}, avec ce que les gens cherchent sur XPASS.",
        canonical="https://xpass.fr" if path == "/" else f"https://xpass.fr{path}",
        jsonld='<script type="application/ld+json">{}</script>' if path == "/" else "",
    )


def site(pages: dict[str, str] | None = None, *, robots="User-Agent: *\nAllow: /\nSitemap: https://xpass.fr/sitemap.xml",
         sitemap_paths=seo.PAGES, missing: tuple[str, ...] = ()):
    pages = pages or {}
    locs = "".join(f"<url><loc>https://xpass.fr{'' if p == '/' else p}</loc></url>" for p in sitemap_paths)

    def fetch(url: str):
        path = url.removeprefix("https://xpass.fr") or "/"
        if path in missing:
            return 404, "", 0.1
        if path == "/robots.txt":
            return (200, robots, 0.1) if robots is not None else (404, "", 0.1)
        if path == "/sitemap.xml":
            return 200, f"<urlset>{locs}</urlset>", 0.1
        if path == "/favicon.ico":
            return 200, "", 0.1
        return 200, pages.get(path, good_page(path)), 0.2
    return fetch


def _clean_agent_reports():
    with SessionLocal() as db, db.begin():
        db.execute(update(SeoRecommendation).where(SeoRecommendation.status.in_(("new", "validated")))
                   .values(status="rejected"))


@pytest.fixture(autouse=True)
def _isolate():
    _clean_agent_reports()
    yield


def _build(fetch, **kw):
    with SessionLocal() as db:
        return agent.build_report(db, fetch, **kw)


def test_healthy_site_has_no_recommendation():
    # Pages au sens « bonne pratique » : seules restent des remarques absentes.
    report = _build(site())
    assert report.recommendations == []
    assert report.overallScore == 100
    assert report.reportId.startswith("agent-")
    assert "Score global : 100/100" in report.markdownReport


def test_detects_noindex_short_title_and_missing_description():
    bad = ('<html><head><title>XPASS</title><meta name="robots" content="noindex"/></head>'
           '<body><h1>a</h1><h1>b</h1><img src="x.png"/><p>' + "Texte de présentation assez long pour servir. " * 3
           + "</p></body></html>")
    report = _build(site({"/": bad}))
    by_id = {r.id: r for r in report.recommendations}
    assert by_id["noindex-accueil"].priority == "critical" and by_id["noindex-accueil"].suggestedValue == "index, follow"
    assert by_id["title-accueil"].currentValue == "XPASS"
    assert by_id["title-accueil"].suggestedValue == agent.TITLES["/"]
    assert by_id["description-accueil"].suggestedValue == agent.DESCRIPTIONS["/"]
    assert by_id["canonical-accueil"].suggestedValue == "https://xpass.fr"
    assert json.loads(by_id["json-ld-accueil"].suggestedValue)["@type"] == "Organization"
    assert {"h1-accueil", "images-alt-accueil", "lang-accueil", "og-title-accueil", "twitter-card-accueil"} <= set(by_id)
    assert report.overallScore < 60
    # Chaque proposition applicable passe le contrôle des valeurs utilisé à l'application.
    for r in report.recommendations:
        field = seo.field_for(r.category)
        if field and r.suggestedValue:
            seo.clean_value(field, r.suggestedValue)


def test_site_checks_and_page_errors():
    report = _build(site(robots=None, sitemap_paths=("/",), missing=("/demande",)))
    ids = {r.id for r in report.recommendations}
    assert {"robots-txt", "sitemap-pages", "http-demande"} <= ids
    blocked = _build(site(robots="User-Agent: *\nDisallow: /"))
    assert any(r.id == "robots-txt-bloque" and r.priority == "critical" for r in blocked.recommendations)


def test_does_not_repeat_pending_or_rejected_recommendations():
    bad = good_page("/demande").replace("<title>", "<title>Court").split("<title>")[0]
    bad += "<title>Court</title></head><body><h1>x</h1></body></html>"
    fetch = site({"/demande": bad})
    first = _build(fetch)
    assert any(r.id == "title-demande" for r in first.recommendations)
    with SessionLocal() as db:
        seo.ingest(db, first, source=agent.SOURCE)
        db.commit()
    second = _build(fetch, now=datetime(2030, 1, 1, tzinfo=UTC))
    assert not any(r.id == "title-demande" for r in second.recommendations)
    assert "déjà en attente" in second.summary


def test_pagespeed_finding_is_added():
    finding = agent.Finding("vitesse-mobile", "high", "performance", "https://xpass.fr/", "lent", "40/100", "90/100", "r")
    report = _build(site(), speed=(40, finding))
    assert [r.id for r in report.recommendations] == ["vitesse-mobile"]
    assert "Vitesse mobile de l’accueil (Google PageSpeed) : **40/100**" in report.markdownReport


def test_run_stores_report(monkeypatch):
    monkeypatch.setattr(agent, "http_fetcher", lambda client: site({"/": "<html><head><title>XPASS</title></head></html>"}))
    with SessionLocal() as db:
        report_id = agent.run(db, with_pagespeed=False)
    with SessionLocal() as db:
        report = db.get(SeoReport, uuid.UUID(report_id))
        assert report.source == agent.SOURCE and report.status == "new"


def test_admin_can_launch_agent(client, monkeypatch):
    from app.api.v1 import seo as seo_api

    calls = []
    monkeypatch.setattr(seo_api, "enqueue_agent", lambda: calls.append(1))
    with SessionLocal() as db, db.begin():  # aucune analyse récente
        db.execute(update(SeoReport).where(SeoReport.source == agent.SOURCE)
                   .values(received_at=datetime(2020, 1, 1, tzinfo=UTC)))
    url = "/api/v1/admin/seo/agent/run"
    assert client.post(url, headers=login(client, "rh@xpass.demo")).status_code == 403
    admin = login(client, "admin@xpass.demo")
    r = client.post(url, headers=admin)
    assert r.status_code == 202 and calls == [1]
    # Une analyse toute récente bloque un nouveau lancement pendant 10 minutes.
    monkeypatch.setattr(agent, "http_fetcher", lambda client: site())
    with SessionLocal() as db:
        agent.run(db, with_pagespeed=False)
    assert client.post(url, headers=admin).status_code == 429
    monkeypatch.setattr(get_settings(), "seo_agent_enabled", False)
    assert client.post(url, headers=admin).status_code == 409
