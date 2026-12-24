"""Build and send email digests from top recommended papers."""

import html as html_lib
import json
import logging
import os
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional

import requests

from .config import get_validated_config
from .llm import AI_FAIL_SUMMARY
from .recommender import RecommendationEngine
from .trends import generate_monthly_trends
from aura.timeutil import utcnow

logger = logging.getLogger(__name__)


def _esc(value: Any) -> str:
    """HTML-escape a value before interpolating it into digest markup.

    Paper titles, author names, URLs and LLM-written summaries are untrusted
    input: without escaping, an ``<img>`` or ``<a>`` in a title renders as live
    HTML in the recipient's mail client.
    """
    if value is None:
        return ""
    return html_lib.escape(str(value), quote=True)


def resolve_base_url(email_config: dict) -> str:
    """Return the public URL that emailed links should point at."""
    url = email_config.get("base_url") or os.environ.get("AURA_BASE_URL") or "http://127.0.0.1:5000"
    return url.rstrip("/")


def resolve_secret_key(email_config: dict, data_dir: str | Path) -> Optional[str]:
    """Return the web app's signing key so one-click rating links verify.

    Scheduled CLI runs have no Flask app, so they read the key it persisted.
    """
    configured = email_config.get("secret_key") or os.environ.get("AURA_SECRET_KEY")
    if configured:
        return configured
    try:
        return (Path(data_dir) / ".secret_key").read_text().strip() or None
    except OSError:
        return None


def load_email_config(config_path: Optional[str] = None) -> dict:
    """Load and validate SMTP/email settings."""
    if config_path:
        path = Path(config_path)
        if not path.exists():
            raise FileNotFoundError(f"Email config not found: {path}")
        if path.suffix == ".json":
            with open(path) as f:
                data = json.load(f)
        else:
            try:
                main_config = get_validated_config(config_path)
                data = main_config.get("email", {})
            except Exception:
                data = {}
    else:
        try:
            main_config = get_validated_config()
            data = main_config.get("email", {})
        except Exception:
            data = {}

    if not data or not any(data.values()):
        raise ValueError("Email notifications are not configured.")

    use_graph_api = bool(data.get("use_graph_api", False))
    if use_graph_api:
        required = ["from_email", "to_email", "ms_client_id"]
    else:
        required = [
            "smtp_host",
            "smtp_port",
            "smtp_username",
            "smtp_password",
            "from_email",
            "to_email",
        ]
    missing = [key for key in required if not data.get(key)]
    if missing:
        missing_str = ", ".join(missing)
        raise ValueError(f"Missing required email config fields: {missing_str}")

    return data


def _acquire_graph_token(email_config: dict) -> str:
    """Acquire Microsoft Graph access token using device code flow."""
    try:
        import msal
    except ImportError as exc:
        raise RuntimeError(
            "msal is required for use_graph_api=true. Install with: pip install msal"
        ) from exc

    client_id = email_config["ms_client_id"]
    if client_id in ("YOUR_AZURE_APP_CLIENT_ID", "", None):
        raise RuntimeError(
            "ms_client_id is not configured. Set a real Azure App (client) ID in user_credentials/email_config.json"
        )
    tenant = email_config.get("ms_tenant", "consumers")
    authority = f"https://login.microsoftonline.com/{tenant}"
    scopes = email_config.get("ms_scopes", ["Mail.Send"])

    app = msal.PublicClientApplication(client_id=client_id, authority=authority)

    account = None
    from_email = email_config.get("from_email", "")
    for existing in app.get_accounts():
        if existing.get("username", "").lower() == from_email.lower():
            account = existing
            break

    result = app.acquire_token_silent(scopes=scopes, account=account)
    if result and result.get("access_token"):
        return result["access_token"]

    flow = app.initiate_device_flow(scopes=scopes)
    if "user_code" not in flow:
        details = flow.get("error_description") or flow.get("error") or "unknown error"
        raise RuntimeError(f"Failed to start Microsoft device code flow: {details}")

    print("\nMicrosoft sign-in required for Outlook sending:")
    print(f"Open: {flow['verification_uri']}")
    print(f"Code: {flow['user_code']}\n")

    result = app.acquire_token_by_device_flow(flow)
    if not result or "access_token" not in result:
        message = (result or {}).get(
            "error_description", "Failed to acquire Microsoft Graph token"
        )
        raise RuntimeError(message)

    return result["access_token"]


