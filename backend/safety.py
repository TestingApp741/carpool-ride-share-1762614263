import logging
from typing import List, Optional, Dict, Any
from flask import Blueprint, request, jsonify, current_app, abort
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.auth import requires_auth, get_current_user
from backend.database import get_db_session, EmergencyContact, Ride, User
from backend.rides import get_ride_by_id, verify_ride_participation
from backend.notifications import NotificationService, NotificationFailure
from backend.gps import GPSService

logger = logging.getLogger(__name__)

safety_bp = Blueprint('safety', __name__, url_prefix='/safety')


class EmergencyContactManager:
    def __init__(self, db_session: Session):
        self.db = db_session

    def get_contacts_for_user(self, user_id: int) -> List[EmergencyContact]:
        try:
            contacts = self.db.query(EmergencyContact).filter_by(user_id=user_id).all()
            return contacts
        except SQLAlchemyError as e:
            logger.error(f"DB error fetching emergency contacts for user {user_id}: {e}")
            raise

    def add_contact(self, user_id: int, name: str, phone: str, relationship: Optional[str]) -> EmergencyContact:
        try:
            contact = EmergencyContact(user_id=user_id, name=name, phone=phone, relationship=relationship)
            self.db.add(contact)
            self.db.commit()
            self.db.refresh(contact)
            logger.info(f"Added emergency contact {contact.id} for user {user_id}")
            return contact
        except SQLAlchemyError as e:
            self.db.rollback()
            logger.error(f"DB error adding emergency contact for user {user_id}: {e}")
            raise

    def update_contact(self, contact_id: int, user_id: int, updates: Dict[str, Any]) -> EmergencyContact:
        try:
            contact = self.db.query(EmergencyContact).filter_by(id=contact_id, user_id=user_id).one_or_none()
            if not contact:
                logger.warning(f"Emergency contact {contact_id} not found for user {user_id}")
                abort(404, description="Emergency contact not found")
            for key, value in updates.items():
                if hasattr(contact, key):
                    setattr(contact, key, value)
            self.db.commit()
            self.db.refresh(contact)
            logger.info(f"Updated emergency contact {contact_id} for user {user_id}")
            return contact
        except SQLAlchemyError as e:
            self.db.rollback()
            logger.error(f"DB error updating emergency contact {contact_id} for user {user_id}: {e}")
            raise

    def delete_contact(self, contact_id: int, user_id: int) -> None:
        try:
            contact = self.db.query(EmergencyContact).filter_by(id=contact_id, user_id=user_id).one_or_none()
            if not contact:
                logger.warning(f"Emergency contact {contact_id} not found for user {user_id}")
                abort(404, description="Emergency contact not found")
            self.db.delete(contact)
            self.db.commit()
            logger.info(f"Deleted emergency contact {contact_id} for user {user_id}")
        except SQLAlchemyError as e:
            self.db.rollback()
            logger.error(f"DB error deleting emergency contact {contact_id} for user {user_id}: {e}")
            raise


class SOSAlertService:
    def __init__(self, notification_service: NotificationService, gps_service: GPSService):
        self.notifications = notification_service
        self.gps = gps_service

    def trigger_sos(self, user: User, ride: Optional[Ride]) -> None:
        try:
            # Fetch user's emergency contacts
            contacts = user.emergency_contacts
            if not contacts:
                logger.warning(f"User {user.id} has no emergency contacts to notify for SOS")
                raise ValueError("No emergency contacts registered")

            # Get live location if ride is active
            location_data = None
            if ride and ride.is_active:
                location_data = self.gps.get_live_location(user.id, ride.id)
                logger.debug(f"Retrieved live location for user {user.id} on ride {ride.id}: {location_data}")

            # Compose SOS alert message
            message = self._compose_sos_message(user, ride, location_data)

            # Dispatch notifications asynchronously
            for contact in contacts:
                try:
                    self.notifications.send_sms(contact.phone, message)
                    self.notifications.send_push(contact.user_id, message)
                    logger.info(f"SOS alert sent to contact {contact.id} for user {user.id}")
                except NotificationFailure as nf:
                    logger.error(f"Failed to send SOS alert to contact {contact.id}: {nf}")
                    # Continue sending to other contacts despite failures

        except Exception as e:
            logger.error(f"Error triggering SOS alert for user {user.id}: {e}")
            raise

    def _compose_sos_message(self, user: User, ride: Optional[Ride], location: Optional[Dict[str, float]]) -> str:
        base_msg = f"Emergency Alert: {user.full_name} has triggered an SOS alert."
        if ride:
            base_msg += f" Ride ID: {ride.id}, from {ride.origin} to {ride.destination}."
        if location:
            base_msg += f" Current location: lat {location.get('latitude')}, lon {location.get('longitude')}."
        base_msg += " Please respond immediately."
        return base_msg


class RideVerificationService:
    def __init__(self, db_session: Session):
        self.db = db_session

    def verify_user_ride(self, user_id: int, ride_id: int) -> bool:
        try:
            ride = get_ride_by_id(self.db, ride_id)
            if not ride:
                logger.warning(f"Ride {ride_id} not found for verification")
                return False
            is_participant = verify_ride_participation(self.db, user_id, ride_id)
            logger.debug(f"User {user_id} participation in ride {ride_id}: {is_participant}")
            return is_participant
        except Exception as e:
            logger.error(f"Error verifying user {user_id} for ride {ride_id}: {e}")
            return False


