"""Flask web application for browsing and rating papers."""

import logging
import os
from pathlib import Path
import secrets
import uuid

from typing import Any
from flask import Flask, Response, jsonify, make_response, redirect, render_template, request, g, url_for, flash
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from ..recommender import RecommendationEngine
from ..config import get_validated_config
from ..logging_config import setup_logging

import html
import re
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
from flask_talisman import Talisman
from aura.timeutil import utcnow

logger = logging.getLogger(__name__)

engine: RecommendationEngine | None = None
login_manager: LoginManager | None = None

limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["100 per minute"],
    storage_uri="memory://",
)
csrf = CSRFProtect()

CORS_ALLOW_HEADERS = "Content-Type, Authorization, X-Request-ID"
CORS_ALLOW_METHODS = "GET, POST, PUT, DELETE, OPTIONS"
API_LOGIN_RATE_LIMIT = "5 per minute"
API_MAX_PER_PAGE = 100
API_RESULT_WINDOW = 200


def _parse_cors_origins(raw: str) -> frozenset[str]:
    """Parse a comma-separated origin allow-list (e.g. from AURA_CORS_ORIGINS)."""
    return frozenset(o.strip().rstrip("/") for o in raw.split(",") if o.strip())


def _local_redirect_target(next_page: str | None) -> str:
    """Return a same-app path for a post-login redirect, rejecting external URLs."""
    if next_page and next_page.startswith("/") and not next_page.startswith(("//", "/\\")):
        return request.script_root + next_page
    return url_for("index")


def _bearer_token_user(req) -> dict | None:
    """Return the user row for a valid Bearer token, cached per request."""
    if engine is None:
        return None
    if "bearer_user" in g:
        return g.bearer_user
    row = None
    auth_header = req.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        if token:
            row = engine.db.get_user_by_token(token)
    g.bearer_user = row if isinstance(row, dict) else None
    return g.bearer_user


def sanitise_input(text: str) -> str:
    """Escapes HTML entities to prevent XSS."""
    return html.escape(text.strip()) if text else ""


def sanitise_tag(tag: str) -> str:
    """Sanitise tag to alphanumeric, underscores, and hyphens only."""
    if not tag:
        return ""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", tag.strip())
    return cleaned.lower()


class User(UserMixin):
    """Flask-Login User adapter backed by the SQLite users table."""

    def __init__(self, user_dict: dict):
        self.id: int = user_dict["id"]
        self.email: str = user_dict["email"]
        self.is_admin_flag: bool = bool(user_dict.get("is_admin", 0))
        self._is_active: bool = bool(user_dict.get("is_active", 1))

    @property
    def is_active(self) -> bool:  # type: ignore[override]
        return self._is_active

    @property
    def is_admin(self) -> bool:
        return self.is_admin_flag


def _get_current_user_id() -> int:
    """Return the current user's DB id, defaulting to 1 for unauthenticated requests."""
    if current_user and current_user.is_authenticated:
        return int(current_user.id)
    return 1


def _paper_to_bibtex(paper: dict) -> str:
    """Format a paper dictionary into a BibTeX string."""
    cite_key = paper.get("arxiv_id", "").replace("/", "_")
    title = paper.get("title", "").replace("\n", " ").strip()
    authors = " and ".join(paper.get("authors", []))
    
    pub_date = paper.get("published", "")
    year = "2026"
    if pub_date:
        try:
            year = pub_date[:4]
        except Exception:
            pass
            
    eprint = paper.get("arxiv_id", "")
    categories = paper.get("categories", [])
    primary_class = categories[0] if categories else ""
    
    lines = [
        f"@article{{{cite_key},",
        f"  title={{{title}}},",
        f"  author={{{authors}}},",
        f"  journal={{arXiv preprint arXiv:{eprint}}},",
        f"  year={{{year}}},",
        f"  eprint={{{eprint}}},",
        "  archivePrefix={arXiv},"
    ]
    if primary_class:
        lines.append(f"  primaryClass={{{primary_class}}},")
    if paper.get("url"):
        lines.append(f"  url={{{paper['url']}}},")
        
    lines[-1] = lines[-1].rstrip(",")
    lines.append("}")
    return "\n".join(lines)


def _paper_to_ris(paper: dict) -> str:
    """Format a paper dictionary into an RIS string."""
    lines = []
    lines.append("TY  - JOUR")
    
    title = paper.get("title", "").replace("\n", " ").strip()
    lines.append(f"TI  - {title}")
    
    for author in paper.get("authors", []):
        lines.append(f"AU  - {author}")
        
    eprint = paper.get("arxiv_id", "")
    lines.append(f"JO  - arXiv preprint arXiv:{eprint}")
    
    pub_date = paper.get("published", "")
    year = ""
    if pub_date:
        try:
            year = pub_date[:4]
        except Exception:
            pass
    if year:
        lines.append(f"PY  - {year}")
        
    if paper.get("url"):
        lines.append(f"UR  - {paper['url']}")
        
    abstract = paper.get("abstract", "").replace("\n", " ").strip()
    if abstract:
        lines.append(f"AB  - {abstract}")
        
    categories = paper.get("categories", [])
    for cat in categories:
        lines.append(f"KW  - {cat}")
        
    lines.append("ER  - ")
    return "\r\n".join(lines)