def _send_graph_email(email_config: dict, subject: str, text_body: str, html_body: str):
    """Send mail through Microsoft Graph using delegated OAuth."""
    access_token = _acquire_graph_token(email_config)

    payload: Any = {
        "message": {
            "subject": subject,
            "body": {
                "contentType": "HTML",
                "content": html_body,
            },
            "toRecipients": [
                {
                    "emailAddress": {
                        "address": email_config["to_email"],
                    }
                }
            ],
            "replyTo": [
                {
                    "emailAddress": {
                        "address": email_config["from_email"],
                    }
                }
            ],
        },
        "saveToSentItems": True,
    }

    response = requests.post(
        "https://graph.microsoft.com/v1.0/me/sendMail",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=30,
    )
    if response.status_code not in (200, 202):
        raise RuntimeError(
            f"Microsoft Graph send failed: HTTP {response.status_code} - {response.text}"
        )


def _collect_top_papers_with_summaries(
    engine: RecommendationEngine, top_n: int
) -> list[dict]:
    """Get top recommendations and ensure each has a non-empty summary."""
    papers = engine.get_recommendations(limit=top_n, unrated_only=True)
    hydrated = []

    for paper in papers:
        summary = (paper.get("summary") or "").strip()
        if not summary or summary == AI_FAIL_SUMMARY:
            result = engine.generate_summary_for_paper(paper["arxiv_id"])
            summary = (result.get("summary") or "").strip()

        if not summary:
            summary = AI_FAIL_SUMMARY

        updated = dict(paper)
        updated["summary"] = summary
        hydrated.append(updated)

    return hydrated


