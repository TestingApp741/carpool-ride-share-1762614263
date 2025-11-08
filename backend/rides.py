import logging
from datetime import datetime, timedelta
from typing import List, Optional, Dict, Any
from uuid import UUID, uuid4

from flask import Blueprint, request, jsonify, current_app
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.auth import get_current_user, requires_auth
from backend.database import get_db_session
from backend.notifications import NotificationService
from backend.scheduling import SchedulerService
from backend.models import Ride, User, RideJoinRequest, RideVerification, RideStatus
from backend.matching import MatchingAlgorithm, MatchingAlgorithmFactory

rides_bp = Blueprint('rides', __name__, url_prefix='/rides')

logger = logging.getLogger(__name__)

# Repository Pattern for Ride data access abstraction
class RideRepository:
    def __init__(self, db_session: Session):
        self.db = db_session

    def create_ride(self, ride_data: Dict[str, Any]) -> Ride:
        ride = Ride(**ride_data)
        self.db.add(ride)
        self.db.commit()
        self.db.refresh(ride)
        return ride

    def get_ride_by_id(self, ride_id: UUID) -> Optional[Ride]:
        return self.db.query(Ride).filter(Ride.id == ride_id).first()

    def search_rides(self, origin: str, destination: str, date: datetime, filters: Dict[str, Any]) -> List[Ride]:
        query = self.db.query(Ride).filter(
            Ride.origin.ilike(f"%{origin}%"),
            Ride.destination.ilike(f"%{destination}%"),
            Ride.departure_time.between(date.replace(hour=0, minute=0, second=0),
                                        date.replace(hour=23, minute=59, second=59)),
            Ride.status == RideStatus.OPEN
        )
        # Apply additional filters such as max price, vehicle type, etc.
        if 'max_price' in filters:
            query = query.filter(Ride.price <= filters['max_price'])
        if 'vehicle_type' in filters:
            query = query.filter(Ride.vehicle_type == filters['vehicle_type'])
        if 'seats_available' in filters:
            query = query.filter(Ride.seats_available >= filters['seats_available'])
        return query.order_by(Ride.departure_time.asc()).all()

    def join_ride(self, ride: Ride, user: User) -> RideJoinRequest:
        # Check if user already joined or ride is full
        if ride.seats_available <= 0:
            raise ValueError("No seats available")
        existing_request = self.db.query(RideJoinRequest).filter(
            RideJoinRequest.ride_id == ride.id,
            RideJoinRequest.user_id == user.id,
            RideJoinRequest.status.in_([RideJoinRequest.Status.PENDING, RideJoinRequest.Status.APPROVED])
        ).first()
        if existing_request:
            raise ValueError("User already requested to join this ride")
        join_request = RideJoinRequest(
            id=uuid4(),
            ride_id=ride.id,
            user_id=user.id,
            status=RideJoinRequest.Status.PENDING,
            requested_at=datetime.utcnow()
        )
        self.db.add(join_request)
        self.db.commit()
        self.db.refresh(join_request)
        return join_request

    def update_ride_status(self, ride: Ride, status: RideStatus) -> None:
        ride.status = status
        self.db.commit()

    def verify_ride(self, ride_verification: RideVerification) -> None:
        self.db.add(ride_verification)
        self.db.commit()

