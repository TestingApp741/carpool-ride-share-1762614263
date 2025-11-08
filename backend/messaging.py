import logging
from datetime import datetime
from typing import List, Optional

from flask import Blueprint, request, jsonify, current_app
from flask_socketio import SocketIO, emit, join_room, leave_room

from backend.auth import get_current_user, requires_auth
from backend.database import get_db_session
from backend.notifications import NotificationService
from backend.rides import RideService
from backend.session import SessionService

logger = logging.getLogger(__name__)

messaging_bp = Blueprint('messaging', __name__, url_prefix='/api/messaging')

# SocketIO instance will be initialized in app factory and injected here
socketio: Optional[SocketIO] = None


def init_socketio(sio: SocketIO):
    global socketio
    socketio = sio


class MessagingService:
    def __init__(self, db_session, notification_service: NotificationService, ride_service: RideService):
        self.db = db_session
        self.notification_service = notification_service
        self.ride_service = ride_service

    def persist_message(self, sender_id: int, receiver_id: int, ride_id: Optional[int], content: str) -> dict:
        """
        Persist a message to the database with sender, receiver, optional ride context, and content.
        Returns the message dict with metadata.
        """
        try:
            # Assuming Message is a SQLAlchemy model imported from backend.database.models
            from backend.database.models import Message

            message = Message(
                sender_id=sender_id,
                receiver_id=receiver_id,
                ride_id=ride_id,
                content=content,
                timestamp=datetime.utcnow(),
                read=False
            )
            self.db.add(message)
            self.db.commit()
            self.db.refresh(message)
            logger.debug(f"Persisted message {message.id} from {sender_id} to {receiver_id} ride {ride_id}")
            return {
                "id": message.id,
                "sender_id": message.sender_id,
                "receiver_id": message.receiver_id,
                "ride_id": message.ride_id,
                "content": message.content,
                "timestamp": message.timestamp.isoformat() + "Z",
                "read": message.read,
            }
        except Exception as e:
            self.db.rollback()
            logger.error(f"Failed to persist message from {sender_id} to {receiver_id}: {e}")
            raise

    def get_conversation(self, user_id: int, other_user_id: int, ride_id: Optional[int], limit: int = 50, offset: int = 0) -> List[dict]:
        """
        Retrieve messages between user_id and other_user_id optionally filtered by ride_id.
        Supports pagination via limit and offset.
        """
        try:
            from backend.database.models import Message

            query = self.db.query(Message).filter(
                ((Message.sender_id == user_id) & (Message.receiver_id == other_user_id)) |
                ((Message.sender_id == other_user_id) & (Message.receiver_id == user_id))
            )
            if ride_id is not None:
                query = query.filter(Message.ride_id == ride_id)

            messages = query.order_by(Message.timestamp.desc()).limit(limit).offset(offset).all()
            logger.debug(f"Fetched {len(messages)} messages between {user_id} and {other_user_id} ride {ride_id}")
            return [
                {
                    "id": m.id,
                    "sender_id": m.sender_id,
                    "receiver_id": m.receiver_id,
                    "ride_id": m.ride_id,
                    "content": m.content,
                    "timestamp": m.timestamp.isoformat() + "Z",
                    "read": m.read,
                }
                for m in reversed(messages)  # oldest first
            ]
        except Exception as e:
            logger.error(f"Failed to fetch conversation between {user_id} and {other_user_id}: {e}")
            raise

    def mark_messages_read(self, user_id: int, other_user_id: int, ride_id: Optional[int]) -> int:
        """
        Mark all messages sent to user_id from other_user_id (optionally filtered by ride_id) as read.
        Returns the count of messages updated.
        """
        try:
            from backend.database.models import Message

            query = self.db.query(Message).filter(
                Message.receiver_id == user_id,
                Message.sender_id == other_user_id,
                Message.read == False
            )
            if ride_id is not None:
                query = query.filter(Message.ride_id == ride_id)

            updated_count = query.update({"read": True}, synchronize_session=False)
            self.db.commit()
            logger.debug(f"Marked {updated_count} messages as read for user {user_id} from {other_user_id} ride {ride_id}")
            return updated_count
        except Exception as e:
            self.db.rollback()
            logger.error(f"Failed to mark messages as read for user {user_id} from {other_user_id}: {e}")
            raise


@messaging_bp.route('/send', methods=['POST'])
@requires_auth
def send_message():
    """
    Endpoint to send a message from the authenticated user to another user.
    JSON payload:
    {
        "receiver_id": int,
        "ride_id": Optional[int],
        "content": str
    }
    """
    user = get_current_user()
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json()
    if not data:
        return jsonify({"error": "Missing JSON payload"}), 400

    receiver_id = data.get("receiver_id")
    ride_id = data.get("ride_id")
    content = data.get("content")

    if not receiver_id or not isinstance(receiver_id, int):
        return jsonify({"error": "Invalid or missing receiver_id"}), 400
    if not content or not isinstance(content, str) or not content.strip():
        return jsonify({"error": "Message content cannot be empty"}), 400

    # Validate ride context if provided
    if ride_id is not None:
        if not isinstance(ride_id, int):
            return jsonify({"error": "Invalid ride_id"}), 400

    db_session = get_db_session()
    notification_service = current_app.extensions['notification_service']
    ride_service = current_app.extensions['ride_service']

    messaging_service = MessagingService(db_session, notification_service, ride_service)

    try:
        # Persist message
        message = messaging_service.persist_message(user.id, receiver_id, ride_id, content)

        # Emit real-time message event to receiver if connected
        if socketio:
            room = f"user_{receiver_id}"
            socketio.emit('new_message', message, room=room)
            logger.debug(f"Emitted new_message event to room {room}")

        # Send push notification asynchronously
        notification_service.send_push_notification(
            user_id=receiver_id,
            title=f"New message from {user.display_name or user.username}",
            body=content[:100],
            data={"type": "message", "sender_id": user.id, "ride_id": ride_id}
        )

        return jsonify({"message": message}), 201
    except Exception as e:
        logger.error(f"Error sending message from user {user.id} to {receiver_id}: {e}")
        return jsonify({"error": "Failed to send message"}), 500