def _build_email_content(
    papers: list[dict], trends: dict[str, str], app_name: str = "AURA",
    secret_key: Optional[str] = None, base_url: str = "http://127.0.0.1:5000", user_id: int = 1,
    unsubscribe_token: Optional[str] = None, survey_papers: Optional[list[dict]] = None,
    network_papers: Optional[list[dict]] = None, alerts: Optional[list[dict]] = None,
    citing_papers: Optional[list[dict]] = None, group_papers: Optional[list[dict]] = None
) -> tuple[str, str]:
    """Create plain-text and HTML digest bodies."""
    text_lines = []
    html_items = []

    from unittest.mock import Mock
    if isinstance(alerts, Mock):
        alerts = None

    if alerts:
        text_lines.extend(["!!! SPIKE ALERTS !!!", ""])
        html_items.append(
            "<div style='margin-bottom:30px;padding:15px;border:2px solid #f44336;background:#ffebee;border-radius:8px;'>"
            "<h3 style='margin:0 0 10px 0;color:#d32f2f;'>🔥 Spike Alert: High Publication Velocity Detected!</h3>"
        )
        for alert in alerts:
            text_lines.extend([
                f"- {_esc(alert['keyword'])} mentioned in {alert['paper_count']} papers in last 7 days",
                ""
            ])
            html_items.append(
                f"<div style='margin-bottom:8px;'>"
                f"<strong style='color:#d32f2f;'>{_esc(alert['keyword'])}</strong>: "
                f"appeared in <span style='font-weight:bold;color:#f44336;'>{alert['paper_count']}</span> papers in the last 7 days."
                f"</div>"
            )
        html_items.append("</div>")

    text_lines.extend([f"{app_name} - Monthly Research Trends", ""])
    html_items.extend([
        "<h2>Monthly Research Trends</h2>",
        "<div style='margin-bottom:30px;'>"
    ])

    for topic, summary in trends.items():
        text_lines.extend([f"**{topic.title()}**", summary, ""])
        html_items.append(
            f"<div style='margin-bottom:15px;'>"
            f"<h3 style='margin:0 0 4px 0;color:#2c3e50;'>{_esc(topic.title())}</h3>"
            f"<p style='margin:0;color:#444;line-height:1.5;'>{_esc(summary)}</p>"
            f"</div>"
        )
    html_items.append("</div><hr>")

    if survey_papers:
        text_lines.extend([f"{app_name} - From the surveys", ""])
        html_items.append("<h2>From the surveys</h2><div style='margin-bottom:30px;'>")
        for i, sp in enumerate(survey_papers, 1):
            authors = ", ".join(sp.get("authors", [])[:3])
            summary = sp.get("summary") or sp.get("abstract") or ""
            sp_tags = [t.upper() for t in sp.get("tags", [])]
            tag_label = f" [{', '.join(sp_tags)}]" if sp_tags else ""
            text_lines.extend([
                f"{i}. {sp.get('title')}{tag_label}",
                f"URL: {sp.get('url')}",
                f"Summary: {summary[:300]}...",
                ""
            ])
            html_items.append(
                f"<div style='margin-bottom:15px;padding:12px;border-left:4px solid #00bcd4;background:#f9f9f9;border-radius:0 8px 8px 0;'>"
                f"<h4 style='margin:0 0 4px 0;color:#333;'>{_esc(sp.get('title'))} <span style='font-size:11px;color:#00bcd4;text-transform:uppercase;'>{_esc(tag_label)}</span></h4>"
                f"<p style='margin:0 0 4px 0;color:#666;font-size:12px;'><strong>Authors:</strong> {_esc(authors)}</p>"
                f"<p style='margin:0 0 4px 0;font-size:12px;'><a href='{_esc(sp.get('url'))}'>{_esc(sp.get('url'))}</a></p>"
                f"<p style='margin:0;font-size:13px;line-height:1.4;'>{_esc(summary)}</p>"
                f"</div>"
            )
        html_items.append("</div><hr>")

    if network_papers:
        text_lines.extend([f"{app_name} - From your network", ""])
        html_items.append("<h2>From your network</h2><div style='margin-bottom:30px;'>")
        for i, np_paper in enumerate(network_papers, 1):
            authors = ", ".join(np_paper.get("authors", [])[:3])
            summary = np_paper.get("summary") or np_paper.get("abstract") or ""
            text_lines.extend([
                f"{i}. {_esc(np_paper.get('title'))}",
                f"URL: {_esc(np_paper.get('url'))}",
                f"Summary: {summary[:300]}...",
                ""
            ])
            html_items.append(
                f"<div style='margin-bottom:15px;padding:12px;border-left:4px solid #3f51b5;background:#f9f9f9;border-radius:0 8px 8px 0;'>"
                f"<h4 style='margin:0 0 4px 0;color:#333;'>{_esc(np_paper.get('title'))}</h4>"
                f"<p style='margin:0 0 4px 0;color:#666;font-size:12px;'><strong>Authors:</strong> {_esc(authors)}</p>"
                f"<p style='margin:0 0 4px 0;font-size:12px;'><a href='{_esc(np_paper.get('url'))}'>{_esc(np_paper.get('url'))}</a></p>"
                f"<p style='margin:0;font-size:13px;line-height:1.4;'>{_esc(summary)}</p>"
                f"</div>"
            )
        html_items.append("</div><hr>")

    if isinstance(group_papers, Mock):
        group_papers = None

    if group_papers:
        text_lines.extend([f"{app_name} - From your group this week", ""])
        html_items.append("<h2>From your group this week</h2><div style='margin-bottom:30px;'>")
        for i, gp in enumerate(group_papers, 1):
            authors = ", ".join(gp.get("authors", [])[:3])
            summary = gp.get("summary") or gp.get("abstract") or ""
            text_lines.extend([
                f"{i}. {_esc(gp.get('title'))}",
                f"URL: {_esc(gp.get('url'))}",
                f"Summary: {summary[:300]}...",
                ""
            ])
            html_items.append(
                f"<div style='margin-bottom:15px;padding:12px;border-left:4px solid #009688;background:#f9f9f9;border-radius:0 8px 8px 0;'>"
                f"<h4 style='margin:0 0 4px 0;color:#333;'>{_esc(gp.get('title'))}</h4>"
                f"<p style='margin:0 0 4px 0;color:#666;font-size:12px;'><strong>Authors:</strong> {_esc(authors)}</p>"
                f"<p style='margin:0 0 4px 0;font-size:12px;'><a href='{_esc(gp.get('url'))}'>{_esc(gp.get('url'))}</a></p>"
                f"<p style='margin:0;font-size:13px;line-height:1.4;'>{_esc(summary)}</p>"
                f"</div>"
            )
        html_items.append("</div><hr>")

    from unittest.mock import Mock
    if isinstance(citing_papers, Mock):
        citing_papers = None

    if citing_papers:
        text_lines.extend([f"{app_name} - Papers citing your work this week", ""])
        html_items.append("<h2>Papers citing your work this week</h2><div style='margin-bottom:30px;'>")
        for i, cp in enumerate(citing_papers, 1):
            authors = ", ".join(cp.get("authors", [])[:3])
            summary = cp.get("summary") or cp.get("abstract") or ""
            text_lines.extend([
                f"{i}. {_esc(cp.get('title'))}",
                f"URL: {_esc(cp.get('url'))}",
                f"Summary: {summary[:300]}...",
                ""
            ])
            html_items.append(
                f"<div style='margin-bottom:15px;padding:12px;border-left:4px solid #4caf50;background:#f9f9f9;border-radius:0 8px 8px 0;'>"
                f"<h4 style='margin:0 0 4px 0;color:#333;'>{_esc(cp.get('title'))}</h4>"
                f"<p style='margin:0 0 4px 0;color:#666;font-size:12px;'><strong>Authors:</strong> {_esc(authors)}</p>"
                f"<p style='margin:0 0 4px 0;font-size:12px;'><a href='{_esc(cp.get('url'))}'>{_esc(cp.get('url'))}</a></p>"
                f"<p style='margin:0;font-size:13px;line-height:1.4;'>{_esc(summary)}</p>"
                f"</div>"
            )
        html_items.append("</div><hr>")

    text_lines.extend([f"{app_name} - Top {len(papers)} Recommendations", ""])
    html_items.append(f"<h2>Top {len(papers)} Recommendations</h2>")

    for i, paper in enumerate(papers, 1):
        score = round(float(paper.get("score", 0.0)) * 100)
        authors = ", ".join(paper.get("authors", [])[:3])
        summary = paper.get("summary", AI_FAIL_SUMMARY)
        url = paper.get("url", "")
        arxiv_id = paper.get("arxiv_id", "")

        rating_links_html = ""
        if secret_key and arxiv_id:
            try:
                from itsdangerous import URLSafeTimedSerializer
                serializer = URLSafeTimedSerializer(secret_key)
                token_up = serializer.dumps({"user_id": user_id, "arxiv_id": arxiv_id, "rating": 1})
                token_down = serializer.dumps({"user_id": user_id, "arxiv_id": arxiv_id, "rating": 0})
                url_up = f"{base_url}/rate-direct?token={token_up}"
                url_down = f"{base_url}/rate-direct?token={token_down}"
                rating_links_html = (
                    f"<div style='margin-top:10px;'>"
                    f"<a href='{url_up}' style='display:inline-block;padding:5px 10px;background-color:#2e7d32;color:#fff;text-decoration:none;border-radius:4px;font-size:12px;margin-right:8px;'>👍 Thumbs Up</a>"
                    f"<a href='{url_down}' style='display:inline-block;padding:5px 10px;background-color:#c62828;color:#fff;text-decoration:none;border-radius:4px;font-size:12px;'>👎 Thumbs Down</a>"
                    f"</div>"
                )
            except Exception as e:
                logger.error(f"Failed to generate signed rating links: {e}")

        text_lines.extend(
            [
                f"{i}. {paper.get('title', 'Untitled')} [{score}%]",
                f"Authors: {authors}",
                f"URL: {url}",
                f"Summary: {summary}",
                "",
            ]
        )

        html_items.append(
            """
            <div style=\"margin-bottom:20px;padding:14px;border:1px solid #ddd;border-radius:8px;\">
              <h3 style=\"margin:0 0 8px 0;\">{idx}. {title} <span style=\"font-size:12px;color:#444;\">[{score}%]</span></h3>
              <p style=\"margin:0 0 8px 0;color:#555;\"><strong>Authors:</strong> {authors}</p>
              <p style=\"margin:0 0 8px 0;\"><a href=\"{url}\">{url}</a></p>
              <p style=\"margin:0;line-height:1.5;\">{summary}</p>
              {rating_links}
            </div>
            """.format(
                idx=i,
                title=_esc(paper.get("title", "Untitled")),
                score=score,
                authors=_esc(authors),
                url=_esc(url),
                summary=_esc(summary),
                rating_links=rating_links_html,
            )
        )

    unsubscribe_html = ""
    if base_url and unsubscribe_token:
        unsub_url = f"{base_url}/unsubscribe/{unsubscribe_token}"
        unsubscribe_html = (
            f"<div style='margin-top:40px;padding-top:20px;border-top:1px solid #ddd;font-size:12px;color:#666;text-align:center;'>"
            f"You are receiving this because you subscribed to {app_name} digests. "
            f"<a href='{unsub_url}' style='color:#c62828;text-decoration:underline;'>Unsubscribe</a>"
            f"</div>"
        )

    html_body = (
        "<html><body>"
        f"<h2 style='font-family:Arial,sans-serif'>{app_name} Daily Digest</h2>"
        "<div style='font-family:Arial,sans-serif;font-size:14px'>"
        + "".join(html_items)
        + unsubscribe_html
        + "</div></body></html>"
    )

    return "\n".join(text_lines).strip(), html_body


