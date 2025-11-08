import logging
import datetime
from typing import Optional, Dict, Any
from functools import wraps

from flask import Blueprint, request, jsonify, current_app, g
from werkzeug.security import generate_password_hash, check_password_hash
import jwt
import requests

from backend.database import get_user_by_email, create_user, get_user_by_id
from backend.session import create_session_token, invalidate_session_token, verify_session_token

auth_bp = Blueprint('auth', __name__, url_prefix='/auth')

logger = logging.getLogger(__name__)


def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = None
        auth_header = request.headers.get('Authorization', None)
        if auth_header and auth_header.startswith('Bearer '):
            token = auth_header.split(' ')[1]

        if not token:
            return jsonify({'error': 'Token is missing!'}), 401

        try:
            payload = verify_session_token(token)
            user_id = payload.get('sub')
            user = get_user_by_id(user_id)
            if not user:
                return jsonify({'error': 'User not found!'}), 401
            g.current_user = user
        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Token expired! Please log in again.'}), 401
        except jwt.InvalidTokenError:
            return jsonify({'error': 'Invalid token!'}), 401
        except Exception as e:
            logger.error(f"Token verification failed: {e}")
            return jsonify({'error': 'Authentication failed!'}), 401

        return f(*args, **kwargs)

    return decorated


def validate_registration_data(data: Dict[str, Any]) -> Optional[str]:
    required_fields = ['email', 'password', 'full_name']
    for field in required_fields:
        if field not in data or not data[field]:
            return f"Missing required field: {field}"

    if '@' not in data['email'] or '.' not in data['email']:
        return "Invalid email format"

    if len(data['password']) < 8:
        return "Password must be at least 8 characters long"

    return None


@auth_bp.route('/register', methods=['POST'])
def register():
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Invalid JSON payload'}), 400

        validation_error = validate_registration_data(data)
        if validation_error:
            return jsonify({'error': validation_error}), 400

        existing_user = get_user_by_email(data['email'].lower())
        if existing_user:
            return jsonify({'error': 'Email already registered'}), 409

        hashed_password = generate_password_hash(data['password'], method='pbkdf2:sha256', salt_length=16)

        user = create_user(
            email=data['email'].lower(),
            full_name=data['full_name'],
            password_hash=hashed_password,
            created_at=datetime.datetime.utcnow()
        )

        if not user:
            logger.error("User creation failed for email: %s", data['email'])
            return jsonify({'error': 'User registration failed'}), 500

        token = create_session_token(user.id)

        return jsonify({
            'message': 'User registered successfully',
            'token': token,
            'user': {
                'id': user.id,
                'email': user.email,
                'full_name': user.full_name
            }
        }), 201

    except Exception as e:
        logger.exception("Exception during user registration")
        return jsonify({'error': 'Internal server error'}), 500


def validate_login_data(data: Dict[str, Any]) -> Optional[str]:
    if 'email' not in data or not data['email']:
        return "Email is required"
    if 'password' not in data or not data['password']:
        return "Password is required"
    return None


@auth_bp.route('/login', methods=['POST'])
def login():
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Invalid JSON payload'}), 400

        validation_error = validate_login_data(data)
        if validation_error:
            return jsonify({'error': validation_error}), 400

        user = get_user_by_email(data['email'].lower())
        if not user:
            return jsonify({'error': 'Invalid email or password'}), 401

        if not check_password_hash(user.password_hash, data['password']):
            return jsonify({'error': 'Invalid email or password'}), 401

        token = create_session_token(user.id)

        return jsonify({
            'message': 'Login successful',
            'token': token,
            'user': {
                'id': user.id,
                'email': user.email,
                'full_name': user.full_name
            }
        }), 200

    except Exception as e:
        logger.exception("Exception during user login")
        return jsonify({'error': 'Internal server error'}), 500


