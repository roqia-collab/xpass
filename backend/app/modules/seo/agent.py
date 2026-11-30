"""Agent SEO interne : analyse quotidienne des pages publiques de xpass.fr et rapport pour l'administration.

L'agent ne modifie RIEN sur le site : il dépose un rapport (même format que les rapports externes) dans la
section SEO de l'admin, où chaque recommandation doit être validée puis appliquée par un administrateur.

Vérifications par page : code HTTP, temps de réponse, title, meta description, canonical, meta robots,
Open Graph, Twitter Card, JSON-LD (accueil), titre H1, textes alternatifs des images, langue.
Vérifications du site : robots.txt, sitemap.xml, favicon et, si possible, la vitesse mobile mesurée par
Google PageSpeed Insights (sans clé, une mesure par jour sur l'accueil).

Une recommandation déjà en attente de décision ou déjà rejetée n'est pas proposée de nouveau à l'identique.
"""
import json
import logging
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.seo import service as seo
from app.modules.seo.models import SeoRecommendation
from app.modules.seo.schemas import ReportIn

log = logging.getLogger("xpass.seo.agent")
PARIS = ZoneInfo("Europe/Paris")
SITE = "https://xpass.fr"
SOURCE = "agent-seo-xpass"
USER_AGENT = "XPASS-SEO-Agent/1.0 (+https://xpass.fr)"
PAGESPEED_URL = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"

TITLE_MIN, TITLE_MAX = 30, 65
DESC_MIN, DESC_MAX = 50, 160
SLOW_SECONDS = 2.5
PENALTY = {"critical": 15, "high": 8, "medium": 4, "low": 2}

# Propositions rédigées pour les pages connues (utilisées quand la valeur en place est absente ou faible).
TITLES = {
    "/": "XPASS – Le pass crédits sport, culture, beauté et sorties",
    "/demande": "Demander un accès XPASS pour votre entreprise ou commerce",
    "/devenir-partenaire": "Devenir partenaire XPASS – De nouveaux clients pour votre commerce",
    "/legal/cgu": "Conditions générales d’utilisation – XPASS",
    "/legal/partenaires": "Conditions partenaires du réseau XPASS",
    "/legal/confidentialite": "Politique de confidentialité – XPASS",
    "/legal/mentions-legales": "Mentions légales du site XPASS (xpass.fr)",
}
DESCRIPTIONS = {
    "/": "XPASS, le pass crédits pour le sport, la culture, la beauté et les sorties : un seul abonnement, "
         "des centaines d’activités, réservées en quelques secondes.",
    "/demande": "Entreprise ou commerce : demandez votre accès XPASS. Offrez des activités à vos salariés ou "
                "accueillez de nouveaux clients grâce au pass crédits.",
    "/devenir-partenaire": "Salle de sport, institut, lieu culturel : rejoignez XPASS, remplissez vos créneaux "
                           "libres et soyez réglé pour chaque prestation confirmée.",
    "/legal/cgu": "Conditions générales d’utilisation du pass crédits XPASS : compte, crédits, réservations, "
                  "annulations et responsabilités.",
    "/legal/partenaires": "Conditions applicables aux commerces et lieux partenaires du réseau XPASS : "
                          "prestations, validation, règlements.",
    "/legal/confidentialite": "Comment XPASS collecte, utilise et protège vos données personnelles, et comment "
                              "exercer vos droits.",
    "/legal/mentions-legales": "Mentions légales du site xpass.fr : éditeur, hébergeur et contact.",
}
ORGANIZATION_JSON_LD = {
    "@context": "https://schema.org",
    "@type": "Organization",
    "name": "XPASS",
    "url": "https://xpass.fr",
    "logo": "https://xpass.fr/logo.png",
}