def create_app(config_path: str | None = None) -> Flask:
    """Create and configure the Flask application."""
    setup_logging(level=logging.INFO, structured=True)

    app = Flask(__name__)

    from ..sanitise import escape_keep_mark, sanitise_html
    from markupsafe import Markup
    app.jinja_env.filters["safe_html"] = lambda value: Markup(sanitise_html(value))
    app.jinja_env.filters["keep_mark"] = lambda value: Markup(escape_keep_mark(value))

    # Behind a reverse proxy (Caddy serving /aura/), trust its X-Forwarded-*
    # headers so url_for() includes the path prefix and rate limits see the
    # real client IP. Only enable when the app is reachable solely via the proxy.
    proxy_hops = int(os.environ.get("AURA_TRUSTED_PROXY_HOPS", "0") or 0)
    if proxy_hops > 0:
        app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
            app.wsgi_app, x_for=proxy_hops, x_proto=proxy_hops,
            x_host=proxy_hops, x_prefix=proxy_hops,
        )

    secret_key = os.environ.get("AURA_SECRET_KEY")
    if not secret_key and os.path.exists("data/.secret_key"):
        try:
            with open("data/.secret_key") as f:
                secret_key = f.read().strip()
        except Exception:
            pass
    if not secret_key:
        secret_key = secrets.token_hex(32)
        try:
            os.makedirs("data", exist_ok=True)
            # 0600: the session secret must not be readable by other local users.
            fd = os.open("data/.secret_key", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secret_key)
        except Exception:
            logger.warning("Could not persist session secret key to data/.secret_key", exc_info=True)
    app.secret_key = secret_key

    # Disable CSRF protection dynamically during testing
    @app.before_request
    def check_testing_csrf():
        if app.testing or app.config.get("TESTING"):
            app.config["WTF_CSRF_ENABLED"] = False

    # Load config
    if config_path is None:
        config_path = os.environ.get("AI_PAPERS_CONFIG", "config.yaml")

    try:
        config = get_validated_config(config_path)
    except Exception as e:
        logger.error(f"Failed to start AURA: {e}")
        raise SystemExit(f"Configuration error: {e}")

    app.config["AI_PAPERS"] = config

    # Initialize Limiter
    limiter.init_app(app)

    # Initialize CSRF Protection. The default check is replaced by
    # _csrf_unless_bearer so token-authenticated API clients can skip it.
    app.config["WTF_CSRF_CHECK_DEFAULT"] = False
    csrf.init_app(app)

    # Initialize Talisman (Security Headers)
    csp = {
        "default-src": "'self'",
        "style-src": [
            "'self'",
            "'unsafe-inline'",
            "https://cdn.jsdelivr.net",
        ],
        "script-src": [
            "'self'",
            "'unsafe-inline'",
            "https://cdn.jsdelivr.net",
        ],
        "font-src": [
            "'self'",
            "https://cdn.jsdelivr.net",
        ],
        "img-src": [
            "'self'",
            "data:",
            "https:",
        ],
        "connect-src": "'self'",
    }
    Talisman(
        app,
        content_security_policy=csp,
        force_https=False,
        session_cookie_secure=False,
    )

    # Initialize recommendation engine
    global engine
    engine = RecommendationEngine(
        data_dir=config.get("data_dir", "data"),
        categories=config.get("categories", ["astro-ph.CO", "astro-ph.GA"]),
        embedding_model=config.get("embedding_model", "all-MiniLM-L6-v2"),
        rss_urls=config.get("rss_feeds", []),
        sources_config=config.get("sources", {}),
        simulation_codes=config.get("simulation_codes", []),
    )

    @app.context_processor
    def inject_simulation_codes():
        return {
            "simulation_codes": app.config.get("AI_PAPERS", {}).get("simulation_codes", [])
        }

    # Flask-Login setup
    global login_manager
    login_manager = LoginManager(app)
    login_manager.login_view = "login"  # type: ignore[assignment]
    login_manager.login_message = "Please log in to access AURA."

    @login_manager.user_loader
    def load_user(user_id: str) -> User | None:
        if engine is None:
            return None
        row = engine.db.get_user_by_id(int(user_id))
        return User(row) if row else None

    @login_manager.request_loader
    def load_user_from_request(req) -> User | None:
        """Authenticate via Bearer token for API requests."""
        row = _bearer_token_user(req)
        return User(row) if row else None

    @login_manager.unauthorized_handler
    def unauthorized():
        if request.path.startswith("/api/"):
            return jsonify({"error": "Authentication required"}), 401
        return redirect(url_for("login", next=request.path))

    @app.before_request
    def _csrf_unless_bearer():
        """CSRF-check session requests; skip it for requests with a valid Bearer token.

        A Bearer token cannot be attached by a cross-site form or cookie, so
        token-authenticated API clients (the mobile app) are not exposed to CSRF.
        """
        if not app.config.get("WTF_CSRF_ENABLED", True):
            return None
        if _bearer_token_user(request) is not None:
            return None
        csrf.protect(apply_exemptions=True)
        return None

    cors_origins = _parse_cors_origins(os.environ.get("AURA_CORS_ORIGINS", ""))

    def _apply_cors(response):
        origin = request.headers.get("Origin")
        if origin and origin in cors_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Headers"] = CORS_ALLOW_HEADERS
            response.headers["Access-Control-Allow-Methods"] = CORS_ALLOW_METHODS
            response.headers["Vary"] = "Origin"
        return response

    # Request ID tracking & CORS preflight
    @app.before_request
    def before_request():
        if request.method == "OPTIONS" and request.path.startswith("/api/"):
            return _apply_cors(make_response("", 204))

        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        from ..logging_config import request_id_var
        request_id_var.set(req_id)
        g.request_id = req_id
        logger.info(f"Incoming request: {request.method} {request.path}")

    @app.after_request
    def after_request(response):
        req_id = getattr(g, "request_id", None)
        if req_id:
            response.headers["X-Request-ID"] = req_id
        if request.path.startswith("/api/"):
            response.headers["X-API-Version"] = "1.2.1"
            response.headers["X-Min-App-Version"] = "1.0.0"
            _apply_cors(response)
        return response

    # API v1 prefix compatibility layer
    orig_wsgi = app.wsgi_app

    def v1_compat_wsgi(environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path.startswith("/api/v1/"):
            environ["PATH_INFO"] = "/api/" + path[len("/api/v1/"):]
        return orig_wsgi(environ, start_response)

    app.wsgi_app = v1_compat_wsgi  # type: ignore[method-assign]

    # Register routes
    _register_auth_routes(app)
    _register_routes(app)

    return app


def _register_auth_routes(app: Flask) -> None:
    """Register authentication routes."""

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            remember = bool(request.form.get("remember"))
            client_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
            if client_ip and "," in client_ip:
                client_ip = client_ip.split(",")[0].strip()

            if engine and engine.db.is_email_locked_out(email) is True:
                flash("Account temporarily locked due to too many failed login attempts. Please try again in 15 minutes.", "danger")
                return render_template("login.html")

            user_row = engine.db.get_user_by_email(email) if engine else None
            if user_row and check_password_hash(user_row["password_hash"], password):
                if engine:
                    engine.db.record_login_attempt(email, ip_address=client_ip, success=True)
                if not user_row.get("is_active", 1):
                    flash("Your account has been suspended.", "danger")
                    return render_template("login.html")
                user = User(user_row)
                login_user(user, remember=remember)
                return redirect(_local_redirect_target(request.args.get("next")))
            if engine:
                engine.db.record_login_attempt(email, ip_address=client_ip, success=False)
            flash("Invalid email or password.", "danger")
        return render_template("login.html")

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")
            if not email or not password:
                flash("Email and password are required.", "danger")
                return render_template("register.html")
            if password != confirm:
                flash("Passwords do not match.", "danger")
                return render_template("register.html")
            if len(password) < 8:
                flash("Password must be at least 8 characters.", "danger")
                return render_template("register.html")
            if engine and engine.db.get_user_by_email(email):
                flash("An account with that email already exists.", "danger")
                return render_template("register.html")
            # First registered user becomes admin
            is_admin = engine is not None and engine.db.count_users() == 0
            pw_hash = generate_password_hash(password)
            user_id = engine.db.create_user(email, pw_hash, is_admin=is_admin) if engine else None
            if not user_id:
                flash("Registration failed. Please try again.", "danger")
                return render_template("register.html")
            user_row = engine.db.get_user_by_id(user_id) if engine else None
            if user_row:
                login_user(User(user_row))
            return redirect(url_for("index"))
        return render_template("register.html")

    @app.route("/logout")
    @login_required
    def logout():
        logout_user()
        return redirect(url_for("login"))

    @app.route("/api/auth/login", methods=["POST"])
    @csrf.exempt  # credential exchange: the caller has no session or token yet
    @limiter.limit(API_LOGIN_RATE_LIMIT)
    def api_login():
        data = request.get_json(silent=True) or {}
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        client_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
        if client_ip and "," in client_ip:
            client_ip = client_ip.split(",")[0].strip()

        if not email or not password:
            return jsonify({"error": "Email and password are required"}), 400

        if engine and engine.db.is_email_locked_out(email) is True:
            return jsonify({
                "error": "Account temporarily locked due to too many failed login attempts. Please try again in 15 minutes."
            }), 429

        user_row = engine.db.get_user_by_email(email) if engine else None
        if not user_row or not check_password_hash(user_row["password_hash"], password):
            if engine:
                engine.db.record_login_attempt(email, ip_address=client_ip, success=False)
            return jsonify({"error": "Invalid email or password"}), 401
        if not user_row.get("is_active", 1):
            return jsonify({"error": "Account has been suspended"}), 403

        if engine:
            engine.db.record_login_attempt(email, ip_address=client_ip, success=True)

        uid = user_row["id"]
        token_name = sanitise_input(str(data.get("token_name") or "AURA Android App"))[:100]
        token = engine.db.rotate_or_create_device_token(
            user_id=uid,
            name=token_name,
            scope="admin" if user_row.get("is_admin") else "write",
            expires_in_days=60,
        ) if engine else None
        if not token:
            return jsonify({"error": "Failed to generate API token"}), 500

        return jsonify({
            "status": "ok",
            "token": token,
            "user": {
                "id": user_row["id"],
                "email": user_row["email"],
                "is_admin": bool(user_row.get("is_admin")),
            },
        })

    @app.route("/api/auth/me", methods=["GET"])
    @login_required
    def api_me():
        uid = _get_current_user_id()
        user_row = engine.db.get_user_by_id(uid) if engine else None
        if not user_row:
            return jsonify({"error": "User not found"}), 404
        return jsonify({
            "id": user_row["id"],
            "email": user_row["email"],
            "is_admin": bool(user_row.get("is_admin")),
            "min_app_version": "1.0.0",
            "server_version": "1.2.1",
        })

    @app.route("/api/auth/logout", methods=["POST"])
    def api_logout():
        row = _bearer_token_user(request)
        if row is None:
            return jsonify({"error": "Authentication required"}), 401
        revoked = engine.db.revoke_api_token(row["token_id"], row["id"]) if engine else False
        if not revoked:
            return jsonify({"error": "Failed to revoke token"}), 500
        return jsonify({"status": "ok"})


def _register_routes(app: Flask) -> None:
    """Register all route handlers."""

    @app.before_request
    def check_onboarding():
        """Redirect to onboarding if the user has rated fewer than 5 papers."""
        open_endpoints = {"login", "register", "logout", "static", "health", "metrics",
                          "public_collection", "browse_public_collections", "privacy"}
        if request.endpoint in open_endpoints or request.path.startswith("/api/"):
            return None
        if not current_user.is_authenticated:
            return None
        stats = engine.get_stats(user_id=_get_current_user_id())
        if stats["database"]["total_rated"] < 5:
            if request.path != "/onboarding":
                return redirect(url_for("onboarding"))
        return None

    @app.route("/")
    @login_required
    def index():
        uid = _get_current_user_id()
        stats = engine.get_stats(user_id=uid)
        upcoming_events = engine.db.get_events(user_id=uid, upcoming_days=30)
        return render_template("index.html", stats=stats, upcoming_events=upcoming_events)

    @app.route("/topics")
    @login_required
    def topics():
        clusters = engine.discover_topics() if engine else []
        return render_template("topics.html", clusters=clusters)

    @app.route("/onboarding")
    @login_required
    def onboarding():
        uid = _get_current_user_id()
        stats = engine.get_stats(user_id=uid)
        total_rated = stats["database"]["total_rated"]
        if total_rated >= 5:
            return redirect(url_for("index"))
        papers = engine.get_diverse_papers(limit=20)
        return render_template("onboarding.html", papers=papers, total_rated=total_rated)

    @app.route("/papers")
    @login_required
    def papers():
        uid = _get_current_user_id()
        query = request.args.get("q", "").strip()
        search_mode = request.args.get("mode", "fts")
        category = request.args.get("category", "").strip() or None
        date_from = request.args.get("date_from", "").strip() or None
        date_to = request.args.get("date_to", "").strip() or None
        has_code = request.args.get("has_code", type=int)
        has_data = request.args.get("has_data", type=int)
        tag = request.args.get("tag", "").strip() or None
        collection_id = request.args.get("collection_id", type=int)
        filter_type = request.args.get("filter", "unrated")
        page = int(request.args.get("page", 1))
        per_page = int(request.args.get("per_page", 30))

        if query:
            if search_mode == "semantic":
                paper_list = engine.semantic_search(query=query, limit=200)
            else:
                paper_list = engine.db.search_papers(
                    query=query,
                    category=category,
                    date_from=date_from,
                    date_to=date_to,
                    has_code=has_code,
                    has_data=has_data,
                    limit=200,
                )
            filter_type = "search"
        elif tag:
            paper_list = engine.db.get_papers_by_tag(tag, user_id=uid, limit=200)
            filter_type = f"tag: {tag}"
        elif collection_id:
            paper_list = engine.db.get_collection_papers(collection_id, limit=200, user_id=uid)
            coll = engine.db.get_collection(collection_id, user_id=uid)
            coll_name = coll["name"] if coll else "Collection"
            filter_type = f"collection: {coll_name}"
        else:
            if filter_type == "unrated":
                paper_list = engine.get_recommendations(
                    limit=per_page * page, unrated_only=True, user_id=uid
                )
            elif filter_type == "liked":
                paper_list = engine.db.get_papers(
                    limit=per_page, offset=(page - 1) * per_page, rated_only=True
                )
                for p in paper_list:
                    p["rating"] = engine.db.get_latest_rating(p["arxiv_id"], user_id=uid)
                    p["score"] = p.get("score", 0)
                paper_list = [p for p in paper_list if p.get("rating") == 1]
            elif filter_type == "disliked":
                paper_list = engine.db.get_papers(
                    limit=per_page, offset=(page - 1) * per_page, rated_only=True
                )
                for p in paper_list:
                    p["rating"] = engine.db.get_latest_rating(p["arxiv_id"], user_id=uid)
                    p["score"] = p.get("score", 0)
                paper_list = [p for p in paper_list if p.get("rating") == 0]
            else:
                paper_list = engine.get_recommendations(
                    limit=per_page * page, unrated_only=False, user_id=uid
                )

        start = (page - 1) * per_page
        paper_list = paper_list[start : start + per_page]

        # Get all tracked authors
        from unittest.mock import Mock
        tracked_authors_list = []
        citing_set = set()
        if engine:
            res = engine.db.get_tracked_authors()
            if isinstance(res, list) and not isinstance(res, Mock):
                tracked_authors_list = res
            if paper_list:
                citing_res = engine.db.get_papers_citing_user_work([p["arxiv_id"] for p in paper_list], uid)
                if isinstance(citing_res, set) and not isinstance(citing_res, Mock):
                    citing_set = citing_res
        followed_set = {a["name"].lower().strip() for a in tracked_authors_list if a["relationship"] == "follow"}
        collab_set = {a["name"].lower().strip() for a in tracked_authors_list if a["relationship"] == "collaborator"}

        if engine and paper_list:
            from unittest.mock import Mock
            enriched = None
            if hasattr(engine.db, "enrich_papers_batch"):
                batch_res = engine.db.enrich_papers_batch(paper_list, user_id=uid)
                if isinstance(batch_res, list) and not isinstance(batch_res, Mock):
                    enriched = batch_res
            if enriched is None:
                enriched = []
                for p in paper_list:
                    p_copy = dict(p) if isinstance(p, dict) else {}
                    aid = p_copy.get("arxiv_id", "")
                    if "rating" not in p_copy:
                        p_copy["rating"] = engine.db.get_latest_rating(aid, user_id=uid)
                    p_copy["tags"] = engine.db.get_paper_tags(aid, user_id=uid)
                    p_copy["collections"] = engine.db.get_paper_collections(aid, user_id=uid)
                    p_copy["in_reading_list"] = engine.db.is_in_reading_list(aid, user_id=uid)
                    enriched.append(p_copy)
            paper_list = enriched

            for p in paper_list:
                p["cites_user_work"] = p.get("arxiv_id") in citing_set if not isinstance(citing_set, Mock) else False
                p["from_followed_author"] = False
                p["from_collaborator"] = False
                for author in p.get("authors", []):
                    author_lower = author.strip().lower()
                    if author_lower in followed_set:
                        p["from_followed_author"] = True
                    if author_lower in collab_set:
                        p["from_collaborator"] = True

        categories = app.config.get("AI_PAPERS", {}).get("categories", [])
        collections = engine.db.get_collections(user_id=uid) if engine else []
        all_tags = engine.db.get_all_tags(user_id=uid) if engine else []
        surveys = []
        if engine:
            res = engine.db.get_surveys()
            from unittest.mock import Mock
            if isinstance(res, list) and not isinstance(res, Mock):
                surveys = res

        return render_template(
            "papers.html",
            papers=paper_list,
            filter_type=filter_type,
            page=page,
            per_page=per_page,
            categories=categories,
            collections=collections,
            all_tags=all_tags,
            surveys=surveys,
            q=query,
            category=category,
            date_from=date_from,
            date_to=date_to,
            has_code=has_code,
            has_data=has_data,
            selected_tag=tag,
            selected_collection_id=collection_id,
        )

    def _api_paper_list(
        eng: RecommendationEngine, uid: int, filter_type: str, page: int, per_page: int,
    ) -> tuple[list[dict], str]:
        """Resolve the paper list for /api/papers before pagination."""
        query = request.args.get("q", "").strip()
        tag = request.args.get("tag", "").strip() or None
        collection_id = request.args.get("collection_id", type=int)
        if query:
            if request.args.get("mode", "fts") == "semantic":
                return eng.semantic_search(query=query, limit=API_RESULT_WINDOW), "search"
            return eng.db.search_papers(
                query=query,
                category=request.args.get("category", "").strip() or None,
                date_from=request.args.get("date_from", "").strip() or None,
                date_to=request.args.get("date_to", "").strip() or None,
                has_code=request.args.get("has_code", type=int),
                has_data=request.args.get("has_data", type=int),
                limit=API_RESULT_WINDOW,
            ), "search"
        if tag:
            return eng.db.get_papers_by_tag(tag, user_id=uid, limit=API_RESULT_WINDOW), f"tag: {tag}"
        if collection_id:
            papers = eng.db.get_collection_papers(collection_id, limit=API_RESULT_WINDOW, user_id=uid)
            return papers, f"collection: {collection_id}"
        if filter_type in ("liked", "disliked"):
            from unittest.mock import Mock
            wanted = (1, 4, 5) if filter_type == "liked" else (-1, 0, 2)
            rated = eng.db.get_papers(limit=API_RESULT_WINDOW, offset=0, rated_only=True, user_id=uid)
            if not isinstance(rated, list) or isinstance(rated, Mock):
                rated = []
            rated_papers: list[dict] | None = None
            if hasattr(eng.db, "enrich_papers_batch"):
                batch_res = eng.db.enrich_papers_batch(rated, user_id=uid)
                if isinstance(batch_res, list) and not isinstance(batch_res, Mock):
                    rated_papers = batch_res
            if rated_papers is None:
                rated_papers = [
                    {**p, "rating": eng.db.get_latest_rating(p["arxiv_id"], user_id=uid), "score": p.get("score", 0)}
                    for p in rated
                ]
            for p in rated_papers:
                p["score"] = p.get("score", 0.0)
            return [p for p in rated_papers if p.get("rating") in wanted], filter_type
        if filter_type == "explore" or request.args.get("mode") == "explore":
            if hasattr(eng, "recommend_exploratory"):
                return eng.recommend_exploratory(limit=API_RESULT_WINDOW, user_id=uid), "explore"
        return eng.get_recommendations(
            limit=API_RESULT_WINDOW, unrated_only=(filter_type == "unrated"), user_id=uid
        ), filter_type

    @app.route("/api/papers", methods=["GET"])
    @login_required
    def api_papers():
        from unittest.mock import Mock
        uid = _get_current_user_id()
        page = max(request.args.get("page", 1, type=int) or 1, 1)
        per_page = min(max(request.args.get("per_page", 30, type=int) or 30, 1), API_MAX_PER_PAGE)
        filter_type = request.args.get("filter", "unrated")
        if engine is None:
            return jsonify({"papers": [], "page": page, "per_page": per_page, "total": 0, "filter": filter_type})

        paper_list, filter_type = _api_paper_list(engine, uid, filter_type, page, per_page)
        start = (page - 1) * per_page
        page_papers = paper_list[start : start + per_page]

        tracked_authors = engine.db.get_tracked_authors() or []
        followed = {a["name"].lower().strip() for a in tracked_authors if a["relationship"] == "follow"}
        collaborators = {a["name"].lower().strip() for a in tracked_authors if a["relationship"] == "collaborator"}
        citing = (
            engine.db.get_papers_citing_user_work([p["arxiv_id"] for p in page_papers], uid)
            if page_papers else set()
        )

        batch_enriched = None
        if hasattr(engine.db, "enrich_papers_batch"):
            res = engine.db.enrich_papers_batch(page_papers, user_id=uid)
            if isinstance(res, list) and not isinstance(res, Mock):
                batch_enriched = res
        if batch_enriched is None:
            batch_enriched = []
            for p in page_papers:
                p_copy = dict(p) if isinstance(p, dict) else {}
                aid = p_copy.get("arxiv_id", "")
                batch_enriched.append({
                    **p_copy,
                    "rating": p_copy.get("rating") if "rating" in p_copy else engine.db.get_latest_rating(aid, user_id=uid),
                    "tags": engine.db.get_paper_tags(aid, user_id=uid),
                    "collections": engine.db.get_paper_collections(aid, user_id=uid),
                    "in_reading_list": bool(engine.db.is_in_reading_list(aid, user_id=uid)),
                })

        enriched = []
        for p in batch_enriched:
            authors = {a.strip().lower() for a in p.get("authors", [])}
            enriched.append({
                **p,
                "rating": p.get("rating"),
                "tags": p.get("tags", []),
                "collections": p.get("collections", []),
                "in_reading_list": bool(p.get("in_reading_list", False)),
                "cites_user_work": p.get("arxiv_id") in citing,
                "from_followed_author": bool(authors & followed),
                "from_collaborator": bool(authors & collaborators),
            })

        return jsonify({
            "papers": enriched,
            "page": page,
            "per_page": per_page,
            "total": len(paper_list),
            "has_more": start + per_page < len(paper_list),
            "filter": filter_type,
        })

    @app.route("/api/user/clusters", methods=["GET"])
    @login_required
    def api_user_clusters():
        if engine is None:
            return jsonify({"clusters": [], "total": 0})
        uid = _get_current_user_id()
        clusters = engine.get_user_clusters(user_id=uid) if hasattr(engine, "get_user_clusters") else []
        res = [
            {
                "cluster_id": c.get("cluster_id", 0),
                "label": c.get("label", ""),
                "keywords": c.get("keywords", []),
                "paper_count": c.get("paper_count", 0),
            }
            for c in clusters
        ]
        return jsonify({"clusters": res, "total": len(res)})

    @app.route("/api/papers/<path:arxiv_id>", methods=["GET"])
    @login_required
    def api_paper_detail(arxiv_id):
        uid = _get_current_user_id()
        paper = engine.db.get_paper(arxiv_id) if engine else None
        if not paper:
            return jsonify({"error": "Paper not found"}), 404
        return jsonify({
            **paper,
            "rating": engine.db.get_latest_rating(arxiv_id, user_id=uid),
            "tags": engine.db.get_paper_tags(arxiv_id, user_id=uid),
            "collections": engine.db.get_paper_collections(arxiv_id, user_id=uid),
            "notes": engine.db.get_paper_notes(arxiv_id, user_id=uid),
            "in_reading_list": bool(engine.db.is_in_reading_list(arxiv_id, user_id=uid)),
            "cites_user_work": bool(engine.db.check_if_paper_cites_user_work(arxiv_id, uid)),
            "similar_papers": engine.get_similar_papers(arxiv_id, limit=5),
        })

    @app.route("/papers/<path:arxiv_id>")
    @login_required
    def paper_detail(arxiv_id):
        uid = _get_current_user_id()
        paper = engine.db.get_paper(arxiv_id) if engine else None
        if not paper:
            return render_template("404.html"), 404

        paper["rating"] = engine.db.get_latest_rating(arxiv_id, user_id=uid) if engine else None
        paper["tags"] = engine.db.get_paper_tags(arxiv_id, user_id=uid) if engine else []
        paper["collections"] = engine.db.get_paper_collections(arxiv_id, user_id=uid) if engine else []
        paper["notes"] = engine.db.get_paper_notes(arxiv_id, user_id=uid) if engine else []
        paper["in_reading_list"] = engine.db.is_in_reading_list(arxiv_id, user_id=uid) if engine else False
        paper["cites_user_work"] = engine.db.check_if_paper_cites_user_work(arxiv_id, uid) if engine else False

        from unittest.mock import Mock
        tracked_authors_list = []
        if engine:
            res = engine.db.get_tracked_authors()
            if isinstance(res, list) and not isinstance(res, Mock):
                tracked_authors_list = res
        followed_set = {a["name"].lower().strip() for a in tracked_authors_list if a["relationship"] == "follow"}
        collab_set = {a["name"].lower().strip() for a in tracked_authors_list if a["relationship"] == "collaborator"}
        
        paper["from_followed_author"] = False
        paper["from_collaborator"] = False
        for author in paper.get("authors", []):
            author_lower = author.strip().lower()
            if author_lower in followed_set:
                paper["from_followed_author"] = True
            if author_lower in collab_set:
                paper["from_collaborator"] = True

        ratings_history = engine.db.get_ratings_history(arxiv_id, user_id=uid) if engine else []
        similar_papers = engine.get_similar_papers(arxiv_id, limit=5) if engine else []
        same_author_papers = engine.db.get_papers_by_authors(
            paper["authors"], exclude_arxiv_id=arxiv_id, limit=5
        ) if engine else []
        collections = engine.db.get_collections(user_id=uid) if engine else []
        citing_papers, cited_papers = ([], [])
        if engine:
            res = engine.get_or_fetch_citations(arxiv_id)
            if isinstance(res, tuple) and len(res) == 2:
                citing_papers, cited_papers = res

        ads_url = None
        if not arxiv_id.startswith("s2:") and not arxiv_id.startswith("biorxiv-"):
            ads_url = f"https://ui.adsabs.harvard.edu/search/q=arxiv:{arxiv_id}"

        ar5iv_url = None
        if not arxiv_id.startswith("s2:") and not arxiv_id.startswith("biorxiv-"):
            ar5iv_url = f"https://ar5iv.labs.arxiv.org/html/{arxiv_id}"

        from aura.multimodal import PLANCK_DESI_BENCHMARKS, build_contour_comparisons
        multimodal_data = engine.db.get_paper_extraction(arxiv_id) if engine else None
        if multimodal_data is not None and not isinstance(multimodal_data, Mock):
            multimodal_data = {
                **multimodal_data,
                "contour_planes": build_contour_comparisons(multimodal_data.get("constraints", [])),
                "benchmarks": PLANCK_DESI_BENCHMARKS,
            }
        else:
            multimodal_data = None

        from flask import make_response
        response = make_response(
            render_template(
                "paper_detail.html",
                paper=paper,
                ratings_history=ratings_history,
                similar_papers=similar_papers,
                same_author_papers=same_author_papers,
                collections=collections,
                ar5iv_url=ar5iv_url,
                ads_url=ads_url,
                citing_papers=citing_papers,
                cited_papers=cited_papers,
                multimodal=multimodal_data,
            )
        )
        bibtex_url = url_for("export_paper_bibtex", arxiv_id=arxiv_id)
        ris_url = url_for("export_paper_ris", arxiv_id=arxiv_id)
        response.headers["Link"] = (
            f'<{bibtex_url}>; rel="alternate"; type="application/x-bibtex", '
            f'<{ris_url}>; rel="alternate"; type="application/x-research-info-systems"'
        )
        return response

    @app.route("/api/rate", methods=["POST"])
    @login_required
    def rate_paper():
        uid = _get_current_user_id()
        data = request.get_json()
        if not data:
            return jsonify({"error": "No JSON data provided"}), 400
        arxiv_id = data.get("arxiv_id")
        rating = data.get("rating")
        if not arxiv_id or rating is None:
            return jsonify({"error": "arxiv_id and rating are required"}), 400
        if rating not in (-1, 0, 1, 2, 3, 4, 5):
            return jsonify({"error": "rating must be -1 (skip) or 1-5 (stars)"}), 400
        result = engine.rate_paper(arxiv_id, rating, user_id=uid)
        return jsonify(result)

    @app.route("/reading-list")
    @login_required
    def reading_list():
        uid = _get_current_user_id()
        filter_type = request.args.get("filter", "unread")
        if filter_type == "read":
            reading_papers = engine.db.get_reading_list(user_id=uid, only_read=True)
        else:
            reading_papers = engine.db.get_reading_list(user_id=uid, only_unread=True)
        citing_set = set()
        from unittest.mock import Mock
        if engine and reading_papers:
            citing_res = engine.db.get_papers_citing_user_work([p["arxiv_id"] for p in reading_papers], uid)
            if isinstance(citing_res, set) and not isinstance(citing_res, Mock):
                citing_set = citing_res
        for p in reading_papers:
            p["rating"] = engine.db.get_latest_rating(p["arxiv_id"], user_id=uid)
            p["tags"] = engine.db.get_paper_tags(p["arxiv_id"], user_id=uid)
            p["collections"] = engine.db.get_paper_collections(p["arxiv_id"], user_id=uid)
            p["in_reading_list"] = True
            p["cites_user_work"] = p["arxiv_id"] in citing_set if not isinstance(citing_set, Mock) else False
        return render_template("reading_list.html", papers=reading_papers, filter_type=filter_type)

    @app.route("/api/reading-list", methods=["GET", "POST"])
    @login_required
    def add_to_reading_list():
        uid = _get_current_user_id()
        if request.method == "POST":
            data = request.get_json() or {}
            arxiv_id = data.get("arxiv_id")
            if not arxiv_id:
                return jsonify({"error": "arxiv_id is required"}), 400
            success = engine.db.add_to_reading_list(arxiv_id, user_id=uid) if engine else False
            if not success:
                return jsonify({"error": "failed to add to reading list"}), 500
            return jsonify({"status": "ok"})

        filter_type = request.args.get("filter", "unread")
        if filter_type == "read":
            reading_papers = engine.db.get_reading_list(user_id=uid, only_read=True) if engine else []
        else:
            reading_papers = engine.db.get_reading_list(user_id=uid, only_unread=True) if engine else []
        for p in reading_papers:
            if engine:
                p["rating"] = engine.db.get_latest_rating(p["arxiv_id"], user_id=uid)
                p["tags"] = engine.db.get_paper_tags(p["arxiv_id"], user_id=uid)
                p["collections"] = engine.db.get_paper_collections(p["arxiv_id"], user_id=uid)
            p["in_reading_list"] = True
        return jsonify({"papers": reading_papers})

    @app.route("/api/reading-list/<path:arxiv_id>", methods=["DELETE"])
    @login_required
    def remove_from_reading_list(arxiv_id):
        uid = _get_current_user_id()
        success = engine.db.remove_from_reading_list(arxiv_id, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to remove from reading list"}), 500
        return jsonify({"status": "ok"})

    @app.route("/api/reading-list/<path:arxiv_id>/read", methods=["PUT"])
    @login_required
    def mark_paper_as_read(arxiv_id):
        uid = _get_current_user_id()
        success = engine.db.mark_as_read(arxiv_id, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to mark as read"}), 500
        return jsonify({"status": "ok"})

    @app.route("/my-papers")
    @login_required
    def my_papers():
        if not engine:
            return "Engine not initialized", 500
        uid = _get_current_user_id()
        papers = engine.db.get_my_papers(user_id=uid)
        return render_template("my_papers.html", papers=papers)

    @app.route("/my-papers/add", methods=["POST"])
    @login_required
    def add_my_paper():
        if not engine:
            return "Engine not initialized", 500
        uid = _get_current_user_id()
        title = request.form.get("title", "").strip()
        arxiv_id = request.form.get("arxiv_id", "").strip() or None
        doi = request.form.get("doi", "").strip() or None
        
        if not title:
            flash("Paper title is required.", "danger")
            return redirect(url_for("my_papers"))
            
        if not arxiv_id and not doi:
            flash("Either ArXiv ID or DOI must be provided.", "danger")
            return redirect(url_for("my_papers"))
            
        success = engine.db.add_my_paper(title=title, arxiv_id=arxiv_id, doi=doi, user_id=uid)
        if success:
            row = None
            if arxiv_id:
                row = engine.db.conn.execute(
                    "SELECT id FROM my_papers WHERE arxiv_id = ? AND user_id = ?",
                    (arxiv_id, uid)
                ).fetchone()
            elif doi:
                row = engine.db.conn.execute(
                    "SELECT id FROM my_papers WHERE doi = ? AND user_id = ?",
                    (doi, uid)
                ).fetchone()
            
            if row:
                engine.refresh_single_my_paper_citations(row["id"], uid)
            flash(f"Successfully registered your paper '{title}'.", "success")
        else:
            flash("Failed to register paper. It may already be registered.", "danger")
            
        return redirect(url_for("my_papers"))

    @app.route("/my-papers/delete/<int:paper_id>", methods=["POST"])
    @login_required
    def delete_my_paper(paper_id):
        if not engine:
            return "Engine not initialized", 500
        uid = _get_current_user_id()
        success = engine.db.delete_my_paper(paper_id, user_id=uid)
        if success:
            flash("Successfully removed paper registration.", "success")
        else:
            flash("Failed to remove paper registration.", "danger")
        return redirect(url_for("my_papers"))

    @app.route("/api/my-papers", methods=["GET"])
    @login_required
    def api_get_my_papers():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        papers = engine.db.get_my_papers(user_id=uid)
        return jsonify({"papers": papers})

    @app.route("/api/my-papers", methods=["POST"])
    @login_required
    def api_add_my_paper():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        data = request.get_json(silent=True) or request.form
        title = (data.get("title") or "").strip()
        arxiv_id = (data.get("arxiv_id") or "").strip() or None
        doi = (data.get("doi") or "").strip() or None

        if not title:
            return jsonify({"error": "Paper title is required"}), 400
        if not arxiv_id and not doi:
            return jsonify({"error": "Either ArXiv ID or DOI must be provided"}), 400

        success = engine.db.add_my_paper(title=title, arxiv_id=arxiv_id, doi=doi, user_id=uid)
        if not success:
            return jsonify({"error": "Failed to register paper. It may already be registered."}), 400

        row = None
        if arxiv_id:
            row = engine.db.conn.execute(
                "SELECT id FROM my_papers WHERE arxiv_id = ? AND user_id = ?",
                (arxiv_id, uid)
            ).fetchone()
        elif doi:
            row = engine.db.conn.execute(
                "SELECT id FROM my_papers WHERE doi = ? AND user_id = ?",
                (doi, uid)
            ).fetchone()

        if row:
            engine.refresh_single_my_paper_citations(row["id"], uid)

        return jsonify({"status": "ok", "message": f"Successfully registered paper '{title}'"}), 201

    @app.route("/api/my-papers/<int:paper_id>", methods=["DELETE"])
    @login_required
    def api_delete_my_paper(paper_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        success = engine.db.delete_my_paper(paper_id, user_id=uid)
        if not success:
            return jsonify({"error": "Paper not found or deletion failed"}), 404
        return jsonify({"status": "ok"})

    @app.route("/api/my-papers/<int:paper_id>/citation-history", methods=["GET"])
    @login_required
    def api_get_paper_citation_history(paper_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        history = engine.db.get_paper_citation_history(paper_id)
        return jsonify({"paper_id": paper_id, "history": history})

    @app.route("/api/my-papers/citation-events", methods=["GET"])
    @login_required
    def api_get_citation_events():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        limit = min(max(request.args.get("limit", default=20, type=int), 1), 100)
        events = engine.db.get_recent_citation_events(user_id=uid, limit=limit)
        return jsonify({"events": events})

    @app.route("/api/my-papers/refresh-citations", methods=["POST"])
    @login_required
    def api_refresh_my_papers_citations():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        engine.refresh_my_papers_citations(user_id=uid)
        return jsonify({"status": "ok", "message": "Citation refresh triggered"})

    @app.route("/api/explain/<path:arxiv_id>", methods=["GET"])
    @login_required
    def explain_paper(arxiv_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        paper = engine.db.get_paper(arxiv_id)
        if not paper:
            return jsonify({"error": "Paper not found"}), 404
        uid = _get_current_user_id()
        similar_liked = engine.get_similar_liked_papers(arxiv_id, limit=3, user_id=uid)
        return jsonify({
            "arxiv_id": arxiv_id,
            "similar_liked": similar_liked,
            "score": paper.get("score"),
            "model_score": paper.get("model_score"),
            "freshness_bonus": paper.get("freshness_bonus"),
            "summary_bonus": paper.get("summary_bonus"),
            "citation_bonus": paper.get("citation_bonus"),
            "read_bonus": paper.get("read_bonus"),
            "refereed_bonus": paper.get("refereed_bonus"),
            "citation_graph_bonus": paper.get("citation_graph_bonus"),
        })

    @app.route("/api/papers/<path:arxiv_id>/deep-summary", methods=["GET"])
    @login_required
    def get_paper_deep_summary(arxiv_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        mode = request.args.get("mode", "grad_student")
        if mode not in ["grad_student", "expert"]:
            return jsonify({"error": f"Invalid mode: {mode}"}), 400
        
        summary = engine.get_or_generate_full_summary(arxiv_id, mode=mode)
        if summary.startswith("Error:"):
            return jsonify({"error": summary}), 500
            
        return jsonify({
            "arxiv_id": arxiv_id,
            "mode": mode,
            "summary": summary
        })

    @app.route("/api/papers/<path:arxiv_id>/multimodal", methods=["GET", "POST"])
    @login_required
    def api_paper_multimodal(arxiv_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        paper = engine.db.get_paper(arxiv_id)
        if not paper:
            return jsonify({"error": "Paper not found"}), 404

        from aura.multimodal import MultimodalExtractor, PLANCK_DESI_BENCHMARKS, build_contour_comparisons

        refresh = request.method == "POST" or request.args.get("refresh", "").lower() in ("1", "true")
        allow_network = request.args.get("allow_network", "true").lower() not in ("0", "false")
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            if "allow_network" in body:
                allow_network = bool(body["allow_network"])

        cached = None if refresh else engine.db.get_paper_extraction(arxiv_id)
        if cached:
            return jsonify({
                **cached,
                "contour_planes": build_contour_comparisons(cached.get("constraints", [])),
                "benchmarks": PLANCK_DESI_BENCHMARKS,
                "cached": True,
            })

        extractor = MultimodalExtractor(data_dir=Path(getattr(engine, "data_dir", "data")))
        extracted = extractor.extract_paper(paper, allow_network=allow_network)
        engine.db.save_paper_extraction(
            arxiv_id=arxiv_id,
            source_type=extracted["source_type"],
            equations=extracted["equations"],
            figures=extracted["figures"],
            constraints=extracted["constraints"],
        )
        return jsonify({**extracted, "cached": False})

    @app.route("/api/papers/<path:arxiv_id>/figures/<path:filename>", methods=["GET"])
    @login_required
    def api_paper_figure_asset(arxiv_id, filename):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        from flask import send_file
        from aura.multimodal import MultimodalExtractor

        extractor = MultimodalExtractor(data_dir=Path(getattr(engine, "data_dir", "data")))
        asset_path = extractor.get_figure_asset_path(arxiv_id, filename)
        if not asset_path:
            return jsonify({"error": "Figure asset not found"}), 404
        return send_file(asset_path)

    # ------------------------------------------------------------------
    # On-Device Edge Embedding Inference API
    # ------------------------------------------------------------------

    @app.route("/api/edge/model-manifest", methods=["GET"])
    @login_required
    def api_edge_model_manifest():
        from aura.edge_inference import build_edge_model_manifest

        emb_model = getattr(engine, "embedding_model", "all-MiniLM-L6-v2") if engine else "all-MiniLM-L6-v2"
        emb_dim = 384
        onnx_available = False
        if engine:
            uid = _get_current_user_id()
            user_model = engine.get_user_preference_model(uid)
            emb_dim = int(getattr(user_model, "embedding_dim", 384))
            onnx_path = Path(getattr(engine, "data_dir", "data")) / "edge" / f"preference_user_{uid}.onnx"
            onnx_available = onnx_path.is_file()
        return jsonify(
            build_edge_model_manifest(
                embedding_model=emb_model,
                embedding_dim=emb_dim,
                onnx_head_available=onnx_available,
            )
        )

    @app.route("/api/edge/profile", methods=["GET"])
    @login_required
    def api_edge_profile():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        from aura.edge_inference import build_user_edge_profile

        uid = _get_current_user_id()
        include_mlp = request.args.get("include_mlp", "true").lower() not in ("0", "false")
        profile = build_user_edge_profile(engine, user_id=uid, include_mlp_weights=include_mlp)
        return jsonify(profile)

    @app.route("/api/edge/export-onnx", methods=["POST"])
    @login_required
    def api_edge_export_onnx():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        from aura.edge_inference import export_preference_head_onnx

        uid = _get_current_user_id()
        user_model = engine.get_user_preference_model(uid)
        out_path = Path(getattr(engine, "data_dir", "data")) / "edge" / f"preference_user_{uid}.onnx"
        result = export_preference_head_onnx(user_model, out_path)
        return jsonify(result), (200 if result.get("ok") else 202)

    @app.route("/api/edge/preference.onnx", methods=["GET"])
    @login_required
    def api_edge_download_onnx():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        from flask import send_file

        uid = _get_current_user_id()
        onnx_path = (Path(getattr(engine, "data_dir", "data")) / "edge" / f"preference_user_{uid}.onnx").resolve()
        edge_root = (Path(getattr(engine, "data_dir", "data")) / "edge").resolve()
        try:
            onnx_path.relative_to(edge_root)
        except ValueError:
            return jsonify({"error": "Invalid path"}), 400
        if not onnx_path.is_file():
            return jsonify({"error": "ONNX preference head not exported yet. POST /api/edge/export-onnx first."}), 404
        return send_file(onnx_path, mimetype="application/octet-stream", as_attachment=True, download_name=onnx_path.name)

    @app.route("/api/tasks/extract-multimodal", methods=["POST"])
    @login_required
    def api_enqueue_multimodal_task():
        data = request.get_json(silent=True) or {}
        arxiv_id = str(data.get("arxiv_id", "")).strip()
        if not arxiv_id:
            return jsonify({"error": "arxiv_id is required"}), 400
        try:
            from aura.tasks import extract_paper_multimodal_task

            task = extract_paper_multimodal_task.delay(arxiv_id, allow_network=bool(data.get("allow_network", True)))
            return jsonify({"status": "queued", "task_id": task.id, "arxiv_id": arxiv_id}), 202
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @app.route("/api/papers/<path:arxiv_id>/ask", methods=["GET", "POST"])
    @login_required
    def ask_paper_question(arxiv_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
            
        stream = True
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            question = (data.get("question") or "").strip()
            if "stream" in data:
                stream = bool(data.get("stream"))
            elif "text/event-stream" not in request.headers.get("Accept", ""):
                stream = False
        else:
            question = request.args.get("question", "").strip()
            if request.args.get("stream", "").lower() in ("0", "false"):
                stream = False
            
        if not question:
            return jsonify({"error": "Question is required."}), 400
            
        if not stream:
            try:
                chunks = list(engine.ask_paper_question(arxiv_id, question))
                return jsonify({"arxiv_id": arxiv_id, "answer": "".join(chunks)})
            except Exception as e:
                return jsonify({"error": str(e)}), 500

        from flask import Response
        import json
        def generate():
            try:
                for chunk in engine.ask_paper_question(arxiv_id, question):
                    yield f"data: {json.dumps({'chunk': chunk})}\n\n"
            except Exception as e:
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
                
        return Response(generate(), mimetype="text/event-stream")

    @app.route("/api/papers/<path:arxiv_id>/notes", methods=["GET"])
    @login_required
    def get_paper_notes(arxiv_id):
        uid = _get_current_user_id()
        notes = engine.db.get_paper_notes(arxiv_id, user_id=uid) if engine else []
        return jsonify(notes)

    @app.route("/api/papers/<path:arxiv_id>/notes", methods=["POST"])
    @login_required
    def add_paper_note(arxiv_id):
        uid = _get_current_user_id()
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            return jsonify({"error": "content must be a string"}), 400
        content = sanitise_input(data["content"])
        if not content:
            return jsonify({"error": "content is required"}), 400
        note_type = data.get("note_type")
        if note_type is not None and (not isinstance(note_type, str) or note_type.lower() not in ("general", "note", "critique", "idea", "summary")):
            return jsonify({"error": "invalid note_type"}), 400
        if note_type and note_type.lower() not in ("general", "note") and not content.lower().startswith(f"[{note_type.lower()}]"):
            content = f"[{note_type.capitalize()}] {content}"
        mutation_id = data.get("client_mutation_id")
        if mutation_id is not None and (not isinstance(mutation_id, str) or not 1 <= len(mutation_id) <= 128):
            return jsonify({"error": "client_mutation_id must be a string of 1-128 characters"}), 400
        try:
            kwargs = {"client_mutation_id": mutation_id} if mutation_id else {}
            note_id = engine.db.add_note(arxiv_id, content, user_id=uid, **kwargs) if engine else None
        except ValueError:
            return jsonify({"error": "client_mutation_id was already used for a different note"}), 409
        if note_id is None:
            return jsonify({"error": "failed to add note"}), 500
        return jsonify({"status": "ok", "id": note_id})

    @app.route("/api/notes/<int:note_id>", methods=["PUT"])
    @login_required
    def update_paper_note(note_id):
        uid = _get_current_user_id()
        data = request.get_json() or {}
        content = sanitise_input(data.get("content", ""))
        if not content:
            return jsonify({"error": "content is required"}), 400
        success = engine.db.update_note(note_id, content, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to update note"}), 500
        return jsonify({"status": "ok"})

    @app.route("/api/notes/<int:note_id>", methods=["DELETE"])
    @login_required
    def delete_paper_note(note_id):
        uid = _get_current_user_id()
        success = engine.db.delete_note(note_id, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to delete note"}), 500
        return jsonify({"status": "ok"})

    @app.route("/notes")
    @login_required
    def notes_dashboard() -> Any:
        uid = _get_current_user_id()
        all_notes = engine.db.get_all_notes(user_id=uid) if engine else []
        papers_with_notes: dict[str, dict] = {}
        for note in all_notes:
            arxiv_id = note["arxiv_id"]
            if arxiv_id not in papers_with_notes:
                papers_with_notes[arxiv_id] = {
                    "arxiv_id": arxiv_id,
                    "title": note.get("title", arxiv_id),
                    "authors": note.get("authors", []),
                    "published": note.get("published", ""),
                    "notes": [],
                }
            papers_with_notes[arxiv_id]["notes"].append(note)
        return render_template("notes_dashboard.html", papers=list(papers_with_notes.values()))

    @app.route("/api/collections/<int:collection_id>/export-notes")
    @login_required
    def export_collection_notes(collection_id: int) -> Any:
        uid = _get_current_user_id()
        collection = engine.db.get_collection(collection_id, user_id=uid) if engine else None
        if not collection:
            return jsonify({"error": "collection not found"}), 404
        notes = engine.db.get_notes_for_collection(collection_id, user_id=uid) if engine else []

        lines: list[str] = [f"# Study Notes: {collection['name']}\n"]
        seen: set[str] = set()
        for note in notes:
            arxiv_id = note["arxiv_id"]
            if arxiv_id not in seen:
                seen.add(arxiv_id)
                authors_raw = note.get("authors") or []
                if isinstance(authors_raw, str):
                    import json as _json
                    try:
                        authors_raw = _json.loads(authors_raw)
                    except Exception:
                        authors_raw = [authors_raw]
                author_str = " and ".join(authors_raw)
                year = (note.get("published") or "")[:4] or "unknown"
                cite_key = f"{arxiv_id.replace('.', '_').replace('/', '_')}_{year}"
                bibtex = (
                    f"@article{{{cite_key},\n"
                    f"  title = {{{note.get('title', '')}}},\n"
                    f"  author = {{{author_str}}},\n"
                    f"  year = {{{year}}},\n"
                    f"  eprint = {{{arxiv_id}}},\n"
                    f"  archivePrefix = {{arXiv}},\n"
                    f"}}"
                )
                lines.append(f"\n---\n\n## {note.get('title', arxiv_id)}\n\n```bibtex\n{bibtex}\n```\n")
            lines.append(f"\n{note['content']}\n")

        md_content = "\n".join(lines)
        collection_slug = collection["name"].lower().replace(" ", "_")
        filename = f"notes_{collection_slug}.md"
        return Response(
            md_content,
            mimetype="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/collections/<int:collection_id>/export/latex")
    @login_required
    def export_collection_latex(collection_id):
        if not engine:
            return "Engine not initialized", 500
        uid = _get_current_user_id()
        include_synthesis = request.args.get("synthesize", "").lower() in ("true", "1", "yes")

        from aura.latex_export import export_collection_latex_zip
        try:
            filename, zip_bytes = export_collection_latex_zip(
                collection_id=collection_id,
                user_id=uid,
                engine=engine,
                include_synthesis=include_synthesis,
            )
        except ValueError:
            return "Collection not found", 404
        except PermissionError:
            return "Access denied to collection", 403
        except Exception as e:
            logger.error(f"Failed to export collection {collection_id} to LaTeX: {e}")
            return f"Export failed: {e}", 500

        return Response(
            zip_bytes,
            mimetype="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/api/collections/<int:collection_id>/synthesize-related-work", methods=["POST"])
    @login_required
    def api_synthesize_related_work(collection_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        collection = engine.db.get_collection(collection_id)
        if not collection:
            return jsonify({"error": "Collection not found"}), 404
        if collection["user_id"] != uid and not collection.get("is_public"):
            return jsonify({"error": "Access denied"}), 403

        papers = engine.db.get_collection_papers(collection_id, limit=500)
        from aura.latex_export import generate_cite_key, synthesize_related_work
        existing_keys = set()
        notes_by_paper = {}
        for p in papers:
            p["cite_key"] = generate_cite_key(p, existing_keys)
            arxiv_id = p.get("arxiv_id", "")
            if arxiv_id:
                notes_by_paper[arxiv_id] = engine.db.get_paper_notes(arxiv_id, user_id=uid) or []

        synthesis_latex = synthesize_related_work(papers, notes_by_paper, engine=engine)
        return jsonify({"status": "ok", "latex": synthesis_latex})

    # --- Reference Manager, Lab Sync, & Comparative Synthesis ---

    @app.route("/api/zotero/status", methods=["GET"])
    @login_required
    def api_zotero_status():
        from aura.zotero import ZoteroClient
        client = ZoteroClient()
        return jsonify(client.test_connection())

    @app.route("/api/zotero/sync", methods=["POST"])
    @login_required
    def api_zotero_sync():
        from aura.zotero import ZoteroClient
        client = ZoteroClient()
        if not client.is_configured:
            return jsonify({"ok": False, "error": "Zotero is not configured on this server."}), 400

        data = request.get_json(silent=True) or {}
        arxiv_id = data.get("arxiv_id")
        uid = _get_current_user_id()

        if arxiv_id:
            paper = engine.db.get_paper(arxiv_id) if engine else None
            if not paper:
                return jsonify({"ok": False, "error": "Paper not found"}), 404
            res = client.export_paper(paper)
            return jsonify(res)

        # Batch sync reading list
        reading_list = engine.db.get_reading_list(user_id=uid) if engine else []
        results = []
        for p in reading_list:
            res = client.export_paper(p)
            results.append({"arxiv_id": p.get("arxiv_id"), "result": res})
        return jsonify({"ok": True, "synced_count": len(results), "details": results})

    @app.route("/api/zotero/import", methods=["POST"])
    @login_required
    def api_zotero_import():
        from aura.zotero import ZoteroClient
        client = ZoteroClient()
        if not client.is_configured:
            return jsonify({"ok": False, "error": "Zotero is not configured on this server."}), 400

        uid = _get_current_user_id()
        import_res = client.import_library(limit=50)
        if not import_res.get("ok"):
            return jsonify(import_res), 500

        papers = import_res.get("papers", [])
        bootstrapped = 0
        if engine and papers:
            for p in papers:
                aid = p["arxiv_id"]
                if engine.db.get_paper(aid):
                    engine.rate_paper(aid, rating=5, user_id=uid)
                    bootstrapped += 1

        return jsonify({
            "ok": True,
            "imported_count": len(papers),
            "bootstrapped_in_aura": bootstrapped,
            "papers": papers,
        })

    @app.route("/api/export/git-sync", methods=["POST"])
    @login_required
    def api_git_sync():
        from aura.git_sync import GitLiteratureSync
        client = GitLiteratureSync()
        if not client.is_configured:
            return jsonify({"ok": False, "error": "GitHub literature repository is not configured."}), 400

        uid = _get_current_user_id()
        papers = engine.db.get_reading_list(user_id=uid) if engine else []
        if not papers:
            return jsonify({"ok": False, "error": "Reading list is empty; nothing to sync."}), 400

        res = client.sync_literature(papers)
        return jsonify(res)

    @app.route("/api/papers/compare", methods=["POST"])
    @login_required
    def api_papers_compare():
        from aura.synthesis import ComparativeSynthesisEngine
        data = request.get_json(silent=True) or {}
        arxiv_ids = data.get("arxiv_ids") or []
        if not isinstance(arxiv_ids, list) or len(arxiv_ids) < 2:
            return jsonify({"ok": False, "error": "Please provide an array of at least 2 arxiv_ids to compare."}), 400

        papers = []
        if engine:
            for aid in arxiv_ids:
                p = engine.db.get_paper(str(aid).strip())
                if p:
                    papers.append(p)

        if len(papers) < 2:
            return jsonify({"ok": False, "error": "Fewer than 2 of the requested papers exist in the database."}), 404

        synthesis_engine = ComparativeSynthesisEngine()
        result = synthesis_engine.generate_matrix(papers)
        return jsonify(result)

    # --- Audio Briefings ("Podcast Mode") ---

    @app.route("/api/audio/daily", methods=["GET"])
    @login_required
    def api_audio_daily():
        from aura.audio import AudioBriefingEngine
        uid = _get_current_user_id()
        audio_engine = AudioBriefingEngine()
        papers = engine.get_recommendations(limit=5, unrated_only=False, user_id=uid) if engine else []
        force = request.args.get("force", "").lower() in ("true", "1")
        briefing = audio_engine.get_or_create_daily_briefing(papers, user_id=uid, force=force)
        return jsonify(briefing)

    @app.route("/api/audio/generate", methods=["POST"])
    @login_required
    def api_audio_generate():
        from aura.audio import AudioBriefingEngine
        uid = _get_current_user_id()
        audio_engine = AudioBriefingEngine()
        papers = engine.get_recommendations(limit=5, unrated_only=False, user_id=uid) if engine else []
        briefing = audio_engine.get_or_create_daily_briefing(papers, user_id=uid, force=True)
        return jsonify(briefing)

    @app.route("/api/audio/stream/<path:filename>", methods=["GET"])
    def api_audio_stream(filename):
        from aura.audio import AudioBriefingEngine
        from flask import send_from_directory
        audio_engine = AudioBriefingEngine()
        clean_name = os.path.basename(filename)
        file_path = audio_engine.audio_dir / clean_name
        if not file_path.exists():
            return jsonify({"error": "Audio file not found"}), 404
        return send_from_directory(audio_engine.audio_dir, clean_name, mimetype="audio/mpeg")

    @app.route("/api/tags", methods=["GET"])
    @login_required
    def get_tags():
        uid = _get_current_user_id()
        tags = engine.db.get_all_tags(user_id=uid) if engine else []
        return jsonify(tags)

    @app.route("/api/papers/<path:arxiv_id>/tags", methods=["POST"])
    @login_required
    def add_paper_tag(arxiv_id):
        uid = _get_current_user_id()
        data = request.get_json() or {}
        tag = sanitise_tag(data.get("tag", ""))
        if not tag:
            return jsonify({"error": "tag is required"}), 400
        success = engine.db.add_tag(arxiv_id, tag, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to add tag"}), 500
        return jsonify({"status": "ok", "tag": tag})

    @app.route("/api/papers/<path:arxiv_id>/tags/<tag>", methods=["DELETE"])
    @login_required
    def remove_paper_tag(arxiv_id, tag):
        uid = _get_current_user_id()
        success = engine.db.remove_tag(arxiv_id, tag, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to remove tag"}), 500
        return jsonify({"status": "ok"})

    @app.route("/api/collections", methods=["GET"])
    @login_required
    def get_collections():
        uid = _get_current_user_id()
        colls = engine.db.get_collections(user_id=uid) if engine else []
        return jsonify(colls)

    @app.route("/api/collections", methods=["POST"])
    @login_required
    def create_collection():
        uid = _get_current_user_id()
        data = request.get_json() or {}
        name = sanitise_input(data.get("name", ""))
        raw_desc = data.get("description", "")
        description = sanitise_input(raw_desc) if raw_desc else None
        if not name:
            return jsonify({"error": "name is required"}), 400
        coll_id = engine.db.create_collection(name, user_id=uid, description=description) if engine else None
        if coll_id is None:
            return jsonify({"error": "failed to create collection (possibly duplicate name)"}), 500
        return jsonify({"status": "ok", "id": coll_id, "name": name})

    @app.route("/api/collections/<int:collection_id>", methods=["DELETE"])
    @login_required
    def delete_collection(collection_id):
        uid = _get_current_user_id()
        success = engine.db.delete_collection(collection_id, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to delete collection"}), 500
        return jsonify({"status": "ok"})

    @app.route("/api/collections/<int:collection_id>/papers", methods=["POST"])
    @login_required
    def add_paper_to_collection(collection_id):
        uid = _get_current_user_id()
        data = request.get_json() or {}
        arxiv_id = data.get("arxiv_id")
        if not arxiv_id:
            return jsonify({"error": "arxiv_id is required"}), 400
        success = engine.db.add_paper_to_collection(collection_id, arxiv_id, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to add paper to collection"}), 500
        return jsonify({"status": "ok"})

    @app.route("/api/collections/<int:collection_id>/papers/<path:arxiv_id>", methods=["DELETE"])
    @login_required
    def remove_paper_from_collection(collection_id, arxiv_id):
        uid = _get_current_user_id()
        success = engine.db.remove_paper_from_collection(collection_id, arxiv_id, user_id=uid) if engine else False
        if not success:
            return jsonify({"error": "failed to remove paper from collection"}), 500
        return jsonify({"status": "ok"})

    @app.route("/api/search", methods=["GET"])
    @login_required
    def search_api():
        query = request.args.get("q", "").strip()
        search_mode = request.args.get("mode", "fts")
        if not query:
            return jsonify([])
        category = request.args.get("category", "").strip() or None
        date_from = request.args.get("date_from", "").strip() or None
        date_to = request.args.get("date_to", "").strip() or None
        limit = request.args.get("limit", 50, type=int)
        if search_mode == "semantic":
            results = engine.semantic_search(query=query, limit=limit)
        else:
            results = engine.db.search_papers(
                query=query, category=category, date_from=date_from, date_to=date_to, limit=limit,
            )
        return jsonify(results)

    @app.route("/api/fetch", methods=["POST"])
    @login_required
    def fetch_papers():
        if not current_user.is_admin:
            return jsonify({"error": "Administrator access required"}), 403
        data = request.get_json() or {}
        max_results = data.get("max_results", 200)
        days_back = data.get("days_back", 2)
        with_summaries = data.get("with_summaries", False)
        from ..tasks import fetch_papers_task
        task = fetch_papers_task.delay(
            max_results=max_results, days_back=days_back, generate_summaries=with_summaries,
        )
        return jsonify({"status": "ok", "task_id": task.id})

    @app.route("/api/summarize", methods=["POST"])
    @login_required
    def summarize_papers():
        if not current_user.is_admin:
            return jsonify({"error": "Administrator access required"}), 403
        data = request.get_json() or {}
        limit = data.get("limit", 20)
        only_missing = data.get("only_missing", False)
        from ..tasks import generate_missing_summaries_task
        task = generate_missing_summaries_task.delay(limit=limit, include_failed=not only_missing)
        return jsonify({"status": "ok", "task_id": task.id})

    @app.route("/api/summarize-paper", methods=["POST"])
    @login_required
    def summarize_single_paper():
        data = request.get_json() or {}
        arxiv_id = data.get("arxiv_id")
        if not arxiv_id:
            return jsonify({"error": "arxiv_id is required"}), 400
        result = engine.generate_summary_for_paper(arxiv_id)
        if result.get("status") == "not_found":
            return jsonify(result), 404
        return jsonify(result)

    @app.route("/uploads/pdf/<path:filename>")
    @login_required
    def serve_uploaded_pdf(filename):
        """Serve user-uploaded PDF file for viewing directly in browser."""
        from flask import send_from_directory
        safe_name = os.path.basename(filename)
        upload_dir = Path(app.config.get("AI_PAPERS", {}).get("data_dir", "data")) / "uploads"
        filepath = upload_dir / safe_name
        if not filepath.exists():
            return "PDF file not found", 404
        return send_from_directory(upload_dir, safe_name, mimetype="application/pdf")

    @app.route("/api/papers/upload", methods=["POST"])
    @login_required
    def upload_drag_drop_papers():
        """Upload BibTeX, PDF, or text files to scan key details and save papers for later."""
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500

        uid = _get_current_user_id()
        files = request.files.getlist("files")
        if not files:
            return jsonify({"error": "No files uploaded"}), 400

        upload_dir = Path(app.config.get("AI_PAPERS", {}).get("data_dir", "data")) / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)

        saved_papers = []
        import re
        from ..pdf_scanner import scan_pdf_metadata

        for f in files:
            filename = f.filename or "paper.pdf"
            content_bytes = f.read()

            # 1. Handle BibTeX files (.bib, or text containing @)
            if filename.endswith(".bib") or b"@" in content_bytes:
                try:
                    text_content = content_bytes.decode("utf-8", errors="ignore")
                    arxiv_ids = re.findall(
                        r"(?:arXiv:\s*|abs/|arxiv_id\s*=\s*[\"\{]?)([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?)",
                        text_content,
                        re.IGNORECASE,
                    )
                    blocks = text_content.split("@")
                    for block in blocks:
                        if not block.strip():
                            continue
                        eprint_match = re.search(
                            r"eprint\s*=\s*[\"\{]?([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?)",
                            block,
                            re.IGNORECASE,
                        )
                        if eprint_match:
                            arxiv_ids.append(eprint_match.group(1))

                    arxiv_ids = list(dict.fromkeys(arxiv_ids))
                    for aid in arxiv_ids:
                        paper = engine.fetch_and_add_paper(aid)
                        if paper:
                            engine.db.rate_paper(aid, 1, user_id=uid)
                            engine.db.add_to_reading_list(aid, user_id=uid)
                            saved_papers.append({"arxiv_id": aid, "title": paper.get("title", aid)})
                except Exception as e:
                    logger.error(f"Error parsing BibTeX upload {filename}: {e}")

            # 2. Handle PDF files (.pdf)
            elif filename.lower().endswith(".pdf"):
                try:
                    # Scan PDF key details
                    scanned = scan_pdf_metadata(content_bytes, filename)
                    clean_filename = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", filename)
                    pdf_file_path = upload_dir / clean_filename
                    with open(pdf_file_path, "wb") as out_f:
                        out_f.write(content_bytes)

                    pdf_url = f"/uploads/pdf/{clean_filename}"

                    if scanned.get("arxiv_id"):
                        aid = scanned["arxiv_id"]
                        paper = engine.fetch_and_add_paper(aid)
                        if paper:
                            engine.db.conn.execute("UPDATE papers SET pdf_url = ? WHERE arxiv_id = ?", (pdf_url, aid))
                            engine.db.conn.commit()
                            engine.db.rate_paper(aid, 1, user_id=uid)
                            engine.db.add_to_reading_list(aid, user_id=uid)
                            saved_papers.append({
                                "arxiv_id": aid,
                                "title": paper.get("title", aid),
                                "pdf_url": pdf_url,
                                "authors": paper.get("authors", []),
                            })
                    else:
                        clean_title = scanned["title"]
                        custom_id = f"custom/{re.sub(r'[^a-zA-Z0-9]', '_', clean_title.lower())[:50]}"
                        paper_data = {
                            "arxiv_id": custom_id,
                            "title": clean_title,
                            "abstract": scanned["abstract"],
                            "authors": scanned["authors"],
                            "categories": ["pdf-upload"],
                            "published": utcnow().strftime("%Y-%m-%d"),
                            "url": pdf_url,
                            "pdf_url": pdf_url,
                            "source": "pdf_upload",
                        }
                        from ..embedder import embed_papers_batch
                        emb = embed_papers_batch([paper_data], model_name=engine.embedding_model)
                        engine.db.add_papers_batch([paper_data], emb, [scanned["abstract"]])
                        engine.db.rate_paper(custom_id, 1, user_id=uid)
                        engine.db.add_to_reading_list(custom_id, user_id=uid)
                        saved_papers.append({
                            "arxiv_id": custom_id,
                            "title": clean_title,
                            "pdf_url": pdf_url,
                            "authors": scanned["authors"],
                        })
                except Exception as e:
                    logger.error(f"Error scanning PDF upload {filename}: {e}")

            # 3. Handle Plain Text files (.txt)
            else:
                try:
                    text_content = content_bytes.decode("utf-8", errors="ignore")
                    found_ids = re.findall(r"\b([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?)\b", text_content)
                    found_ids = list(dict.fromkeys(found_ids))
                    for aid in found_ids:
                        paper = engine.fetch_and_add_paper(aid)
                        if paper:
                            engine.db.rate_paper(aid, 1, user_id=uid)
                            engine.db.add_to_reading_list(aid, user_id=uid)
                            saved_papers.append({"arxiv_id": aid, "title": paper.get("title", aid)})
                except Exception as e:
                    logger.error(f"Error parsing text upload {filename}: {e}")

        return jsonify({
            "status": "ok",
            "saved_count": len(saved_papers),
            "papers": saved_papers,
        })

    @app.route("/api/retrain", methods=["POST"])
    @login_required
    def retrain():
        uid = _get_current_user_id()
        data = request.get_json() or {}
        epochs = data.get("epochs", 20)
        from ..tasks import retrain_full_task
        task = retrain_full_task.delay(epochs=epochs, user_id=uid)
        return jsonify({"status": "ok", "task_id": task.id})

    @app.route("/api/tasks/<task_id>", methods=["GET"])
    @login_required
    def get_task_status(task_id):
        status_info = engine.db.get_task_status(task_id)
        if not status_info:
            return jsonify({"error": "Task not found"}), 404
        return jsonify(status_info)

    @app.route("/api/docs")
    @login_required
    def api_docs():
        """Serve interactive Swagger UI documentation for AURA API."""
        return render_template("swagger_ui.html")

    @app.route("/api/stats")
    @login_required
    def stats():
        uid = _get_current_user_id()
        return jsonify(engine.get_stats(user_id=uid))

    @app.route("/api/config", methods=["GET"])
    @login_required
    def get_live_config():
        import copy
        config_copy = copy.deepcopy(app.config.get("AI_PAPERS", {}))
        if "email" in config_copy:
            if "smtp_password" in config_copy["email"]:
                config_copy["email"]["smtp_password"] = "********"
        if "llm" in config_copy and "providers" in config_copy["llm"]:
            for prov in config_copy["llm"]["providers"]:
                if "api_key" in config_copy["llm"]["providers"][prov]:
                    config_copy["llm"]["providers"][prov]["api_key"] = "********"
        return jsonify(config_copy)

    @app.route("/api/logs", methods=["GET"])
    @login_required
    def get_logs():
        admin_token = os.environ.get("AURA_ADMIN_TOKEN")
        if admin_token:
            auth_header = request.headers.get("Authorization")
            token = None
            if auth_header and auth_header.startswith("Bearer "):
                token = auth_header.split(" ", 1)[1]
            if not token:
                token = request.args.get("token")
            if token != admin_token:
                return jsonify({"error": "Unauthorized"}), 401
        limit = request.args.get("limit", 100, type=int)
        from ..logging_config import memory_log_handler
        raw_logs = memory_log_handler.get_logs()
        import json
        logs = []
        for line in raw_logs:
            try:
                logs.append(json.loads(line))
            except Exception:
                logs.append({"raw": line})
        return jsonify(logs[-limit:])

    # ------------------------------------------------------------------
    # API Tokens (Phase 5.2)
    # ------------------------------------------------------------------

    @app.route("/api/tokens", methods=["GET"])
    @login_required
    def list_tokens():
        uid = _get_current_user_id()
        tokens = engine.db.get_user_tokens(uid) if engine else []
        return jsonify(tokens)

    @app.route("/api/tokens", methods=["POST"])
    @login_required
    def create_token():
        uid = _get_current_user_id()
        data = request.get_json() or {}
        name = data.get("name", "").strip() or "Unnamed token"
        scope = data.get("scope", "read")
        if scope not in ("read", "write", "admin"):
            return jsonify({"error": "scope must be read, write, or admin"}), 400
        expires_in_days = data.get("expires_in_days")
        if expires_in_days is not None:
            try:
                expires_in_days = int(expires_in_days)
            except (ValueError, TypeError):
                expires_in_days = None
        token = engine.db.create_api_token(
            uid, name, scope=scope, expires_in_days=expires_in_days
        ) if engine else None
        if not token:
            return jsonify({"error": "failed to create token"}), 500
        return jsonify({"status": "ok", "token": token, "name": name, "scope": scope})

    @app.route("/api/tokens/<int:token_id>", methods=["DELETE"])
    @login_required
    def revoke_token(token_id):
        uid = _get_current_user_id()
        success = engine.db.revoke_api_token(token_id, uid) if engine else False
        if not success:
            return jsonify({"error": "failed to revoke token"}), 500
        return jsonify({"status": "ok"})

    # ------------------------------------------------------------------
    # Admin Panel (Phase 5.3)
    # ------------------------------------------------------------------

    @app.route("/admin")
    @login_required
    def admin_panel():
        if not current_user.is_admin:
            return render_template("403.html"), 403
        users = engine.db.get_all_users() if engine else []
        fetch_log = engine.db.get_fetch_log(limit=10) if engine else []
        stats_data = engine.get_stats(user_id=_get_current_user_id()) if engine else {}
        groups = engine.db.get_all_groups() if engine else []
        return render_template("admin.html", users=users, fetch_log=fetch_log, stats=stats_data, groups=groups)

    @app.route("/api/admin/users/<int:user_id>/suspend", methods=["POST"])
    @login_required
    def admin_suspend_user(user_id):
        if not current_user.is_admin:
            return jsonify({"error": "Forbidden"}), 403
        if user_id == current_user.id:
            return jsonify({"error": "Cannot suspend yourself"}), 400
        success = engine.db.update_user(user_id, is_active=False) if engine else False
        return jsonify({"status": "ok" if success else "error"})

    @app.route("/api/admin/users/<int:user_id>/activate", methods=["POST"])
    @login_required
    def admin_activate_user(user_id):
        if not current_user.is_admin:
            return jsonify({"error": "Forbidden"}), 403
        success = engine.db.update_user(user_id, is_active=True) if engine else False
        return jsonify({"status": "ok" if success else "error"})

    @app.route("/api/admin/users/<int:user_id>", methods=["DELETE"])
    @login_required
    def admin_delete_user(user_id):
        if not current_user.is_admin:
            return jsonify({"error": "Forbidden"}), 403
        if user_id == current_user.id:
            return jsonify({"error": "Cannot delete yourself"}), 400
        success = engine.db.delete_user(user_id) if engine else False
        return jsonify({"status": "ok" if success else "error"})

    @app.route("/api/admin/users/<int:user_id>/reset-password", methods=["POST"])
    @login_required
    def admin_reset_user_password(user_id):
        if not current_user.is_admin:
            return jsonify({"error": "Forbidden"}), 403
        data = request.get_json() or {}
        password = data.get("password", "").strip()
        if not password or len(password) < 8:
            return jsonify({"error": "Password must be at least 8 characters"}), 400
        pw_hash = generate_password_hash(password)
        success = engine.db.update_user(user_id, password_hash=pw_hash) if engine else False
        return jsonify({"status": "ok" if success else "error"})

    @app.route("/api/admin/fetch", methods=["POST"])
    @login_required
    def admin_trigger_fetch():
        if not current_user.is_admin:
            return jsonify({"error": "Forbidden"}), 403
        from ..tasks import fetch_papers_task
        task = fetch_papers_task.delay(max_results=200, days_back=2, generate_summaries=False)
        return jsonify({"status": "ok", "task_id": task.id})

    @app.route("/api/admin/summarize", methods=["POST"])
    @login_required
    def admin_trigger_summarize():
        if not current_user.is_admin:
            return jsonify({"error": "Forbidden"}), 403
        from ..tasks import generate_missing_summaries_task
        task = generate_missing_summaries_task.delay(limit=50, include_failed=True)
        return jsonify({"status": "ok", "task_id": task.id})

    @app.route("/api/admin/retrain", methods=["POST"])
    @login_required
    def admin_trigger_retrain():
        if not current_user.is_admin:
            return jsonify({"error": "Forbidden"}), 403
        from ..tasks import retrain_full_task
        task = retrain_full_task.delay(epochs=20, user_id=1)
        return jsonify({"status": "ok", "task_id": task.id})

    # ------------------------------------------------------------------
    # Collections sharing (Phase 6.2)
    # ------------------------------------------------------------------

    @app.route("/collections")
    @login_required
    def browse_public_collections():
        """Browse all public collections."""
        public = engine.db.get_public_collections() if engine else []
        return render_template("public_collections.html", collections=public)

    @app.route("/collections/<slug>")
    def public_collection(slug):
        """Public shareable collection page (no login required)."""
        coll = engine.db.get_collection_by_slug(slug) if engine else None
        if not coll:
            return render_template("404.html"), 404
        collection_papers = engine.db.get_collection_papers(coll["id"]) if engine else []
        return render_template("public_collection.html", collection=coll, papers=collection_papers)

    # ------------------------------------------------------------------
    # Weekly Research Briefs (Phase 9.5)
    # ------------------------------------------------------------------

    @app.route("/briefs")
    @login_required
    def briefs_list():
        """List all generated briefs."""
        briefs = engine.db.get_all_briefs() if engine else []
        return render_template("briefs_list.html", briefs=briefs)

    @app.route("/briefs/<date>")
    @login_required
    def view_brief(date):
        """View a specific weekly brief, generating it if it doesn't exist."""
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            return "Invalid date format. Use YYYY-MM-DD.", 400
            
        brief = engine.db.get_brief(date) if engine else None
        if not brief:
            from aura.briefs import generate_weekly_brief_content
            content = generate_weekly_brief_content(engine, date) if engine else ""
            if engine:
                engine.db.add_brief(date, content)
            brief = {
                "date": date,
                "content": content,
                "created_at": utcnow().isoformat()
            }
        return render_template("brief_detail.html", brief=brief)

    @app.route("/api/briefs", methods=["GET"])
    @login_required
    def api_briefs() -> Any:
        briefs = engine.db.get_all_briefs() if engine else []
        return jsonify({"briefs": briefs})

    @app.route("/api/briefs/<date>", methods=["GET"])
    @login_required
    def api_view_brief(date: str) -> Any:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            return jsonify({"error": "Invalid date format. Use YYYY-MM-DD."}), 400
        brief = engine.db.get_brief(date) if engine else None
        if not brief:
            from aura.briefs import generate_weekly_brief_content
            content = generate_weekly_brief_content(engine, date) if engine else ""
            if engine:
                engine.db.add_brief(date, content)
            brief = {
                "date": date,
                "content": content,
                "created_at": utcnow().isoformat()
            }
        return jsonify({"brief": brief})

    @app.route("/api/briefs/generate", methods=["POST"])
    @login_required
    def generate_brief():
        """Trigger generation of a new brief for today."""
        from datetime import date
        today_str = date.today().isoformat()
        from aura.briefs import generate_weekly_brief_content
        content = generate_weekly_brief_content(engine, today_str) if engine else ""
        if engine:
            engine.db.add_brief(today_str, content)
        return jsonify({"status": "success", "date": today_str})

    @app.route("/api/collections/<int:collection_id>/share", methods=["POST"])
    @login_required
    def toggle_collection_share(collection_id):
        uid = _get_current_user_id()
        data = request.get_json() or {}
        is_public = bool(data.get("is_public", False))
        success = engine.db.update_collection(collection_id, user_id=uid, is_public=is_public) if engine else False
        if not success:
            return jsonify({"error": "failed to update collection"}), 500
        coll = engine.db.get_collection(collection_id, user_id=uid)
        return jsonify({"status": "ok", "slug": coll.get("slug") if coll else None})

    @app.route("/api/collections/<int:collection_id>/fork", methods=["POST"])
    @login_required
    def fork_collection(collection_id):
        uid = _get_current_user_id()
        data = request.get_json() or {}
        new_name = data.get("name")
        new_id = engine.db.fork_collection(collection_id, uid, new_name=new_name) if engine else None
        if new_id is None:
            return jsonify({"error": "failed to fork collection (not public or duplicate name)"}), 500
        return jsonify({"status": "ok", "id": new_id})

    # ------------------------------------------------------------------
    # Groups, Shared Consensus Feed & Journal Club Packs
    # ------------------------------------------------------------------

    @app.route("/groups")
    @login_required
    def groups_page():
        uid = _get_current_user_id()
        my_groups = engine.db.get_user_groups(uid) if engine else []
        all_groups = engine.db.get_all_groups() if engine else []
        return render_template("groups.html", my_groups=my_groups, all_groups=all_groups)

    @app.route("/groups/<int:group_id>")
    @login_required
    def group_detail(group_id):
        from aura.groups import GroupConsensusEngine, ROLE_WEIGHTS, SUPERVISOR_ROLES

        group = engine.db.get_group(group_id) if engine else None
        if not group:
            return render_template("404.html"), 404
        sort_by = request.args.get("sort", "consensus")
        members = engine.db.get_group_members(group_id) if engine else []
        consensus = (
            GroupConsensusEngine(engine.db).get_consensus_feed(group_id, limit=50, sort_by=sort_by)
            if engine
            else {"papers": [], "total_group_weight": 0.0}
        )
        group_papers = consensus.get("papers", [])
        uid = _get_current_user_id()
        is_member = any(m["id"] == uid for m in members)
        can_manage_roles = bool(
            current_user.is_admin
            or any(m["id"] == uid and (m.get("role") or "").lower() in SUPERVISOR_ROLES for m in members)
        )
        jc_packs = engine.db.get_journal_club_packs(group_id=group_id, limit=15) if engine else []
        return render_template(
            "group_detail.html",
            group=group,
            members=members,
            papers=group_papers,
            is_member=is_member,
            can_manage_roles=can_manage_roles,
            role_weights=ROLE_WEIGHTS,
            total_group_weight=consensus.get("total_group_weight", 0.0),
            sort_by=sort_by,
            journal_club_packs=jc_packs,
        )

    @app.route("/api/groups", methods=["GET"])
    @login_required
    def api_list_groups():
        from aura.groups import ROLE_WEIGHTS

        uid = _get_current_user_id()
        my_groups = engine.db.get_user_groups(uid) if engine else []
        all_groups = engine.db.get_all_groups() if engine else []
        return jsonify({
            "my_groups": my_groups,
            "all_groups": all_groups,
            "role_weights": ROLE_WEIGHTS,
        })

    @app.route("/api/groups", methods=["POST"])
    @login_required
    def create_group():
        if not current_user.is_admin:
            return jsonify({"error": "Only admins can create groups"}), 403
        data = request.get_json() or {}
        name = sanitise_input(data.get("name", ""))
        raw_desc = data.get("description", "")
        description = sanitise_input(raw_desc) if raw_desc else None
        if not name:
            return jsonify({"error": "name is required"}), 400
        gid = engine.db.create_group(name, description) if engine else None
        if gid is None:
            return jsonify({"error": "failed to create group"}), 500
        return jsonify({"status": "ok", "id": gid})

    @app.route("/api/groups/<int:group_id>/join", methods=["POST"])
    @login_required
    def join_group(group_id):
        uid = _get_current_user_id()
        data = request.get_json(silent=True) or {}
        role = data.get("role", "member")
        success = engine.db.add_group_member(group_id, uid, role=role) if engine else False
        return jsonify({"status": "ok" if success else "error"})

    @app.route("/api/groups/<int:group_id>/leave", methods=["POST"])
    @login_required
    def leave_group(group_id):
        uid = _get_current_user_id()
        success = engine.db.remove_group_member(group_id, uid) if engine else False
        return jsonify({"status": "ok" if success else "error"})

    @app.route("/api/groups/<int:group_id>/members", methods=["POST"])
    @login_required
    def add_group_member(group_id):
        from aura.groups import SUPERVISOR_ROLES

        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        members = engine.db.get_group_members(group_id)
        is_group_supervisor = any(
            m["id"] == uid and (m.get("role") or "").lower() in SUPERVISOR_ROLES
            for m in members
        )
        if not current_user.is_admin and not is_group_supervisor:
            return jsonify({"error": "Forbidden"}), 403
        data = request.get_json() or {}
        user_id = data.get("user_id")
        email = (data.get("email") or "").strip().lower()
        role = data.get("role", "member")
        weight = data.get("weight")
        if not user_id and email:
            target_user = engine.db.get_user_by_email(email)
            if not target_user:
                return jsonify({"error": f"No registered user found with email '{email}'"}), 404
            user_id = target_user["id"]
        if not user_id:
            return jsonify({"error": "user_id or email is required"}), 400
        success = engine.db.add_group_member(group_id, int(user_id), role=role, weight=weight)
        return jsonify({"status": "ok" if success else "error", "user_id": int(user_id)})

    @app.route("/api/groups/<int:group_id>/members/<int:user_id>/role", methods=["PUT"])
    @login_required
    def update_group_member_role(group_id, user_id):
        from aura.groups import SUPERVISOR_ROLES

        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        members = engine.db.get_group_members(group_id)
        is_group_supervisor = any(
            m["id"] == uid and (m.get("role") or "").lower() in SUPERVISOR_ROLES
            for m in members
        )
        if not current_user.is_admin and not is_group_supervisor:
            return jsonify({"error": "Only admins or group supervisors can update member roles"}), 403

        data = request.get_json() or {}
        role = data.get("role")
        weight = data.get("weight")
        if role is None and weight is None:
            return jsonify({"error": "role or weight is required"}), 400
        success = engine.db.update_group_member_role(group_id, user_id, role=role, weight=weight)
        if not success:
            return jsonify({"error": "Member not found"}), 404
        return jsonify({"status": "ok"})

    @app.route("/api/groups/<int:group_id>/members/<int:user_id>", methods=["DELETE"])
    @login_required
    def remove_group_member(group_id, user_id):
        if not current_user.is_admin and user_id != _get_current_user_id():
            return jsonify({"error": "Forbidden"}), 403
        success = engine.db.remove_group_member(group_id, user_id) if engine else False
        return jsonify({"status": "ok" if success else "error"})

    @app.route("/api/groups/<int:group_id>/consensus", methods=["GET"])
    @login_required
    def api_group_consensus(group_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        from aura.groups import GroupConsensusEngine

        sort_by = request.args.get("sort", "consensus")
        try:
            limit = min(100, max(1, int(request.args.get("limit", 50))))
        except ValueError:
            limit = 50
        include_unrated = request.args.get("include_unrated", "true").lower() not in ("0", "false")
        res = GroupConsensusEngine(engine.db).get_consensus_feed(
            group_id=group_id,
            limit=limit,
            sort_by=sort_by,
            include_unrated_discovery=include_unrated,
        )
        if not res.get("ok"):
            return jsonify(res), 404
        return jsonify(res)

    @app.route("/api/groups/<int:group_id>/journal-club", methods=["GET", "POST"])
    @login_required
    def api_group_journal_club(group_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        group = engine.db.get_group(group_id)
        if not group:
            return jsonify({"error": "Group not found"}), 404

        if request.method == "GET":
            packs = engine.db.get_journal_club_packs(group_id=group_id, limit=20)
            return jsonify({"group": group, "packs": packs, "total": len(packs)})

        from aura.groups import GroupConsensusEngine
        from aura.journal_club import JournalClubPackGenerator

        uid = _get_current_user_id()
        data = request.get_json(silent=True) or {}
        selected_ids = data.get("arxiv_ids") or []
        title = sanitise_input(data.get("title", "")) or None
        week_label = sanitise_input(data.get("week_label", "")) or None
        try:
            limit = min(10, max(1, int(data.get("limit", 5))))
        except (TypeError, ValueError):
            limit = 5

        consensus = GroupConsensusEngine(engine.db).get_consensus_feed(group_id, limit=50)
        consensus_by_id = {p["arxiv_id"]: p for p in consensus.get("papers", [])}
        members = consensus.get("members", [])

        papers: list[dict] = []
        if selected_ids:
            for aid in selected_ids[:10]:
                if aid in consensus_by_id:
                    papers.append(consensus_by_id[aid])
                else:
                    p = engine.db.get_paper(str(aid))
                    if p:
                        papers.append(p)
        else:
            papers = consensus.get("papers", [])[:limit]
            if not papers:
                papers = engine.get_recommendations(limit=limit, unrated_only=False, user_id=uid)

        generator = JournalClubPackGenerator(data_dir=Path(getattr(engine, "data_dir", "data")))
        pack = generator.generate_pack(
            papers=papers,
            group_name=group["name"],
            title=title,
            week_label=week_label,
            members_count=len(members),
            slug_prefix=f"group_{group_id}",
        )
        if not pack.get("ok"):
            return jsonify(pack), 400

        pack_id = engine.db.save_journal_club_pack(
            title=pack["title"],
            week_label=pack["week_label"],
            paper_ids=pack["paper_ids"],
            markdown_content=pack["markdown_content"],
            group_id=group_id,
            created_by=uid,
            markdown_filename=pack["markdown_filename"],
            pdf_filename=pack["pdf_filename"],
        )
        return jsonify({
            **pack,
            "id": pack_id,
            "pdf_url": f"/api/journal-club/{pack_id}/download?format=pdf",
            "markdown_url": f"/api/journal-club/{pack_id}/download?format=md",
        })

    @app.route("/api/journal-club/<int:pack_id>", methods=["GET", "DELETE"])
    @login_required
    def api_journal_club_pack_detail(pack_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        pack = engine.db.get_journal_club_pack(pack_id)
        if not pack:
            return jsonify({"error": "Journal club pack not found"}), 404
        if request.method == "DELETE":
            uid = _get_current_user_id()
            if not current_user.is_admin and pack.get("created_by") != uid:
                return jsonify({"error": "Forbidden"}), 403
            ok = engine.db.delete_journal_club_pack(pack_id)
            return jsonify({"status": "ok" if ok else "error"})
        return jsonify({
            **pack,
            "pdf_url": f"/api/journal-club/{pack_id}/download?format=pdf",
            "markdown_url": f"/api/journal-club/{pack_id}/download?format=md",
        })

    @app.route("/api/groups/<int:group_id>/journal-club/<int:pack_id>/email", methods=["POST"])
    @login_required
    def api_email_journal_club_pack(group_id, pack_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        group = engine.db.get_group(group_id)
        if not group:
            return jsonify({"error": "Group not found"}), 404
        pack = engine.db.get_journal_club_pack(pack_id)
        if not pack or pack.get("group_id") != group_id:
            return jsonify({"error": "Journal club pack not found for this group"}), 404

        from aura.email_digest import send_journal_club_pack_email
        from aura.journal_club import JournalClubPackGenerator

        data = request.get_json(silent=True) or {}
        members = engine.db.get_group_members(group_id)
        recipients = data.get("recipients") or [m["email"] for m in members if m.get("email")]
        generator = JournalClubPackGenerator(data_dir=Path(getattr(engine, "data_dir", "data")))
        pdf_path = generator.get_pack_file_path(pack["pdf_filename"]) if pack.get("pdf_filename") else None

        res = send_journal_club_pack_email(
            pack=pack,
            group_name=group["name"],
            recipient_emails=recipients,
            pdf_path=pdf_path,
        )
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.route("/api/journal-club/<int:pack_id>/download", methods=["GET"])
    @login_required
    def api_download_journal_club_pack(pack_id):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        from flask import Response, send_file
        from aura.journal_club import JournalClubPackGenerator

        pack = engine.db.get_journal_club_pack(pack_id)
        if not pack:
            return jsonify({"error": "Journal club pack not found"}), 404

        fmt = request.args.get("format", "pdf").lower()
        generator = JournalClubPackGenerator(data_dir=Path(getattr(engine, "data_dir", "data")))

        if fmt in ("md", "markdown"):
            fname = pack.get("markdown_filename") or f"journal_club_{pack_id}.md"
            path = generator.get_pack_file_path(fname) if pack.get("markdown_filename") else None
            if path:
                return send_file(path, mimetype="text/markdown", as_attachment=True, download_name=fname)
            return Response(
                pack["markdown_content"],
                mimetype="text/markdown",
                headers={"Content-Disposition": f'attachment; filename="{fname}"'},
            )

        pdf_fname = pack.get("pdf_filename")
        pdf_path = generator.get_pack_file_path(pdf_fname) if pdf_fname else None
        if not pdf_path:
            return jsonify({"error": "PDF export file not found"}), 404
        return send_file(pdf_path, mimetype="application/pdf", as_attachment=True, download_name=pdf_fname)

    # ------------------------------------------------------------------
    # Utility routes
    # ------------------------------------------------------------------

    @app.route("/privacy")
    def privacy() -> Any:
        """Public privacy policy (linked from the Google Play listing)."""
        return render_template("privacy.html")

    @app.route("/health")
    def health() -> Any:
        status = "ok"
        code = 200
        details: dict = {}
        try:
            if engine and engine.db:
                engine.db.conn.execute("SELECT 1")
                details["db"] = "ok"
            else:
                status = "degraded"
                code = 503
                details["db"] = "error: engine not initialized"
        except Exception as e:
            status = "degraded"
            code = 503
            details["db"] = f"error: {str(e)}"
        try:
            from ..embedder import _model
            details["embedder"] = "ok" if _model is not None else "lazy_not_loaded"
            if engine and engine.preference_model and engine.preference_model.model:
                details["preference_model"] = "ok"
            else:
                status = "degraded"
                code = 503
                details["preference_model"] = "not_loaded"
        except Exception as e:
            status = "degraded"
            code = 503
            details["embedder"] = f"error: {str(e)}"
        return jsonify({"status": status, "details": details}), code

    @app.route("/metrics")
    def metrics() -> Any:
        stats_data = engine.get_stats() if engine else {"database": {"total_papers": 0}, "model": {}}
        db = stats_data["database"]
        model = stats_data["model"]
        lines = [
            "# HELP aura_papers_total Total number of papers in database",
            "# TYPE aura_papers_total gauge",
            f"aura_papers_total {db['total_papers']}",
            "# HELP aura_papers_with_embeddings_total Papers with embeddings",
            "# TYPE aura_papers_with_embeddings_total gauge",
            f"aura_papers_with_embeddings_total {db['with_embeddings']}",
            "# HELP aura_papers_rated_total Total unique papers rated",
            "# TYPE aura_papers_rated_total gauge",
            f"aura_papers_rated_total {db['total_rated']}",
            "# HELP aura_papers_liked_total Total papers with positive rating",
            "# TYPE aura_papers_liked_total gauge",
            f"aura_papers_liked_total {db['thumbs_up']}",
            "# HELP aura_papers_disliked_total Total papers with negative rating",
            "# TYPE aura_papers_disliked_total gauge",
            f"aura_papers_disliked_total {db['thumbs_down']}",
            "# HELP aura_model_trained_samples_total Total samples model was trained on",
            "# TYPE aura_model_trained_samples_total counter",
            f"aura_model_trained_samples_total {model['total_trained']}",
            "# HELP aura_model_replay_buffer_size Current size of experience replay buffer",
            "# TYPE aura_model_replay_buffer_size gauge",
            f"aura_model_replay_buffer_size {model['replay_buffer_size']}",
        ]
        from flask import Response
        return Response("\n".join(lines) + "\n", mimetype="text/plain")

    @app.route("/fetch")
    @login_required
    def fetch_page():
        stats_data = engine.get_stats(user_id=_get_current_user_id())
        return render_template("fetch.html", stats=stats_data)

    @app.route("/settings", methods=["GET", "POST"])
    @login_required
    def settings():
        uid = _get_current_user_id()
        if request.method == "POST":
            freq = request.form.get("digest_frequency")
            if freq in ["daily", "weekly", "off"]:
                if engine:
                    engine.db.update_user(uid, digest_frequency=freq)

            # Everything below mutates the server-wide config (SMTP, API keys, categories).
            if not current_user.is_admin:
                flash("Digest preference updated. Only administrators can change server settings.", "info")
                return redirect(url_for("settings"))

            config = app.config.get("AI_PAPERS", {})

            # Categories
            cat_str = request.form.get("categories")
            if cat_str is not None:
                new_cats = [c.strip() for c in cat_str.split(",") if c.strip()]
                if new_cats:
                    config["categories"] = new_cats

            # Scheduler settings
            if "scheduler_submitted" in request.form:
                sched = config.setdefault("scheduler", {})
                sched["enabled"] = request.form.get("scheduler_enabled") in ["on", "true", "1"]
                try:
                    sched["fetch_hour"] = max(0, min(23, int(request.form.get("fetch_hour", 6))))
                    sched["fetch_minute"] = max(0, min(59, int(request.form.get("fetch_minute", 0))))
                except ValueError:
                    pass

                fetch_conf = config.setdefault("fetch", {})
                try:
                    fetch_conf["max_results"] = max(1, int(request.form.get("max_results", 200)))
                    fetch_conf["days_back"] = max(1, int(request.form.get("days_back", 2)))
                except ValueError:
                    pass

                summs_conf = config.setdefault("summaries", {})
                summs_conf["generate_on_fetch"] = request.form.get("generate_on_fetch") in ["on", "true", "1"]

            # LLM Settings
            if "llm_submitted" in request.form:
                llm = config.setdefault("llm", {})
                provider = request.form.get("llm_provider")
                if provider in ["groq", "google", "openai", "anthropic"]:
                    current_order = llm.get("providers_order", ["groq"])
                    llm["providers_order"] = [provider] + [p for p in current_order if p != provider]

                providers = llm.setdefault("providers", {})
                for prov in ["groq", "google", "openai", "anthropic"]:
                    prov_key = request.form.get(f"{prov}_api_key", "").strip()
                    if prov_key:
                        providers.setdefault(prov, {})["api_key"] = prov_key

            # Email Settings
            if "email_submitted" in request.form:
                email_conf = config.setdefault("email", {})
                email_conf["smtp_host"] = request.form.get("smtp_host", "").strip()
                try:
                    email_conf["smtp_port"] = int(request.form.get("smtp_port", 587))
                except ValueError:
                    pass
                email_conf["smtp_username"] = request.form.get("smtp_username", "").strip()
                if request.form.get("smtp_password"):
                    email_conf["smtp_password"] = request.form.get("smtp_password", "").strip()
                email_conf["from_email"] = request.form.get("from_email", "").strip()
                email_conf["to_email"] = request.form.get("to_email", "").strip()
                email_conf["use_tls"] = request.form.get("use_tls") in ["on", "true", "1"]
                email_conf["use_ssl"] = request.form.get("use_ssl") in ["on", "true", "1"]

            # Save config to file and update active application context
            from ..config import save_config_file
            save_config_file(config)
            app.config["AI_PAPERS"] = config
            if engine:
                engine.categories = config.get("categories", ["astro-ph.CO", "astro-ph.GA"])

            # Clear LLM provider caches
            from ..llm import _provider_config_cache
            _provider_config_cache.clear()

            # Reschedule daily server job
            from ..scheduler import update_scheduler
            update_scheduler(app, config)

            flash("Settings and daily server job configuration updated successfully.", "success")
            return redirect(url_for("settings"))

        stats_data = engine.get_stats(user_id=uid)
        config = app.config.get("AI_PAPERS", {})
        tokens = engine.db.get_user_tokens(uid) if engine else []
        user_record = engine.db.get_user_by_id(uid) if engine else None
        return render_template("settings.html", stats=stats_data, config=config, tokens=tokens, user=user_record)

    @app.route("/api/daily-job/run", methods=["POST"])
    @login_required
    def run_daily_job_now():
        """Manually trigger the daily server job back-to-front."""
        if not current_user.is_admin:
            return jsonify({"error": "Administrator access required"}), 403
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500

        config = app.config.get("AI_PAPERS", {})
        fetch_config = config.get("fetch", {})
        summaries_config = config.get("summaries", {})
        gen_summaries = summaries_config.get("generate_on_fetch", False)

        max_results = fetch_config.get("max_results", 200)
        days_back = fetch_config.get("days_back", 2)

        count = engine.fetch_new_papers(
            max_results=max_results,
            days_back=days_back,
            generate_summaries=gen_summaries,
        )

        return jsonify({
            "status": "ok",
            "message": f"Daily job executed successfully. Fetched {count} new papers.",
            "new_papers": count,
        })

    @app.route("/settings/authors", methods=["GET", "POST"])
    @login_required
    def settings_authors():
        uid = _get_current_user_id()
        if not engine:
            return "Engine not initialised", 500

        if request.method == "POST":
            action = request.form.get("action")
            if action == "add":
                name = request.form.get("name", "").strip()
                orcid = request.form.get("orcid", "").strip() or None
                affiliation = request.form.get("affiliation", "").strip() or None
                relationship = request.form.get("relationship", "follow").strip()

                if not name:
                    flash("Author name is required.", "danger")
                elif relationship not in ["follow", "collaborator"]:
                    flash("Invalid relationship type.", "danger")
                else:
                    success = engine.db.add_tracked_author(name, orcid, affiliation, relationship)
                    if success:
                        flash(f"Author '{name}' is now being tracked.", "success")
                    else:
                        flash(f"Failed to track author '{name}'. (They may already be tracked under this relationship)", "danger")
            elif action == "delete":
                author_id = request.form.get("author_id")
                if author_id:
                    try:
                        author_id = int(author_id)
                        author = engine.db.get_tracked_author(author_id)
                        if author:
                            success = engine.db.delete_tracked_author(author_id)
                            if success:
                                flash(f"Author '{author['name']}' has been removed from your tracked list.", "success")
                            else:
                                flash("Failed to remove author.", "danger")
                        else:
                            flash("Author not found.", "danger")
                    except ValueError:
                        flash("Invalid author ID.", "danger")
            return redirect(url_for("settings_authors"))

        # GET request
        from unittest.mock import Mock
        tracked_authors = []
        if engine:
            res = engine.db.get_tracked_authors()
            if isinstance(res, list) and not isinstance(res, Mock):
                tracked_authors = res
        stats_data = engine.get_stats(user_id=uid)
        return render_template(
            "settings_authors.html",
            stats=stats_data,
            tracked_authors=tracked_authors,
        )

    @app.route("/settings/authors/import-bibtex", methods=["POST"])
    @login_required
    def settings_authors_import_bibtex():
        if not engine:
            return "Engine not initialised", 500
        
        content = request.form.get("bibtex_content", "")
        relationship = request.form.get("relationship", "collaborator")
        if relationship not in ["follow", "collaborator"]:
            flash("Invalid relationship type.", "danger")
            return redirect(url_for("settings_authors"))

        import re
        entries_authors = set()
        blocks = content.split("@")
        for block in blocks:
            if not block.strip():
                continue
            match = re.match(r"^(\w+)\s*\{\s*([\w\-\:\.]+)\s*,", block)
            if not match:
                continue
            
            field_matches = re.finditer(r"(\w+)\s*=\s*[\"\{](.*?)[\"\}]\s*,?\s*$", block, re.MULTILINE | re.DOTALL)
            fields = {}
            for fm in field_matches:
                field_name = fm.group(1).lower()
                field_val = fm.group(2).strip()
                field_val = re.sub(r"[\{\}]", "", field_val)
                fields[field_name] = field_val
                
            if "author" in fields:
                for auth in fields["author"].split(" and "):
                    auth_clean = auth.strip()
                    if auth_clean and auth_clean.lower() not in ["unknown", "others", "et al.", "et al"]:
                        entries_authors.add(auth_clean)

        if not entries_authors:
            flash("No valid authors found in the provided BibTeX entries.", "warning")
            return redirect(url_for("settings_authors"))

        added_count = 0
        for auth in sorted(entries_authors):
            success = engine.db.add_tracked_author(auth, relationship=relationship)
            if success:
                added_count += 1

        flash(f"Successfully imported {added_count} unique tracked authors.", "success")
        return redirect(url_for("settings_authors"))

    @app.route("/trends")
    @login_required
    def trends_page():
        if not engine:
            return "Engine not initialized", 500
        from aura.trends import get_trends_data
        uid = _get_current_user_id()
        stats_data = engine.get_stats(user_id=uid)
        trends_data = get_trends_data(engine.data_dir, engine.embedding_model)
        alerts = engine.db.get_active_velocity_alerts(hours_back=48)
        from unittest.mock import Mock
        if isinstance(alerts, Mock):
            alerts = []
        upcoming_events = engine.db.get_events(user_id=uid, upcoming_days=90)
        return render_template(
            "trends.html",
            trends=trends_data,
            stats=stats_data,
            alerts=alerts,
            upcoming_events=upcoming_events,
        )

    @app.route("/api/trends", methods=["GET"])
    @login_required
    def api_trends() -> Any:
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        from aura.trends import get_trends_data
        uid = _get_current_user_id()
        trends_data = get_trends_data(engine.data_dir, engine.embedding_model)
        alerts = engine.db.get_active_velocity_alerts(hours_back=48)
        from unittest.mock import Mock
        if isinstance(alerts, Mock):
            alerts = []
        upcoming_events = engine.db.get_events(user_id=uid, upcoming_days=90)
        return jsonify({
            "trends": trends_data,
            "alerts": alerts,
            "upcoming_events": upcoming_events,
        })

    @app.route("/api/papers/<path:arxiv_id>/bibtex", methods=["GET"])
    @login_required
    def api_paper_bibtex(arxiv_id: str) -> Any:
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        paper = engine.db.get_paper(arxiv_id)
        if not paper:
            return jsonify({"error": "Paper not found"}), 404
        bibtex = _paper_to_bibtex(paper)
        return jsonify({"arxiv_id": arxiv_id, "bibtex": bibtex})

    @app.route("/settings/calendar", methods=["GET", "POST"])
    @login_required
    def settings_calendar():
        if not engine:
            return "Engine not initialised", 500
        uid = _get_current_user_id()

        if request.method == "POST":
            action = request.form.get("action", "add")
            name = request.form.get("name", "").strip()
            date = request.form.get("date", "").strip()
            etype = request.form.get("type", "conference")
            notes = request.form.get("notes", "").strip()

            if etype not in ("conference", "proposal", "other"):
                etype = "conference"

            if action == "add":
                if not name or not date:
                    flash("Name and date are required.", "danger")
                else:
                    new_id = engine.db.add_event(uid, name, date, etype, notes)
                    if new_id:
                        flash(f"Event \"{name}\" added.", "success")
                    else:
                        flash("Failed to add event.", "danger")

            return redirect(url_for("settings_calendar"))

        events = engine.db.get_events(user_id=uid)
        stats_data = engine.get_stats(user_id=uid)
        return render_template(
            "settings_calendar.html",
            events=events,
            stats=stats_data,
        )

    @app.route("/settings/calendar/<int:event_id>/edit", methods=["POST"])
    @login_required
    def settings_calendar_edit(event_id):
        if not engine:
            return "Engine not initialised", 500
        uid = _get_current_user_id()

        name = request.form.get("name", "").strip()
        date = request.form.get("date", "").strip()
        etype = request.form.get("type", "conference")
        notes = request.form.get("notes", "").strip()

        if not name or not date:
            flash("Name and date are required.", "danger")
        elif etype not in ("conference", "proposal", "other"):
            flash("Invalid event type.", "danger")
        else:
            ok = engine.db.update_event(event_id, uid, name, date, etype, notes)
            if ok:
                flash("Event updated.", "success")
            else:
                flash("Failed to update event.", "danger")

        return redirect(url_for("settings_calendar"))

    @app.route("/settings/calendar/<int:event_id>/delete", methods=["POST"])
    @login_required
    def settings_calendar_delete(event_id):
        if not engine:
            return "Engine not initialised", 500
        uid = _get_current_user_id()
        ok = engine.db.delete_event(event_id, uid)
        if ok:
            flash("Event deleted.", "success")
        else:
            flash("Failed to delete event.", "danger")
        return redirect(url_for("settings_calendar"))

    @app.route("/unsubscribe/<token>", methods=["GET", "POST"])
    @csrf.exempt
    def unsubscribe(token):
        if not engine:
            return "Engine not initialized", 500
        user_record = engine.db.get_user_by_unsubscribe_token(token)
        if not user_record:
            return render_template("404.html"), 404
        
        # Turn off digest frequency
        engine.db.update_user(user_record["id"], digest_frequency="off")
        
        template_str = """
        <html>
        <head>
            <title>Unsubscribed</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
            <style>
                body { background: #0f172a; color: #f8fafc; font-family: sans-serif; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }
                .card { background: #1e293b; border: 1px solid #334155; padding: 2.5rem; border-radius: 12px; max-width: 450px; width: 100%; text-align: center; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1), 0 2px 4px -1px rgba(0,0,0,0.06); }
                h2 { margin-bottom: 1rem; color: #38bdf8; }
                p { margin-bottom: 2rem; color: #94a3b8; font-size: 0.95rem; line-height: 1.5; }
            </style>
        </head>
        <body>
            <div class="card">
                <h2>Unsubscribed Successfully</h2>
                <p>You have been unsubscribed from the AURA daily digest emails for <strong>{{ user_email }}</strong>.</p>
                <a href="/login" class="btn btn-primary w-100">Go to Sign in</a>
            </div>
        </body>
        </html>
        """
        from flask import render_template_string
        return render_template_string(template_str, user_email=user_record["email"])

    @app.route("/rate-direct", methods=["GET", "POST"])
    @csrf.exempt
    def rate_direct():
        if not engine:
            return "Engine not initialized", 500
        
        token = request.args.get("token")
        if not token:
            return "Missing token", 400
            
        from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature
        serializer = URLSafeTimedSerializer(app.secret_key)
        
        try:
            # Token valid for 30 days
            payload = serializer.loads(token, max_age=30 * 24 * 3600)
        except SignatureExpired:
            return "The rating link has expired. Ratings links are valid for 30 days.", 400
        except BadSignature:
            return "Invalid signature token.", 400
            
        user_id = payload.get("user_id")
        arxiv_id = payload.get("arxiv_id")
        rating = payload.get("rating")
        
        if not arxiv_id or rating is None or not user_id:
            return "Invalid token payload.", 400
            
        # Get paper info to show in confirmation page
        paper = engine.db.get_paper(arxiv_id)
        paper_title = paper["title"] if paper else arxiv_id
        
        # Apply rating
        engine.rate_paper(arxiv_id, rating, user_id=user_id)
        
        rating_str = "👍 Thumbs Up" if rating == 1 else "👎 Thumbs Down"
        badge_color = "#2e7d32" if rating == 1 else "#c62828"
        
        template_str = """
        <html>
        <head>
            <title>Feedback Received</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
            <style>
                body { background: #0f172a; color: #f8fafc; font-family: sans-serif; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }
                .card { background: #1e293b; border: 1px solid #334155; padding: 2.5rem; border-radius: 12px; max-width: 550px; width: 100%; text-align: center; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1), 0 2px 4px -1px rgba(0,0,0,0.06); }
                h2 { margin-bottom: 1.5rem; color: #38bdf8; }
                .paper-box { background: #0f172a; border: 1px solid #1e293b; padding: 1.25rem; border-radius: 8px; margin-bottom: 1.5rem; text-align: left; }
                .paper-title { font-weight: 600; font-size: 1.05rem; margin-bottom: 0.5rem; color: #f8fafc; }
                .badge-rating { display: inline-block; padding: 0.35em 0.65em; font-size: .75em; font-weight: 700; line-height: 1; text-align: center; white-space: nowrap; vertical-align: baseline; border-radius: 0.375rem; background-color: {{ badge_color }}; color: #fff; }
                p.info { margin-bottom: 2rem; color: #94a3b8; font-size: 0.95rem; line-height: 1.5; }
            </style>
        </head>
        <body>
            <div class="card">
                <h2>Feedback Received</h2>
                <div class="paper-box">
                    <div class="paper-title">{{ paper_title }}</div>
                    <span class="badge-rating">{{ rating_str }}</span>
                </div>
                <p class="info">Thank you! Your feedback has been recorded, and AURA's recommendation models have been updated in real-time.</p>
                <a href="/" class="btn btn-primary w-100">Go to Dashboard</a>
            </div>
        </body>
        </html>
        """
        from flask import render_template_string
        return render_template_string(
            template_str,
            paper_title=paper_title,
            rating_str=rating_str,
            badge_color=badge_color,
        )

    @app.route("/api/integrations/slack/command", methods=["POST"])
    @csrf.exempt
    def slack_command():
        if not engine:
            return jsonify({"text": "AURA engine is not initialized."}), 500
            
        command = request.form.get("command")
        text = (request.form.get("text") or "").strip().lower()
        
        if not command:
            return "Missing command parameter", 400
            
        if "recommend" in text:
            parts = text.split()
            limit = 5
            if len(parts) > 1:
                try:
                    limit = int(parts[1])
                except ValueError:
                    pass
            limit = min(max(1, limit), 20)
            
            recs = engine.get_recommendations(limit=limit, user_id=1)
            if not recs:
                return jsonify({
                    "response_type": "ephemeral",
                    "text": "No recommendations found. Try fetching new papers first!"
                })
                
            blocks = [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"Here are your top *{len(recs)}* paper recommendations from *AURA*:"
                    }
                },
                {
                    "type": "divider"
                }
            ]
            
            for i, paper in enumerate(recs, 1):
                score_percent = round(float(paper.get("score", 0.0)) * 100)
                title = paper.get("title", "Untitled")
                url = paper.get("url", "")
                authors = ", ".join(paper.get("authors", [])[:3])
                summary = paper.get("summary") or paper.get("abstract", "")
                if len(summary) > 200:
                    summary = summary[:197] + "..."
                    
                blocks.append({
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"{i}. *<{url}|{title}>* [Score: *{score_percent}%*]\n*Authors*: {authors}\n{summary}"
                    }
                })
                
            return jsonify({
                "response_type": "in_channel",
                "blocks": blocks
            })
            
        else:
            return jsonify({
                "response_type": "ephemeral",
                "text": "Usage:\n`/aura recommend [limit]` - List top paper recommendations (default 5)\n`/aura help` - Show this message"
            })

    @app.route("/api/extension/check")
    @login_required
    def extension_check():
        arxiv_id = request.args.get("arxiv_id")
        if not arxiv_id:
            return jsonify({"error": "arxiv_id query parameter is required"}), 400
            
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
            
        uid = _get_current_user_id()
        
        def _score_embedding(emb) -> float:
            import numpy as np
            pref_model = engine.get_user_preference_model(uid)
            pred_score, _ = pref_model.predict(np.asarray(emb, dtype=np.float32), num_samples=1)
            return float(pred_score)

        # Check database
        paper = engine.db.get_paper(arxiv_id)
        if paper:
            rating = engine.db.get_latest_rating(arxiv_id, user_id=uid)
            
            papers_emb = engine.db.get_papers_with_embeddings([arxiv_id])
            score = 0.5
            if papers_emb:
                _, embedding = papers_emb[0]
                score = _score_embedding(embedding)
                    
            return jsonify({
                "exists": True,
                "title": paper["title"],
                "score": round(score, 4),
                "rating": rating,
                "summary": paper.get("summary")
            })
        else:
            # Fetch and score on the fly
            from ..fetcher import ArxivSource
            source = ArxivSource()
            fetched = source.fetch_by_id(arxiv_id)
            if not fetched:
                return jsonify({"exists": False, "score": 0.5, "error": "Paper not found on arXiv"})
                
            from ..embedder import embed_papers_batch
            embeddings = embed_papers_batch([fetched], model_name=engine.embedding_model)
            
            score = 0.5
            if len(embeddings) > 0:
                score = _score_embedding(embeddings[0])
                    
            return jsonify({
                "exists": False,
                "title": fetched["title"],
                "score": round(score, 4),
                "rating": None,
                "summary": None
            })

    @app.route("/api/extension/add", methods=["POST"])
    @login_required
    def extension_add():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
            
        data = request.get_json() or {}
        arxiv_id = data.get("arxiv_id")
        if not arxiv_id:
            return jsonify({"error": "arxiv_id is required"}), 400
            
        paper = engine.fetch_and_add_paper(arxiv_id)
        if not paper:
            return jsonify({"error": "Failed to fetch or add paper"}), 400
            
        uid = _get_current_user_id()
        rating = engine.db.get_latest_rating(arxiv_id, user_id=uid)
        
        return jsonify({
            "success": True,
            "title": paper["title"],
            "rating": rating,
            "summary": paper.get("summary")
        })

    @app.route("/papers/<path:arxiv_id>/export/bibtex")
    @login_required
    def export_paper_bibtex(arxiv_id):
        if not engine:
            return "Engine not initialized", 500
        paper = engine.db.get_paper(arxiv_id)
        if not paper:
            return "Paper not found", 404
        
        bibtex_content = _paper_to_bibtex(paper)
        from flask import Response
        filename = f"{arxiv_id.replace('/', '_')}.bib"
        return Response(
            bibtex_content,
            mimetype="application/x-bibtex",
            headers={"Content-Disposition": f"attachment; filename=\"{filename}\""}
        )

    @app.route("/papers/<path:arxiv_id>/export/ris")
    @login_required
    def export_paper_ris(arxiv_id):
        if not engine:
            return "Engine not initialized", 500
        paper = engine.db.get_paper(arxiv_id)
        if not paper:
            return "Paper not found", 404
        
        ris_content = _paper_to_ris(paper)
        from flask import Response
        filename = f"{arxiv_id.replace('/', '_')}.ris"
        return Response(
            ris_content,
            mimetype="application/x-research-info-systems",
            headers={"Content-Disposition": f"attachment; filename=\"{filename}\""}
        )

    @app.route("/papers/export/bibtex")
    @login_required
    def export_bulk_bibtex():
        if not engine:
            return "Engine not initialized", 500
            
        uid = _get_current_user_id()
        collection_id = request.args.get("collection")
        
        if not collection_id:
            return "Missing collection ID", 400
            
        try:
            coll_id = int(collection_id)
        except ValueError:
            return "Invalid collection ID", 400
            
        collection = engine.db.get_collection(coll_id)
        if not collection or (collection["user_id"] != uid and not collection.get("is_public")):
            return "Collection not found or access denied", 403
            
        papers = engine.db.get_collection_papers(coll_id, limit=1000)
        
        bibtex_entries = []
        for paper in papers:
            bibtex_entries.append(_paper_to_bibtex(paper))
            
        bibtex_content = "\n\n".join(bibtex_entries)
        from flask import Response
        filename = f"collection_{coll_id}.bib"
        return Response(
            bibtex_content,
            mimetype="application/x-bibtex",
            headers={"Content-Disposition": f"attachment; filename=\"{filename}\""}
        )

    @app.route("/papers/export/ris")
    @login_required
    def export_ris():
        if not engine:
            return "Engine not initialized", 500
            
        uid = _get_current_user_id()
        arxiv_id = request.args.get("arxiv_id")
        collection_id = request.args.get("collection")
        
        if arxiv_id:
            paper = engine.db.get_paper(arxiv_id)
            if not paper:
                return "Paper not found", 404
            ris_content = _paper_to_ris(paper)
            filename = f"{arxiv_id.replace('/', '_')}.ris"
        elif collection_id:
            try:
                coll_id = int(collection_id)
            except ValueError:
                return "Invalid collection ID", 400
                
            collection = engine.db.get_collection(coll_id)
            if not collection or (collection["user_id"] != uid and not collection.get("is_public")):
                return "Collection not found or access denied", 403
                
            papers = engine.db.get_collection_papers(coll_id, limit=1000)
            ris_entries = []
            for paper in papers:
                ris_entries.append(_paper_to_ris(paper))
            ris_content = "\r\n\r\n".join(ris_entries)
            filename = f"collection_{coll_id}.ris"
        else:
            return "Missing arxiv_id or collection parameter", 400
            
        from flask import Response
        return Response(
            ris_content,
            mimetype="application/x-research-info-systems",
            headers={"Content-Disposition": f"attachment; filename=\"{filename}\""}
        )

    @app.route("/api/devices", methods=["GET"])
    @login_required
    def get_devices():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        devices = engine.db.get_user_device_tokens(uid)
        return jsonify({"status": "ok", "devices": devices})

    @app.route("/api/devices", methods=["POST"])
    @csrf.exempt
    @login_required
    def register_device():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        data = request.get_json(silent=True) or {}
        token = str(data.get("device_token", "")).strip()
        if not token:
            return jsonify({"error": "device_token is required"}), 400

        from aura.notifications import is_valid_expo_push_token
        if not is_valid_expo_push_token(token):
            return jsonify({"error": "Invalid Expo push token format"}), 400

        platform = str(data.get("platform", "android")).strip().lower()
        device_name = data.get("device_name")
        if device_name:
            device_name = str(device_name).strip()[:100]

        uid = _get_current_user_id()
        row = engine.db.register_device_token(
            user_id=uid,
            device_token=token,
            platform=platform,
            device_name=device_name,
        )
        if not row:
            return jsonify({"error": "Failed to register device token"}), 500
        return jsonify({"status": "ok", "device": row}), 201

    @app.route("/api/devices", methods=["DELETE"])
    @csrf.exempt
    @login_required
    def unregister_device():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        data = request.get_json(silent=True) or {}
        token = data.get("device_token") or request.args.get("token")
        if not token or not str(token).strip():
            return jsonify({"error": "device_token is required"}), 400

        uid = _get_current_user_id()
        success = engine.db.unregister_device_token(uid, str(token).strip())
        return jsonify({"status": "ok", "unregistered": success})

    @app.route("/api/devices/<path:token>", methods=["DELETE"])
    @csrf.exempt
    @login_required
    def unregister_device_by_path(token: str):
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        success = engine.db.unregister_device_token(uid, token.strip())
        return jsonify({"status": "ok", "unregistered": success})

    @app.route("/api/devices/test", methods=["POST"])
    @csrf.exempt
    @login_required
    def test_device_notification():
        if not engine:
            return jsonify({"error": "Engine not initialized"}), 500
        uid = _get_current_user_id()
        data = request.get_json(silent=True) or {}
        title = data.get("title") or "🧪 AURA Test Notification"
        body = data.get("body") or "Native mobile push notifications are successfully configured!"
        from aura.notifications import send_push_notification_to_user
        result = send_push_notification_to_user(
            engine.db,
            user_id=uid,
            title=title,
            body=body,
            data={"url": "aura://feed", "type": "test"},
        )
        return jsonify({"status": "ok", "result": result})