@auth_bp.route('/logout', methods=['POST'])
@token_required
def logout():
    try:
        auth_header = request.headers.get('Authorization', None)
        token = auth_header.split(' ')[1] if auth_header else None
        if token:
            invalidate_session_token(token)
        return jsonify({'message': 'Logout successful'}), 200
    except Exception as e:
        logger.exception("Exception during logout")
        return jsonify({'error': 'Internal server error'}), 500


def validate_oauth_provider(provider: str) -> bool:
    return provider in current_app.config.get('OAUTH_PROVIDERS', {})


def verify_oauth_token(provider: str, token: str) -> Optional[Dict[str, Any]]:
    """
    Verify OAuth token with the provider's API and return user info if valid.
    """
    try:
        config = current_app.config['OAUTH_PROVIDERS'][provider]
        user_info_endpoint = config['user_info_endpoint']
        headers = {'Authorization': f'Bearer {token}'}
        response = requests.get(user_info_endpoint, headers=headers, timeout=5)
        if response.status_code != 200:
            logger.warning(f"OAuth token verification failed for provider {provider}: {response.text}")
            return None
        user_info = response.json()
        return user_info
    except Exception as e:
        logger.error(f"Exception during OAuth token verification for {provider}: {e}")
        return None


@auth_bp.route('/social-login/<provider>', methods=['POST'])
def social_login(provider: str):
    try:
        if not validate_oauth_provider(provider):
            return jsonify({'error': 'Unsupported OAuth provider'}), 400

        data = request.get_json()
        if not data or 'access_token' not in data:
            return jsonify({'error': 'Missing access token'}), 400

        access_token = data['access_token']
        user_info = verify_oauth_token(provider, access_token)
        if not user_info:
            return jsonify({'error': 'Invalid or expired OAuth token'}), 401

        email = user_info.get('email')
        full_name = user_info.get('name') or user_info.get('full_name') or ''
        if not email:
            return jsonify({'error': 'OAuth provider did not return email'}), 400

        user = get_user_by_email(email.lower())
        if not user:
            # Create new user with no password (social login)
            user = create_user(
                email=email.lower(),
                full_name=full_name,
                password_hash=None,
                created_at=datetime.datetime.utcnow(),
                social_provider=provider
            )
            if not user:
                logger.error(f"Failed to create user from social login for email: {email}")
                return jsonify({'error': 'User creation failed'}), 500

        token = create_session_token(user.id)

        return jsonify({
            'message': 'Social login successful',
            'token': token,
            'user': {
                'id': user.id,
                'email': user.email,
                'full_name': user.full_name
            }
        }), 200

    except Exception as e:
        logger.exception("Exception during social login")
        return jsonify({'error': 'Internal server error'}), 500


@auth_bp.route('/refresh-token', methods=['POST'])
def refresh_token():
    try:
        data = request.get_json()
        if not data or 'refresh_token' not in data:
            return jsonify({'error': 'Missing refresh token'}), 400

        refresh_token = data['refresh_token']
        payload = verify_session_token(refresh_token, refresh=True)
        if not payload:
            return jsonify({'error': 'Invalid or expired refresh token'}), 401

        user_id = payload.get('sub')
        user = get_user_by_id(user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 401

        new_token = create_session_token(user_id)

        return jsonify({
            'message': 'Token refreshed successfully',
            'token': new_token
        }), 200

    except jwt.ExpiredSignatureError:
        return jsonify({'error': 'Refresh token expired'}), 401
    except jwt.InvalidTokenError:
        return jsonify({'error': 'Invalid refresh token'}), 401
    except Exception as e:
        logger.exception("Exception during token refresh")
        return jsonify({'error': 'Internal server error'}), 500


@auth_bp.route('/me', methods=['GET'])
@token_required
def get_current_user():
    user = g.current_user
    return jsonify({
        'id': user.id,
        'email': user.email,
        'full_name': user.full_name,
        'created_at': user.created_at.isoformat()
    }), 200