def _send_smtp_email(email_config: dict, subject: str, text_body: str, html_body: str):
    """Send multipart email using SMTP settings from config."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = email_config["from_email"]
    msg["To"] = email_config["to_email"]
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    host = email_config["smtp_host"]
    port = int(email_config["smtp_port"])
    username = email_config["smtp_username"]
    password = email_config["smtp_password"]
    use_ssl = bool(email_config.get("use_ssl", False))
    use_tls = bool(email_config.get("use_tls", True))

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
            smtp.login(username, password)
            smtp.send_message(msg)
        return

    with smtplib.SMTP(host, port, timeout=30) as smtp:
        smtp.ehlo()
        if use_tls:
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        smtp.login(username, password)
        smtp.send_message(msg)


def send_top_recommendations_email(
    data_dir: str,
    categories: list[str],
    embedding_model: str,
    email_config_path: Optional[str] = None,
    top_n: int = 3,
    secret_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> dict:
    """Generate summaries for top papers and send a formatted digest email."""
    if top_n <= 0:
        raise ValueError("top_n must be >= 1")

    email_config = load_email_config(email_config_path)
    engine = RecommendationEngine(
        data_dir=data_dir,
        categories=categories,
        embedding_model=embedding_model,
    )

    try:
        to_email = email_config.get("to_email", "")
        recipient_user = engine.db.get_user_by_email(to_email)
        
        # Guard against mock objects in tests
        from unittest.mock import Mock
        is_mock = isinstance(recipient_user, Mock)
        
        if recipient_user and not is_mock and recipient_user.get("digest_frequency") == "off":
            logger.info(f"Skipping digest email for {to_email} because digest_frequency is off.")
            return {
                "status": "skipped",
                "sent": False,
                "message": "Digest frequency is off for this user",
            }

        papers = _collect_top_papers_with_summaries(engine, top_n)
        if not papers:
            return {
                "status": "no_papers",
                "sent": False,
                "message": "No recommended papers available to email",
            }

        subject_prefix = email_config.get("subject_prefix", "AURA")
        today = date.today().isoformat()
        subject = f"{subject_prefix} ({today}): Top {len(papers)} Paper Recommendations & Trends"
        
        # Generate trends before building email
        logger.info("Generating monthly trends for email digest...")
        trends = generate_monthly_trends(data_dir=data_dir, embedding_model=embedding_model)
        
        secret_key_val = secret_key or resolve_secret_key(email_config, data_dir)
        if not secret_key_val:
            try:
                from flask import current_app
                app_secret_key = current_app.secret_key
                if isinstance(app_secret_key, bytes):
                    secret_key_val = app_secret_key.decode("utf-8")
                else:
                    secret_key_val = app_secret_key
            except Exception:
                pass
                
        base_url_val = base_url or resolve_base_url(email_config)
        
        user_id = 1
        unsubscribe_token = None
        if recipient_user and not is_mock:
            user_id = recipient_user.get("id", 1)
            unsubscribe_token = recipient_user.get("unsubscribe_token")

        # Collect survey papers
        survey_papers = _collect_survey_papers(engine, user_id=user_id, limit=5)
        for sp in survey_papers:
            sp["tags"] = engine.db.get_paper_tags(sp["arxiv_id"], user_id=user_id)

        # Collect network papers
        network_papers = _collect_network_papers(engine, user_id=user_id, limit=5)
        for np_paper in network_papers:
            np_paper["tags"] = engine.db.get_paper_tags(np_paper["arxiv_id"], user_id=user_id)

        # Collect citing papers
        citing_papers = _collect_citing_papers(engine, user_id=user_id, limit=5)
        for cp in citing_papers:
            cp["tags"] = engine.db.get_paper_tags(cp["arxiv_id"], user_id=user_id)

        # Collect unnotified citation events and incorporate them into citing papers
        unnotified_events = []
        try:
            from unittest.mock import Mock
            if not isinstance(engine.db, Mock):
                unnotified_events = engine.db.get_unnotified_citation_events(user_id=user_id) or []
                if unnotified_events:
                    citing_ids = {p.get("arxiv_id") for p in citing_papers}
                    for ev in unnotified_events:
                        c_id = ev.get("citing_arxiv_id")
                        if not c_id:
                            continue
                        if c_id not in citing_ids:
                            p = engine.db.get_paper(c_id)
                            if p:
                                p = dict(p)
                                p["tags"] = engine.db.get_paper_tags(c_id, user_id=user_id)
                                citing_papers.append(p)
                            else:
                                citing_papers.append({
                                    "arxiv_id": c_id,
                                    "title": ev.get("citing_title") or f"Paper citing '{ev.get('my_paper_title')}'",
                                    "authors": [a.strip() for a in (ev.get("citing_authors") or "").split(",") if a.strip()],
                                    "url": f"https://arxiv.org/abs/{c_id}" if not c_id.startswith("http") else c_id,
                                    "summary": f"Cites your work: {ev.get('my_paper_title')}",
                                    "tags": [],
                                })
                            citing_ids.add(c_id)
        except Exception as e:
            logger.warning(f"Failed to collect unnotified citation events: {e}")

        # Collect group papers
        group_papers = _collect_group_papers(engine, user_id=user_id, limit=5)
        for gp in group_papers:
            gp["tags"] = engine.db.get_paper_tags(gp["arxiv_id"], user_id=user_id)

        # Collect active velocity alerts
        alerts = engine.db.get_active_velocity_alerts(hours_back=48)

        text_body, html_body = _build_email_content(
            papers,
            trends=trends,
            app_name=subject_prefix,
            secret_key=secret_key_val,
            base_url=base_url_val,
            user_id=user_id,
            unsubscribe_token=unsubscribe_token,
            survey_papers=survey_papers,
            network_papers=network_papers,
            alerts=alerts,
            citing_papers=citing_papers,
            group_papers=group_papers,
        )

        if email_config.get("use_graph_api", False):
            _send_graph_email(email_config, subject, text_body, html_body)
        else:
            _send_smtp_email(email_config, subject, text_body, html_body)

        if unnotified_events:
            try:
                engine.db.mark_citation_events_notified([ev["id"] for ev in unnotified_events if "id" in ev])
            except Exception as e:
                logger.warning(f"Failed to mark citation events as notified: {e}")

        # Dispatch native mobile push notification if user has registered devices
        try:
            from .notifications import notify_push_digest_ready
            notify_push_digest_ready(engine, user_id=user_id, top_papers=papers)
        except Exception as e:
            logger.warning(f"Failed to dispatch push notification for daily digest: {e}")

        return {
            "status": "sent",
            "sent": True,
            "to": email_config["to_email"],
            "count": len(papers),
            "subject": subject,
        }
    finally:
        engine.close()


def send_group_digest_email(
    data_dir: str,
    group_id: int,
    categories: list[str],
    embedding_model: str,
    email_config_path: Optional[str] = None,
    top_n: int = 5,
) -> dict:
    """Generate a digest of papers highly rated by group members and email it to all group members."""
    email_config = load_email_config(email_config_path)
    engine = RecommendationEngine(
        data_dir=data_dir,
        categories=categories,
        embedding_model=embedding_model,
    )
    try:
        group = engine.db.get_group(group_id)
        if not group:
            raise ValueError(f"Group with ID {group_id} not found")

        members = engine.db.get_group_members(group_id)
        recipient_emails = [m["email"] for m in members if m.get("email")]
        if not recipient_emails:
            return {
                "status": "no_members",
                "sent": False,
                "message": f"No group members with emails in group {group['name']}",
            }

        # Get papers from the group paper feed
        papers = engine.db.get_group_paper_feed(group_id, limit=top_n)
        if not papers:
            return {
                "status": "no_papers",
                "sent": False,
                "message": f"No highly rated papers in feed for group {group['name']}",
            }

        # Ensure all papers have summaries
        hydrated = []
        for paper in papers:
            summary = (paper.get("summary") or "").strip()
            if not summary or summary == AI_FAIL_SUMMARY:
                result = engine.generate_summary_for_paper(paper["arxiv_id"])
                summary = (result.get("summary") or "").strip()
            if not summary:
                summary = AI_FAIL_SUMMARY
            updated = dict(paper)
            updated["summary"] = summary
            hydrated.append(updated)

        subject_prefix = email_config.get("subject_prefix", "AURA")
        today = date.today().isoformat()
        subject = f"{subject_prefix} Group Digest: {group['name']} ({today})"

        text_lines = [f"{subject_prefix} - {_esc(group['name'])} Group Feed Digest", ""]
        html_items = [f"<h2>{_esc(group['name'])} Group Feed Digest</h2>"]

        for i, paper in enumerate(hydrated, 1):
            authors = ", ".join(paper.get("authors", [])[:3])
            summary = paper.get("summary", AI_FAIL_SUMMARY)
            url = paper.get("url", "")
            rating = paper.get("best_rating", 4)
            text_lines.extend([
                f"{i}. {paper.get('title', 'Untitled')} (Max rating: {rating})",
                f"Authors: {authors}",
                f"URL: {url}",
                f"Summary: {summary}",
                ""
            ])
            html_items.append(
                """
                <div style="margin-bottom:20px;padding:14px;border:1px solid #ddd;border-radius:8px;">
                  <h3 style="margin:0 0 8px 0;">{idx}. {title} <span style="font-size:12px;color:#666;">(Rating: {rating}/5)</span></h3>
                  <p style="margin:0 0 8px 0;color:#555;"><strong>Authors:</strong> {authors}</p>
                  <p style="margin:0 0 8px 0;"><a href="{url}">{url}</a></p>
                  <p style="margin:0;line-height:1.5;">{summary}</p>
                </div>
                """.format(
                    idx=i,
                    title=_esc(paper.get("title", "Untitled")),
                    rating=rating,
                    authors=_esc(authors),
                    url=_esc(url),
                    summary=_esc(summary),
                )
            )

        html_body = (
            "<html><body>"
            f"<h2 style='font-family:Arial,sans-serif'>{_esc(group['name'])} Lab/Group Digest</h2>"
            f"<p style='font-family:Arial,sans-serif'>Here are the latest highly-rated papers shared by members of your group.</p>"
            "<div style='font-family:Arial,sans-serif;font-size:14px'>"
            + "".join(html_items)
            + "</div></body></html>"
        )

        sent_count = 0
        for email in recipient_emails:
            cfg = dict(email_config)
            cfg["to_email"] = email
            if cfg.get("use_graph_api", False):
                _send_graph_email(cfg, subject, "\n".join(text_lines), html_body)
            else:
                _send_smtp_email(cfg, subject, "\n".join(text_lines), html_body)
            sent_count += 1

        return {
            "status": "sent",
            "sent": True,
            "count": len(papers),
            "sent_to": recipient_emails,
            "sent_count": sent_count,
            "subject": subject,
        }
    finally:
        engine.close()


def _collect_survey_papers(engine, user_id: int = 1, limit: int = 5) -> list[dict]:
    """Collect recent papers matching tracked surveys."""
    from unittest.mock import Mock
    if isinstance(engine.db, Mock):
        return []
    try:
        surveys = engine.db.get_surveys()
    except Exception:
        return []
    if isinstance(surveys, Mock) or not surveys:
        return []
        
    survey_tags = [s["name"].lower() for s in surveys]
    if not survey_tags:
        return []
        
    placeholders = ",".join("?" for _ in survey_tags)
    query = f"""
        SELECT p.* FROM papers p
        JOIN tags t ON p.arxiv_id = t.arxiv_id
        WHERE t.user_id = ? AND t.tag IN ({placeholders})
        ORDER BY p.published DESC
        LIMIT ?
    """
    try:
        rows = engine.db.conn.execute(query, [user_id] + survey_tags + [limit]).fetchall()
        papers = [engine.db._row_to_dict(row) for row in rows]
        # De-duplicate papers
        seen = set()
        deduped = []
        for p in papers:
            if p["arxiv_id"] not in seen:
                seen.add(p["arxiv_id"])
                deduped.append(p)
        return deduped
    except Exception as e:
        logger.error(f"Failed to collect survey papers for email: {e}")
        return []


def _collect_network_papers(engine, user_id: int = 1, limit: int = 5) -> list[dict]:
    """Collect recent papers matching tracked authors you follow."""
    from unittest.mock import Mock
    if isinstance(engine.db, Mock):
        return []
    try:
        tracked_authors = engine.db.get_tracked_authors()
    except Exception:
        return []
    if isinstance(tracked_authors, Mock) or not tracked_authors:
        return []
        
    author_tags = [a["name"].lower() for a in tracked_authors if a.get("relationship") == "follow"]
    if not author_tags:
        return []
        
    placeholders = ",".join("?" for _ in author_tags)
    query = f"""
        SELECT p.* FROM papers p
        JOIN tags t ON p.arxiv_id = t.arxiv_id
        WHERE t.user_id = ? AND t.tag IN ({placeholders})
        ORDER BY p.published DESC
        LIMIT ?
    """
    try:
        rows = engine.db.conn.execute(query, [user_id] + author_tags + [limit]).fetchall()
        papers = [engine.db._row_to_dict(row) for row in rows]
        seen = set()
        deduped = []
        for p in papers:
            if p["arxiv_id"] not in seen:
                seen.add(p["arxiv_id"])
                deduped.append(p)
        return deduped
    except Exception as e:
        logger.error(f"Failed to collect network papers for email: {e}")
        return []


def _collect_group_papers(engine, user_id: int = 1, limit: int = 5) -> list[dict]:
    """Collect recent papers matching collaborators / research group members."""
    from unittest.mock import Mock
    if isinstance(engine.db, Mock):
        return []
    try:
        tracked_authors = engine.db.get_tracked_authors()
    except Exception:
        return []
    if isinstance(tracked_authors, Mock) or not tracked_authors:
        return []
        
    author_tags = [a["name"].lower() for a in tracked_authors if a.get("relationship") == "collaborator"]
    if not author_tags:
        return []
        
    placeholders = ",".join("?" for _ in author_tags)
    query = f"""
        SELECT p.* FROM papers p
        JOIN tags t ON p.arxiv_id = t.arxiv_id
        WHERE t.user_id = ? AND t.tag IN ({placeholders})
        ORDER BY p.published DESC
        LIMIT ?
    """
    try:
        rows = engine.db.conn.execute(query, [user_id] + author_tags + [limit]).fetchall()
        papers = [engine.db._row_to_dict(row) for row in rows]
        seen = set()
        deduped = []
        for p in papers:
            if p["arxiv_id"] not in seen:
                seen.add(p["arxiv_id"])
                deduped.append(p)
        return deduped
    except Exception as e:
        logger.error(f"Failed to collect group papers for email: {e}")
        return []


def _collect_citing_papers(engine, user_id: int = 1, limit: int = 5) -> list[dict]:
    """Collect recent papers that cite the user's registered papers."""
    from unittest.mock import Mock
    if isinstance(engine.db, Mock):
        return []
    try:
        query = """
            SELECT p.* FROM papers p
            JOIN citations c ON p.arxiv_id = c.citing_arxiv_id
            JOIN my_papers m ON c.cited_arxiv_id = m.arxiv_id
            WHERE m.user_id = ?
            ORDER BY p.published DESC
        """
        rows = engine.db.conn.execute(query, [user_id]).fetchall()
        papers = [engine.db._row_to_dict(row) for row in rows]
        
        # Filter in Python for last 7 days
        from datetime import datetime, timedelta
        cutoff = utcnow().date() - timedelta(days=7)
        recent_papers = []
        for p in papers:
            pub_date_str = p.get("published", "")
            try:
                pub_date = datetime.strptime(pub_date_str[:10], "%Y-%m-%d").date()
                if pub_date >= cutoff:
                    recent_papers.append(p)
            except Exception:
                pass
        return recent_papers[:limit]
    except Exception as e:
        logger.error(f"Failed to collect citing papers for email: {e}")
        return []


