"""Agent SEO : analyse quotidienne de xpass.fr (planifiée dans celery_app.py) ou lancée depuis l'admin."""
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.workers.celery_app import celery


@celery.task(name="xpass.seo_agent", acks_late=True)
def seo_agent() -> str | None:
    if not get_settings().seo_agent_enabled:
        return None
    from app.modules.seo import agent

    with SessionLocal() as db:
        return agent.run(db)