# ---------------------------------------------------------------- lecture HTML


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lang: str | None = None
        self.title: str | None = None
        self.meta: dict[str, str] = {}
        self.links: dict[str, str] = {}
        self.json_ld = 0
        self.h1: list[str] = []
        self.images = 0
        self.images_no_alt = 0
        self.paragraphs: list[str] = []
        self._in: list[str] = []
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang") or None
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key and key not in self.meta:
                self.meta[key] = a.get("content", "").strip()
        elif tag == "link":
            for rel in a.get("rel", "").lower().split():
                self.links.setdefault(rel, a.get("href", ""))
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self.json_ld += 1
        elif tag == "img":
            self.images += 1
            # alt="" est correct pour une image décorative : seul l'attribut absent est signalé.
            if "alt" not in a and a.get("aria-hidden") != "true" and a.get("role") != "presentation":
                self.images_no_alt += 1
        if tag in ("title", "h1", "p"):
            self._in.append(tag)
            self._buf = []

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._in and self._in[-1] == tag:
            self._in.pop()
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            if tag == "title" and self.title is None:
                self.title = text
            elif tag == "h1":
                self.h1.append(text)
            elif tag == "p" and len(text) > 40:
                self.paragraphs.append(text)


@dataclass
class Page:
    path: str
    status: int | None
    seconds: float
    html: str = ""
    error: str | None = None
    parsed: _PageParser = field(default_factory=_PageParser)

    @property
    def url(self) -> str:
        return SITE + ("" if self.path == "/" else self.path)


Fetcher = Callable[[str], tuple[int, str, float]]


def http_fetcher(client: httpx.Client) -> Fetcher:
    def fetch(url: str) -> tuple[int, str, float]:
        start = time.monotonic()
        r = client.get(url)
        return r.status_code, r.text, time.monotonic() - start
    return fetch


def _load(fetch: Fetcher, path: str) -> Page:
    url = SITE + ("" if path == "/" else path)
    try:
        status, html, seconds = fetch(url)
    except Exception as exc:  # noqa: BLE001 — page injoignable : signalée dans le rapport
        return Page(path, None, 0.0, error=exc.__class__.__name__)
    page = Page(path, status, seconds, html)
    try:
        page.parsed.feed(html[:2_000_000])
    except Exception:  # noqa: BLE001
        pass
    return page


# ---------------------------------------------------------------- recommandations


@dataclass
class Finding:
    id: str
    priority: str
    category: str
    page_url: str
    issue: str
    current: str | None
    suggested: str | None
    reason: str