# Facade Pattern for Ride operations
class RideService:
    def __init__(self, db_session: Session, notification_service: NotificationService, scheduler_service: SchedulerService):
        self.db = db_session
        self.repo = RideRepository(db_session)
        self.notifications = notification_service
        self.scheduler = scheduler_service
        self.matching_algorithm = MatchingAlgorithmFactory.get_algorithm('default')

    def create_ride(self, user: User, ride_data: Dict[str, Any]) -> Ride:
        ride_data['driver_id'] = user.id
        ride_data['status'] = RideStatus.OPEN
        ride_data['id'] = uuid4()
        ride_data['created_at'] = datetime.utcnow()
        ride = self.repo.create_ride(ride_data)
        logger.info(f"Ride created with ID {ride.id} by user {user.id}")
        # Schedule reminders for driver and passengers
        self.scheduler.schedule_ride_reminders(ride)
        return ride

    def search_rides(self, origin: str, destination: str, date: datetime, filters: Dict[str, Any]) -> List[Ride]:
        rides = self.repo.search_rides(origin, destination, date, filters)
        logger.debug(f"Found {len(rides)} rides matching search criteria")
        return rides

    def join_ride(self, user: User, ride_id: UUID) -> RideJoinRequest:
        ride = self.repo.get_ride_by_id(ride_id)
        if not ride:
            logger.warning(f"Ride {ride_id} not found for join request by user {user.id}")
            raise ValueError("Ride not found")
        if ride.driver_id == user.id:
            raise ValueError("Driver cannot join their own ride as passenger")
        join_request = self.repo.join_ride(ride, user)
        logger.info(f"User {user.id} requested to join ride {ride.id}")
        # Notify driver of join request
        self.notifications.notify_user(ride.driver_id, f"New join request from {user.name} for your ride.")
        return join_request

    def approve_join_request(self, driver: User, join_request_id: UUID) -> None:
        join_request = self.db.query(RideJoinRequest).filter(RideJoinRequest.id == join_request_id).first()
        if not join_request:
            raise ValueError("Join request not found")
        ride = self.repo.get_ride_by_id(join_request.ride_id)
        if ride.driver_id != driver.id:
            raise PermissionError("Only the driver can approve join requests")
        if join_request.status != RideJoinRequest.Status.PENDING:
            raise ValueError("Join request is not pending")
        if ride.seats_available <= 0:
            raise ValueError("No seats available to approve join request")
        join_request.status = RideJoinRequest.Status.APPROVED
        ride.seats_available -= 1
        self.db.commit()
        logger.info(f"Join request {join_request_id} approved by driver {driver.id}")
        # Notify passenger of approval
        self.notifications.notify_user(join_request.user_id, f"Your request to join ride {ride.id} has been approved.")
        # Schedule reminders for new passenger
        self.scheduler.schedule_ride_reminders(ride)

    def reject_join_request(self, driver: User, join_request_id: UUID) -> None:
        join_request = self.db.query(RideJoinRequest).filter(RideJoinRequest.id == join_request_id).first()
        if not join_request:
            raise ValueError("Join request not found")
        ride = self.repo.get_ride_by_id(join_request.ride_id)
        if ride.driver_id != driver.id:
            raise PermissionError("Only the driver can reject join requests")
        if join_request.status != RideJoinRequest.Status.PENDING:
            raise ValueError("Join request is not pending")
        join_request.status = RideJoinRequest.Status.REJECTED
        self.db.commit()
        logger.info(f"Join request {join_request_id} rejected by driver {driver.id}")
        # Notify passenger of rejection
        self.notifications.notify_user(join_request.user_id, f"Your request to join ride {ride.id} has been rejected.")

    def run_real_time_matching(self, user: User, preferences: Dict[str, Any]) -> List[Ride]:
        # Use Strategy Pattern to select matching algorithm
        matches = self.matching_algorithm.match(user, preferences, self.db)
        logger.debug(f"Real-time matching found {len(matches)} rides for user {user.id}")
        return matches

    def verify_ride(self, user: User, ride_id: UUID, verification_data: Dict[str, Any]) -> None:
        ride = self.repo.get_ride_by_id(ride_id)
        if not ride:
            raise ValueError("Ride not found")
        if ride.driver_id != user.id:
            raise PermissionError("Only the driver can verify the ride")
        verification = RideVerification(
            id=uuid4(),
            ride_id=ride.id,
            verified_at=datetime.utcnow(),
            verifier_id=user.id,
            verification_data=verification_data
        )
        self.repo.verify_ride(verification)
        logger.info(f"Ride {ride.id} verified by driver {user.id}")

# Observer Pattern: Event-driven notifications and reminders handled by NotificationService and SchedulerService

@rides_bp.route('/create', methods=['POST'])
@requires_auth
def create_ride():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    ride_data = request.json
    if not ride_data:
        return jsonify({"error": "Missing ride data"}), 400
    try:
        with get_db_session() as db:
            ride_service = RideService(db, NotificationService(), SchedulerService())
            ride = ride_service.create_ride(user, ride_data)
            return jsonify({"ride_id": str(ride.id)}), 201
    except (ValueError, SQLAlchemyError) as e:
        logger.error(f"Error creating ride: {e}")
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.exception("Unexpected error during ride creation")
        return jsonify({"error": "Internal server error"}), 500

@rides_bp.route('/search', methods=['GET'])
@requires_auth
def search_rides():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    origin = request.args.get('origin')
    destination = request.args.get('destination')
    date_str = request.args.get('date')
    if not origin or not destination or not date_str:
        return jsonify({"error": "Missing required search parameters"}), 400
    try:
        date = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "Invalid date format, expected YYYY-MM-DD"}), 400
    filters = {
        'max_price': request.args.get('max_price', type=float),
        'vehicle_type': request.args.get('vehicle_type'),
        'seats_available': request.args.get('seats_available', type=int)
    }
    # Remove None filters
    filters = {k: v for k, v in filters.items() if v is not None}
    try:
        with get_db_session() as db:
            ride_service = RideService(db, NotificationService(), SchedulerService())
            rides = ride_service.search_rides(origin, destination, date, filters)
            rides_data = [ride.to_dict() for ride in rides]
            return jsonify({"rides": rides_data}), 200
    except Exception as e:
        logger.exception("Error searching rides")
        return jsonify({"error": "Internal server error"}), 500

