from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

from jinja2 import Environment, FileSystemLoader, select_autoescape

from backend.emails.bots_digest_transport import deliver

logger = logging.getLogger(__name__)

# Directory containing HTML templates
_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

# Jinja2 environment for rendering email templates
_env = Environment(
    loader=FileSystemLoader(_TEMPLATES_DIR),
    autoescape=select_autoescape(["html", "xml"]),
)


@dataclass
class PensionReport:
    """Data required to render a pension report email."""

    owner_name: str
    stats: Dict[str, str]
    scenarios: List[Dict[str, str]]
    alerts: List[str] = field(default_factory=list)


def render_pension_report(report: PensionReport) -> str:
    """Render the pension report email HTML from a template."""

    template = _env.get_template("pension_report.html")
    return template.render(
        owner_name=report.owner_name,
        stats=report.stats,
        scenarios=report.scenarios,
        alerts=report.alerts,
    )


def send_pension_report_email(user_email: str, report: PensionReport) -> None:
    """Deliver the pension report through the configured digest transport (SMTP or dry-run)."""

    deliver(user_email, f"Pension Report - {report.owner_name}", render_pension_report(report))