def _short(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:–-")
    return cut + "…"


def _slug(path: str) -> str:
    return "accueil" if path == "/" else path.strip("/").replace("/", "-")


def check_page(page: Page, duplicates: dict[str, Counter]) -> list[Finding]:
    p, url, out = page.parsed, page.url, []

    def add(check, priority, category, issue, current, suggested, reason):
        if suggested is not None and current is not None and suggested.strip() == current.strip():
            return  # aucune meilleure valeur à proposer
        out.append(Finding(f"{check}-{_slug(page.path)}", priority, category, url, issue, current, suggested, reason))

    if page.error or page.status != 200:
        add("http", "critical", "http_status", "La page ne répond pas correctement.",
            page.error or f"HTTP {page.status}", "HTTP 200",
            "Google retire des résultats les pages en erreur ; corriger la page ou sa redirection.")
        return out
    if page.seconds > SLOW_SECONDS:
        add("lent", "medium", "performance", f"Réponse lente ({page.seconds:.1f} s).", f"{page.seconds:.1f} s",
            f"moins de {SLOW_SECONDS} s", "Une page lente est moins bien classée et plus souvent abandonnée.")

    title = p.title or ""
    if not title:
        add("title", "critical", "title", "Balise title absente.", None, TITLES.get(page.path),
            "Le title est le texte cliquable affiché par Google.")
    elif len(title) < TITLE_MIN or len(title) > TITLE_MAX:
        suggested = TITLES.get(page.path) or _short(title, TITLE_MAX)
        add("title", "high", "title", f"Title de {len(title)} caractères (idéal : {TITLE_MIN} à {TITLE_MAX}).",
            title, suggested, "Un title descriptif, avec les mots que les gens cherchent, améliore le clic.")
    elif duplicates["title"][title] > 1 and page.path in TITLES:
        add("title-double", "medium", "title", "Même title que d’autres pages.", title, TITLES[page.path],
            "Chaque page doit avoir un title unique pour ne pas se concurrencer.")

    desc = p.meta.get("description", "")
    fallback = DESCRIPTIONS.get(page.path) or (_short(p.paragraphs[0], 155) if p.paragraphs else None)
    if not desc:
        add("description", "high", "meta_description", "Meta description absente.", None, fallback,
            "Google affiche souvent la meta description sous le titre ; sans elle, il prend un extrait au hasard.")
    elif duplicates["description"][desc] > 1 and page.path in DESCRIPTIONS:
        add("description-double", "medium", "meta_description", "Même meta description que d’autres pages.",
            desc, DESCRIPTIONS[page.path], "Une description propre à chaque page donne envie de cliquer.")
    elif not DESC_MIN <= len(desc) <= DESC_MAX:
        add("description", "medium", "meta_description",
            f"Meta description de {len(desc)} caractères (idéal : {DESC_MIN} à {DESC_MAX}).",
            desc, DESCRIPTIONS.get(page.path) or _short(desc, 155), "Trop courte, elle n’explique rien ; trop longue, elle est coupée.")

    robots = p.meta.get("robots", "").lower()
    if "noindex" in robots:
        add("noindex", "critical", "robots", "La page demande à Google de ne pas l’afficher (noindex).", robots,
            "index, follow", "Une page publique en noindex n’apparaît jamais dans les résultats.")

    expected = SITE if page.path == "/" else SITE + page.path
    canonical = p.links.get("canonical", "")
    if canonical.rstrip("/") != expected.rstrip("/"):
        add("canonical", "medium", "canonical", "Adresse canonique absente ou différente de l’adresse de la page.",
            canonical or None, expected, "La canonique évite que www.xpass.fr et xpass.fr se partagent le classement.")

    og_title, og_desc, og_image = p.meta.get("og:title"), p.meta.get("og:description"), p.meta.get("og:image")
    if not og_title:
        add("og-title", "low", "og_title", "Titre Open Graph absent (aperçu WhatsApp, Facebook, LinkedIn).", None,
            TITLES.get(page.path) or title or None, "Sans og:title, l’aperçu partagé est pauvre ou vide.")
    if not og_desc:
        add("og-description", "low", "og_description", "Description Open Graph absente.", None,
            DESCRIPTIONS.get(page.path) or desc or fallback, "Elle s’affiche sous le titre quand le lien est partagé.")
    if not og_image and page.path in ("/", "/demande", "/devenir-partenaire"):
        add("og-image", "low", "og_image", "Image de partage (og:image) absente.", None, "https://xpass.fr/logo.png",
            "Une image rend le lien partagé bien plus visible (idéal : visuel 1200×630 px).")
    if not p.meta.get("twitter:card") and page.path in ("/", "/demande", "/devenir-partenaire"):
        add("twitter-card", "low", "twitter_card", "Twitter Card absente.", None, "summary_large_image",
            "Grand aperçu avec image lorsque le lien est partagé sur X (Twitter).")
    if page.path == "/" and not p.json_ld:
        add("json-ld", "medium", "json_ld", "Données structurées absentes sur l’accueil.", None,
            json.dumps(ORGANIZATION_JSON_LD, ensure_ascii=False),
            "Le bloc Organization aide Google à relier le nom XPASS, le site et le logo.")

    if len(p.h1) != 1:
        add("h1", "medium", "h1", f"{len(p.h1)} titre(s) H1 sur la page (il en faut un seul).",
            " | ".join(p.h1)[:300] or None, None, "Le H1 indique le sujet principal de la page. À corriger dans le code.")
    if p.images_no_alt:
        add("images-alt", "low", "images_alt", f"{p.images_no_alt} image(s) sur {p.images} sans texte alternatif.",
            None, None, "Le texte alternatif aide Google Images et les personnes malvoyantes. À corriger dans le code.")
    if not p.lang:
        add("lang", "low", "lang", "Langue de la page non déclarée.", None, "fr", "À corriger dans le code (balise html).")
    return out


def check_site(fetch: Fetcher, pages: list[Page]) -> list[Finding]:
    out: list[Finding] = []

    def add(check, priority, category, issue, current, suggested, reason, url=SITE + "/"):
        out.append(Finding(check, priority, category, url, issue, current, suggested, reason))

    try:
        status, body, _ = fetch(SITE + "/robots.txt")
    except Exception:  # noqa: BLE001
        status, body = None, ""
    if status != 200:
        add("robots-txt", "high", "robots_txt", "robots.txt introuvable.", f"HTTP {status}", "robots.txt avec Sitemap",
            "Il dit à Google quoi explorer et où trouver le sitemap.", SITE + "/robots.txt")
    else:
        if re.search(r"(?im)^\s*disallow:\s*/\s*$", body) and not re.search(r"(?im)^\s*allow:\s*/\s*$", body):
            add("robots-txt-bloque", "critical", "robots_txt", "robots.txt bloque tout le site.", "Disallow: /",
                "Allow: /", "Google ne peut alors explorer aucune page.", SITE + "/robots.txt")
        if "sitemap:" not in body.lower():
            add("robots-txt-sitemap", "low", "robots_txt", "robots.txt ne donne pas l’adresse du sitemap.", None,
                "Sitemap: https://xpass.fr/sitemap.xml", "Google trouve ainsi la liste des pages.", SITE + "/robots.txt")
    try:
        status, body, _ = fetch(SITE + "/sitemap.xml")
    except Exception:  # noqa: BLE001
        status, body = None, ""
    if status != 200:
        add("sitemap", "high", "sitemap", "sitemap.xml introuvable.", f"HTTP {status}", "sitemap.xml",
            "Le sitemap liste les pages à indexer.", SITE + "/sitemap.xml")
    else:
        listed = {re.sub(r"/$", "", loc) for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", body)}
        missing = [pg.path for pg in pages if pg.status == 200 and pg.url.rstrip("/") not in listed]
        if missing:
            add("sitemap-pages", "medium", "sitemap", f"{len(missing)} page(s) absente(s) du sitemap.",
                None, ", ".join(missing), "Ajouter ces pages au sitemap (app/sitemap.ts).", SITE + "/sitemap.xml")
    try:
        status, _, _ = fetch(SITE + "/favicon.ico")
    except Exception:  # noqa: BLE001
        status = None
    if status != 200:
        add("favicon", "medium", "favicon", "Icône du site (favicon) introuvable.", f"HTTP {status}", "/favicon.ico 48×48",
            "Google affiche cette icône à côté du site dans les résultats.")
    return out


def pagespeed(client: httpx.Client) -> tuple[int | None, Finding | None]:
    """Score de performance mobile de l'accueil (0-100). None si la mesure échoue (quota, réseau)."""
    try:
        r = client.get(PAGESPEED_URL, params={"url": SITE + "/", "strategy": "mobile", "category": "performance"},
                       timeout=90)
        r.raise_for_status()
        score = round(float(r.json()["lighthouseResult"]["categories"]["performance"]["score"]) * 100)
    except Exception as exc:  # noqa: BLE001
        log.info("PageSpeed indisponible : %s", exc.__class__.__name__)
        return None, None
    if score >= 90:
        return score, None
    priority = "high" if score < 50 else "medium"
    return score, Finding("vitesse-mobile", priority, "performance", SITE + "/",
                          f"Vitesse mobile de l’accueil : {score}/100 (Google PageSpeed).", f"{score}/100", "90/100",
                          "Images plus légères, moins de scripts et de vidéos au chargement.")


# ---------------------------------------------------------------- rapport


def already_known(db: Session, findings: list[Finding]) -> set[str]:
    """Recommandations déjà en attente de décision ou rejetées, à l'identique (même page, catégorie, valeur)."""
    rows = db.execute(select(SeoRecommendation.page_url, SeoRecommendation.category, SeoRecommendation.suggested_value)
                      .where(SeoRecommendation.status.in_(("new", "validated", "rejected")))).all()
    known = {(u.rstrip("/"), c, s or "") for u, c, s in rows}
    return {f.id for f in findings if (f.page_url.rstrip("/"), f.category, f.suggested or "") in known}


def _markdown(now: datetime, score: int, pages: list[Page], findings: list[Finding], skipped: int,
              speed: int | None) -> str:
    lines = [f"# Rapport SEO de xpass.fr — {now.astimezone(PARIS):%d/%m/%Y à %H:%M}", "",
             f"**Score global : {score}/100** · {len(findings)} point(s) relevé(s)"
             + (f" · {skipped} déjà en attente ou rejeté(s)" if skipped else ""), ""]
    if speed is not None:
        lines += [f"Vitesse mobile de l’accueil (Google PageSpeed) : **{speed}/100**", ""]
    lines += ["## Pages analysées", "", "| Page | HTTP | Temps | Title | Description |", "|---|---|---|---|---|"]
    for pg in pages:
        t = pg.parsed.title or "—"
        d = pg.parsed.meta.get("description") or "—"
        lines.append(f"| {pg.path} | {pg.status or pg.error} | {pg.seconds:.1f} s | {t[:60]} | {d[:60]} |")
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    lines += ["", "## Points à traiter", ""]
    if not findings:
        lines.append("Aucun point relevé. 🎉")
    for f in sorted(findings, key=lambda x: order[x.priority]):
        lines.append(f"- **{seo_priority(f.priority)}** · {f.page_url} · {f.issue}")
        if f.suggested:
            lines.append(f"  - Proposition : `{f.suggested[:300]}`")
    lines += ["", "_Rapport produit automatiquement. Rien n’est appliqué sans validation dans l’admin._"]
    return "\n".join(lines)


def seo_priority(p: str) -> str:
    return {"critical": "Critique", "high": "Haute", "medium": "Moyenne", "low": "Basse"}[p]


def build_report(db: Session, fetch: Fetcher, *, now: datetime | None = None,
                 speed: tuple[int | None, Finding | None] = (None, None)) -> ReportIn:
    now = now or datetime.now(UTC)
    pages = [_load(fetch, path) for path in seo.PAGES]
    duplicates = {"title": Counter(pg.parsed.title for pg in pages if pg.parsed.title),
                  "description": Counter(pg.parsed.meta.get("description") for pg in pages if pg.parsed.meta.get("description"))}
    findings = [f for pg in pages for f in check_page(pg, duplicates)] + check_site(fetch, pages)
    score_speed, speed_finding = speed
    if speed_finding:
        findings.append(speed_finding)
    score = max(0, 100 - sum(PENALTY[f.priority] for f in findings))
    known = already_known(db, findings)
    fresh = [f for f in findings if f.id not in known]
    summary = (f"{len(pages)} pages analysées, score {score}/100. {len(fresh)} nouvelle(s) recommandation(s)"
               + (f", {len(known)} déjà en attente de décision ou rejetée(s)." if known else "."))
    return ReportIn.model_validate({
        "reportId": f"agent-{now.astimezone(PARIS):%Y-%m-%d-%H%M}-{uuid.uuid4().hex[:6]}",
        "siteUrl": SITE,
        "createdAt": now.isoformat(),
        "summary": summary,
        "overallScore": score,
        "recommendations": [{
            "id": f.id, "priority": f.priority, "category": f.category, "pageUrl": f.page_url, "issue": f.issue,
            "currentValue": f.current, "suggestedValue": f.suggested, "reason": f.reason, "status": "open",
        } for f in fresh],
        "markdownReport": _markdown(now, score, pages, findings, len(known), score_speed),
    })


def run(db: Session, *, with_pagespeed: bool = True) -> str:
    """Analyse le site et enregistre le rapport. Renvoie l'identifiant du rapport."""
    with httpx.Client(follow_redirects=True, timeout=20, headers={"User-Agent": USER_AGENT}) as client:
        speed = pagespeed(client) if with_pagespeed else (None, None)
        data = build_report(db, http_fetcher(client), speed=speed)
    report = seo.ingest(db, data, source=SOURCE)
    db.commit()
    log.info("Agent SEO : rapport %s (%d recommandations).", report.report_id, len(data.recommendations))
    return str(report.id)