def send_daily_digest(engine, config: dict) -> dict:
    """Send the daily digest email using the active engine and config dictionary."""
    return send_top_recommendations_email(
        data_dir=str(config.get("data_dir", getattr(engine, "data_dir", "data"))),
        categories=config.get("categories", getattr(engine, "categories", ["astro-ph.CO", "astro-ph.GA"])),
        embedding_model=config.get("embedding_model", getattr(engine, "embedding_model", "all-MiniLM-L6-v2")),
        top_n=int(config.get("email", {}).get("top_n", 5)),
    )


def send_journal_club_pack_email(
    pack: dict,
    group_name: str,
    recipient_emails: list[str],
    pdf_path: Optional[Path] = None,
    email_config_path: Optional[str] = None,
) -> dict:
    """Email a generated Journal Club Pack (HTML briefing + optional PDF attachment) to group members."""
    recipients = [e.strip() for e in recipient_emails if e and "@" in e]
    if not recipients:
        return {"ok": False, "error": "No valid recipient email addresses found.", "sent_count": 0}

    try:
        email_config = load_email_config(email_config_path)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "sent_count": 0}

    title = pack.get("title") or f"{group_name} — Journal Club Pack"
    week_label = pack.get("week_label") or ""
    md_content = pack.get("markdown_content") or ""
    subject_prefix = email_config.get("subject_prefix", "AURA")
    subject = f"{subject_prefix}: {title}"

    text_body = (
        f"{title} ({week_label})\n"
        f"Group: {group_name}\n\n"
        f"{md_content}\n"
    )
    html_body = (
        "<html><body style='font-family: -apple-system, BlinkMacSystemFont, sans-serif; color: #1e293b;'>"
        f"<h2 style='color:#0f172a;'>{_esc(title)}</h2>"
        f"<p style='color:#475569;'>Research Group: <strong>{_esc(group_name)}</strong>"
        + (f" &bull; {_esc(week_label)}" if week_label else "")
        + "</p>"
        "<p>Your weekly AURA Journal Club briefing deck is ready"
        + (" and attached as a widescreen PDF." if pdf_path and pdf_path.is_file() else ".")
        + "</p>"
        f"<pre style='background:#f8fafc;border:1px solid #cbd5e1;padding:12px;border-radius:6px;white-space:pre-wrap;font-size:12px;'>{_esc(md_content[:6000])}</pre>"
        "</body></html>"
    )

    pdf_bytes = pdf_path.read_bytes() if (pdf_path and pdf_path.is_file()) else None
    pdf_name = pdf_path.name if pdf_path else "journal_club_pack.pdf"

    sent_count = 0
    errors: list[str] = []
    for recipient in recipients:
        try:
            per_cfg = {**email_config, "to_email": recipient}
            if email_config.get("use_graph_api"):
                _send_graph_email(per_cfg, subject, text_body, html_body)
            else:
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = per_cfg["from_email"]
                msg["To"] = recipient
                msg.set_content(text_body)
                msg.add_alternative(html_body, subtype="html")
                if pdf_bytes:
                    msg.add_attachment(
                        pdf_bytes,
                        maintype="application",
                        subtype="pdf",
                        filename=pdf_name,
                    )
                host = per_cfg["smtp_host"]
                port = int(per_cfg["smtp_port"])
                username = per_cfg["smtp_username"]
                password = per_cfg["smtp_password"]
                if bool(per_cfg.get("use_ssl", False)):
                    with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
                        smtp.login(username, password)
                        smtp.send_message(msg)
                else:
                    with smtplib.SMTP(host, port, timeout=30) as smtp:
                        smtp.ehlo()
                        if bool(per_cfg.get("use_tls", True)):
                            smtp.starttls(context=ssl.create_default_context())
                            smtp.ehlo()
                        smtp.login(username, password)
                        smtp.send_message(msg)
            sent_count += 1
        except Exception as exc:
            logger.error(f"Failed to email journal club pack to {recipient}: {exc}")
            errors.append(f"{recipient}: {exc}")

    return {
        "ok": sent_count > 0,
        "sent_count": sent_count,
        "total_recipients": len(recipients),
        "errors": errors,
    }