@rides_bp.route('/join/<ride_id>', methods=['POST'])
@requires_auth
def join_ride(ride_id: str):
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    try:
        ride_uuid = UUID(ride_id)
    except ValueError:
        return jsonify({"error": "Invalid ride ID"}), 400
    try:
        with get_db_session() as db:
            ride_service = RideService(db, NotificationService(), SchedulerService())
            join_request = ride_service.join_ride(user, ride_uuid)
            return jsonify({"join_request_id": str(join_request.id)}), 201
    except (ValueError, SQLAlchemyError) as e:
        logger.error(f"Error joining ride: {e}")
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.exception("Unexpected error during join ride")
        return jsonify({"error": "Internal server error"}), 500

@rides_bp.route('/join/approve/<join_request_id>', methods=['POST'])
@requires_auth
def approve_join_request(join_request_id: str):
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    try:
        join_request_uuid = UUID(join_request_id)
    except ValueError:
        return jsonify({"error": "Invalid join request ID"}), 400
    try:
        with get_db_session() as db:
            ride_service = RideService(db, NotificationService(), SchedulerService())
            ride_service.approve_join_request(user, join_request_uuid)
            return jsonify({"message": "Join request approved"}), 200
    except (ValueError, PermissionError, SQLAlchemyError) as e:
        logger.error(f"Error approving join request: {e}")
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.exception("Unexpected error during approve join request")
        return jsonify({"error": "Internal server error"}), 500

@rides_bp.route('/join/reject/<join_request_id>', methods=['POST'])
@requires_auth
def reject_join_request(join_request_id: str):
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    try:
        join_request_uuid = UUID(join_request_id)
    except ValueError:
        return jsonify({"error": "Invalid join request ID"}), 400
    try:
        with get_db_session() as db:
            ride_service = RideService(db, NotificationService(), SchedulerService())
            ride_service.reject_join_request(user, join_request_uuid)
            return jsonify({"message": "Join request rejected"}), 200
    except (ValueError, PermissionError, SQLAlchemyError) as e:
        logger.error(f"Error rejecting join request: {e}")
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.exception("Unexpected error during reject join request")
        return jsonify({"error": "Internal server error"}), 500

@rides_bp.route('/match', methods=['POST'])
@requires_auth
def real_time_match():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    preferences = request.json or {}
    try:
        with get_db_session() as db:
            ride_service = RideService(db, NotificationService(), SchedulerService())
            matches = ride_service.run_real_time_matching(user, preferences)
            matches_data = [ride.to_dict() for ride in matches]
            return jsonify({"matches": matches_data}), 200
    except Exception as e:
        logger.exception("Error during real-time matching")
        return jsonify({"error": "Internal server error"}), 500

@rides_bp.route('/verify/<ride_id>', methods=['POST'])
@requires_auth
def verify_ride(ride_id: str):
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    verification_data = request.json
    if not verification_data:
        return jsonify({"error": "Missing verification data"}), 400
    try:
        ride_uuid = UUID(ride_id)
    except ValueError:
        return jsonify({"error": "Invalid ride ID"}), 400
    try:
        with get_db_session() as db:
            ride_service = RideService(db, NotificationService(), SchedulerService())
            ride_service.verify_ride(user, ride_uuid, verification_data)
            return jsonify({"message": "Ride verified successfully"}), 200
    except (ValueError, PermissionError, SQLAlchemyError) as e:
        logger.error(f"Error verifying ride: {e}")
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.exception("Unexpected error during ride verification")
        return jsonify({"error": "Internal server error"}), 500

# Helper method to convert Ride model to dict for JSON serialization
def ride_to_dict(ride: Ride) -> Dict[str, Any]:
    return {
        "id": str(ride.id),
        "driver_id": str(ride.driver_id),
        "origin": ride.origin,
        "destination": ride.destination,
        "departure_time": ride.departure_time.isoformat(),
        "seats_available": ride.seats_available,
        "price": ride.price,
        "vehicle_type": ride.vehicle_type,
        "status": ride.status.value,
        "created_at": ride.created_at.isoformat() if ride.created_at else None,
    }

# Monkey patch Ride model to include to_dict method for convenience
Ride.to_dict = ride_to_dict

# Register blueprint in app.py or main application factory as:
# app.register_blueprint(rides_bp)