@messaging_bp.route('/conversations/<int:other_user_id>', methods=['GET'])
@requires_auth
def get_conversation(other_user_id: int):
    """
    Retrieve conversation messages between authenticated user and other_user_id.
    Query params:
    - ride_id: Optional[int]
    - limit: int (default 50)
    - offset: int (default 0)
    """
    user = get_current_user()
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    ride_id = request.args.get('ride_id', type=int)
    limit = request.args.get('limit', default=50, type=int)
    offset = request.args.get('offset', default=0, type=int)

    db_session = get_db_session()
    notification_service = current_app.extensions['notification_service']
    ride_service = current_app.extensions['ride_service']

    messaging_service = MessagingService(db_session, notification_service, ride_service)

    try:
        messages = messaging_service.get_conversation(user.id, other_user_id, ride_id, limit, offset)
        return jsonify({"messages": messages}), 200
    except Exception as e:
        logger.error(f"Error retrieving conversation between {user.id} and {other_user_id}: {e}")
        return jsonify({"error": "Failed to retrieve messages"}), 500


@messaging_bp.route('/mark_read', methods=['POST'])
@requires_auth
def mark_read():
    """
    Mark messages as read from a specific sender optionally filtered by ride.
    JSON payload:
    {
        "sender_id": int,
        "ride_id": Optional[int]
    }
    """
    user = get_current_user()
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json()
    if not data:
        return jsonify({"error": "Missing JSON payload"}), 400

    sender_id = data.get("sender_id")
    ride_id = data.get("ride_id")

    if not sender_id or not isinstance(sender_id, int):
        return jsonify({"error": "Invalid or missing sender_id"}), 400
    if ride_id is not None and not isinstance(ride_id, int):
        return jsonify({"error": "Invalid ride_id"}), 400

    db_session = get_db_session()
    notification_service = current_app.extensions['notification_service']
    ride_service = current_app.extensions['ride_service']

    messaging_service = MessagingService(db_session, notification_service, ride_service)

    try:
        updated_count = messaging_service.mark_messages_read(user.id, sender_id, ride_id)
        return jsonify({"updated": updated_count}), 200
    except Exception as e:
        logger.error(f"Error marking messages read for user {user.id} from {sender_id}: {e}")
        return jsonify({"error": "Failed to mark messages as read"}), 500


# Real-time WebSocket event handlers

@socketio.on('connect')
@requires_auth
def on_connect():
    user = get_current_user()
    if not user:
        logger.warning("Unauthorized socket connection attempt")
        return False  # Reject connection

    room = f"user_{user.id}"
    join_room(room)
    logger.info(f"User {user.id} connected and joined room {room}")
    emit('connected', {'message': f'Connected as user {user.id}'})


@socketio.on('disconnect')
@requires_auth
def on_disconnect():
    user = get_current_user()
    if user:
        room = f"user_{user.id}"
        leave_room(room)
        logger.info(f"User {user.id} disconnected and left room {room}")


@socketio.on('send_message')
def handle_socket_send_message(data):
    """
    Handle sending message via WebSocket.
    Expected data:
    {
        "receiver_id": int,
        "ride_id": Optional[int],
        "content": str
    }
    """
    user = get_current_user()
    if not user:
        emit('error', {'error': 'Unauthorized'})
        return

    receiver_id = data.get("receiver_id")
    ride_id = data.get("ride_id")
    content = data.get("content")

    if not receiver_id or not isinstance(receiver_id, int):
        emit('error', {'error': 'Invalid or missing receiver_id'})
        return
    if not content or not isinstance(content, str) or not content.strip():
        emit('error', {'error': 'Message content cannot be empty'})
        return
    if ride_id is not None and not isinstance(ride_id, int):
        emit('error', {'error': 'Invalid ride_id'})
        return

    db_session = get_db_session()
    notification_service = current_app.extensions['notification_service']
    ride_service = current_app.extensions['ride_service']

    messaging_service = MessagingService(db_session, notification_service, ride_service)

    try:
        message = messaging_service.persist_message(user.id, receiver_id, ride_id, content)

        # Emit to receiver room
        room = f"user_{receiver_id}"
        socketio.emit('new_message', message, room=room)

        # Emit ack to sender
        emit('message_sent', message)

        # Send push notification asynchronously
        notification_service.send_push_notification(
            user_id=receiver_id,
            title=f"New message from {user.display_name or user.username}",
            body=content[:100],
            data={"type": "message", "sender_id": user.id, "ride_id": ride_id}
        )
    except Exception as e:
        logger.error(f"WebSocket send_message error from user {user.id} to {receiver_id}: {e}")
        emit('error', {'error': 'Failed to send message'})


# Register blueprint and socketio init function for app factory usage
def register_messaging(app, sio: SocketIO):
    init_socketio(sio)
    app.register_blueprint(messaging_bp)
    # Attach services to app extensions for DI
    # Assumes NotificationService and RideService are initialized elsewhere and injected here
    if not hasattr(app, 'extensions'):
        app.extensions = {}
    if 'notification_service' not in app.extensions:
        app.extensions['notification_service'] = NotificationService()
    if 'ride_service' not in app.extensions:
        app.extensions['ride_service'] = RideService(get_db_session(), app.extensions['notification_service'], None)  # SchedulerService not needed here

    logger.info("Messaging blueprint and SocketIO initialized and registered")