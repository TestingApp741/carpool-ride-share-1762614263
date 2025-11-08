from flask import Flask, jsonify, send_from_directory, request
from pathlib import Path
import os
import sys
import argparse
import random
import socket
import logging

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

app = Flask(__name__)

# Configure JSON responses to ensure consistent behavior
app.config['JSONIFY_PRETTYPRINT_REGULAR'] = False
app.config['JSON_SORT_KEYS'] = False


@app.route("/")
def serve_smoke_test():
    """
    Serve the smoke-test HTML file located in the same directory as this script.
    This allows previewing the UI without requiring Flask static folders.
    """
    base_dir = Path(__file__).resolve().parent
    filename = "test_index.html"
    file_path = base_dir / filename
    if not file_path.is_file():
        return (
            "<h1>Smoke test file not found</h1>"
            "<p>Please ensure <code>test_index.html</code> exists in the application directory.</p>",
            404,
        )
    return send_from_directory(base_dir, filename)


@app.route("/api/health")
def health_check():
    """
    Health check endpoint for automated monitoring.
    Returns a simple JSON indicating the service status.
    """
    return jsonify({"status": "ok"}), 200


def find_free_port():
    """
    Find a free port on localhost by binding to port 0.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def parse_cli_args():
    """
    Parse command line arguments for host and port.
    """
    parser = argparse.ArgumentParser(description="Run the Carpool Flask server.")
    parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="Host IP address to listen on (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port number to listen on (default: environment variable or random free port)",
    )
    args, unknown = parser.parse_known_args()
    return args


def get_server_config():
    """
    Determine the host and port to run the server on.
    Priority:
    1. CLI arguments
    2. Environment variables PREVIEW_SERVER_PORT or PORT
    3. Defaults: host=0.0.0.0, port=random free port
    """
    args = parse_cli_args()

    host = args.host if args.host else "0.0.0.0"

    if args.port is not None:
        port = args.port
    else:
        env_port = os.getenv("PREVIEW_SERVER_PORT") or os.getenv("PORT")
        if env_port and env_port.isdigit():
            port = int(env_port)
        else:
            port = find_free_port()

    return host, port


def configure_logging():
    """
    Configure logging for the application.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def register_blueprints(app):
    """
    Register blueprints for modular routing.
    Placeholder for future blueprint registrations:
    - user_auth
    - rides
    - messaging
    - admin_dashboard
    """
    # Example:
    # from user_auth.routes import user_auth_bp
    # app.register_blueprint(user_auth_bp, url_prefix="/auth")
    # from rides.routes import rides_bp
    # app.register_blueprint(rides_bp, url_prefix="/rides")
    # from messaging.routes import messaging_bp
    # app.register_blueprint(messaging_bp, url_prefix="/messages")
    # from admin_dashboard.routes import admin_bp
    # app.register_blueprint(admin_bp, url_prefix="/admin")
    pass


def setup_middleware(app):
    """
    Setup middleware for security and session management.
    This includes:
    - Secure session cookie configuration
    - CSRF protection (if applicable)
    - Security headers
    """
    from flask import session
    from flask.sessions import SecureCookieSessionInterface
    from werkzeug.middleware.proxy_fix import ProxyFix

    # Trust proxy headers (X-Forwarded-For etc.) if behind a reverse proxy/load balancer
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    # Secure session cookie settings
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )

    # CSRF protection can be added here if using Flask-WTF or similar
    # For example:
    # from flask_wtf import CSRFProtect
    # csrf = CSRFProtect(app)

    # Add security headers via after_request
    @app.after_request
    def set_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer-when-downgrade"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self'; "
            "connect-src 'self';"
        )
        return response


def create_app():
    """
    Application factory to create and configure the Flask app.
    """
    configure_logging()
    register_blueprints(app)
    setup_middleware(app)
    return app


app = create_app()


if __name__ == "__main__":
    host, port = get_server_config()
    logging.info(f"Starting Carpool Flask server on {host}:{port}")
    try:
        app.run(host=host, port=port, debug=False)
    except Exception as e:
        logging.error(f"Failed to start server: {e}")
        sys.exit(1)