# Dependency injection helpers
def get_emergency_contact_manager() -> EmergencyContactManager:
    db = get_db_session()
    return EmergencyContactManager(db)


def get_sos_alert_service() -> SOSAlertService:
    notification_service = current_app.config.get('notification_service')
    gps_service = current_app.config.get('gps_service')
    if not notification_service or not gps_service:
        logger.error("NotificationService or GPSService not configured in app context")
        raise RuntimeError("Required services not configured")
    return SOSAlertService(notification_service, gps_service)


def get_ride_verification_service() -> RideVerificationService:
    db = get_db_session()
    return RideVerificationService(db)


# Routes for Emergency Contacts Management

@safety_bp.route('/emergency_contacts', methods=['GET'])
@requires_auth
def list_emergency_contacts():
    user = get_current_user()
    manager = get_emergency_contact_manager()
    try:
        contacts = manager.get_contacts_for_user(user.id)
        contacts_data = [
            {
                'id': c.id,
                'name': c.name,
                'phone': c.phone,
                'relationship': c.relationship
            } for c in contacts
        ]
        return jsonify({'emergency_contacts': contacts_data}), 200
    except Exception as e:
        logger.error(f"Failed to list emergency contacts for user {user.id}: {e}")
        return jsonify({'error': 'Failed to retrieve emergency contacts'}), 500


@safety_bp.route('/emergency_contacts', methods=['POST'])
@requires_auth
def add_emergency_contact():
    user = get_current_user()
    data = request.get_json() or {}
    name = data.get('name')
    phone = data.get('phone')
    relationship = data.get('relationship')

    if not name or not phone:
        return jsonify({'error': 'Name and phone are required fields'}), 400

    manager = get_emergency_contact_manager()
    try:
        contact = manager.add_contact(user.id, name, phone, relationship)
        return jsonify({
            'id': contact.id,
            'name': contact.name,
            'phone': contact.phone,
            'relationship': contact.relationship
        }), 201
    except Exception as e:
        logger.error(f"Failed to add emergency contact for user {user.id}: {e}")
        return jsonify({'error': 'Failed to add emergency contact'}), 500


@safety_bp.route('/emergency_contacts/<int:contact_id>', methods=['PUT'])
@requires_auth
def update_emergency_contact(contact_id: int):
    user = get_current_user()
    data = request.get_json() or {}
    allowed_fields = {'name', 'phone', 'relationship'}
    updates = {k: v for k, v in data.items() if k in allowed_fields}

    if not updates:
        return jsonify({'error': 'No valid fields to update'}), 400

    manager = get_emergency_contact_manager()
    try:
        contact = manager.update_contact(contact_id, user.id, updates)
        return jsonify({
            'id': contact.id,
            'name': contact.name,
            'phone': contact.phone,
            'relationship': contact.relationship
        }), 200
    except Exception as e:
        logger.error(f"Failed to update emergency contact {contact_id} for user {user.id}: {e}")
        return jsonify({'error': 'Failed to update emergency contact'}), 500


@safety_bp.route('/emergency_contacts/<int:contact_id>', methods=['DELETE'])
@requires_auth
def delete_emergency_contact(contact_id: int):
    user = get_current_user()
    manager = get_emergency_contact_manager()
    try:
        manager.delete_contact(contact_id, user.id)
        return jsonify({'message': 'Emergency contact deleted'}), 200
    except Exception as e:
        logger.error(f"Failed to delete emergency contact {contact_id} for user {user.id}: {e}")
        return jsonify({'error': 'Failed to delete emergency contact'}), 500


# Route to trigger SOS alert

@safety_bp.route('/sos', methods=['POST'])
@requires_auth
def trigger_sos_alert():
    user = get_current_user()
    data = request.get_json() or {}
    ride_id = data.get('ride_id')

    ride = None
    if ride_id:
        db = get_db_session()
        ride = get_ride_by_id(db, ride_id)
        if not ride:
            return jsonify({'error': 'Ride not found'}), 404

        # Verify user is participant of the ride
        verification_service = get_ride_verification_service()
        if not verification_service.verify_user_ride(user.id, ride_id):
            return jsonify({'error': 'User not authorized for this ride'}), 403

    sos_service = get_sos_alert_service()
    try:
        sos_service.trigger_sos(user, ride)
        return jsonify({'message': 'SOS alert triggered successfully'}), 200
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400
    except Exception as e:
        logger.error(f"Failed to trigger SOS alert for user {user.id}: {e}")
        return jsonify({'error': 'Failed to trigger SOS alert'}), 500


# Route to verify ride participation (optional utility endpoint)

@safety_bp.route('/verify_ride/<int:ride_id>', methods=['GET'])
@requires_auth
def verify_ride_participation_route(ride_id: int):
    user = get_current_user()
    verification_service = get_ride_verification_service()
    try:
        is_verified = verification_service.verify_user_ride(user.id, ride_id)
        return jsonify({'ride_id': ride_id, 'verified': is_verified}), 200
    except Exception as e:
        logger.error(f"Error verifying ride participation for user {user.id} ride {ride_id}: {e}")
        return jsonify({'error': 'Failed to verify ride participation'}), 500