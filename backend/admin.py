import logging
from flask import Blueprint, request, jsonify, current_app, abort
from sqlalchemy.exc import SQLAlchemyError
from backend.auth import requires_auth, get_current_user
from backend.database import get_db_session
from backend.rides import (
    get_all_rides,
    get_ride_by_id,
    update_ride_status,
    get_ride_reports,
)
from backend.messaging import send_notification_to_user
from backend.payments import (
    get_all_payment_disputes,
    resolve_payment_dispute,
    get_transaction_history_for_user,
)
from backend.gps import get_live_tracking_data_for_ride
from backend.safety import (
    get_all_safety_reports,
    resolve_safety_report,
    get_emergency_contacts_for_user,
)
from backend.auth import is_admin_user
from datetime import datetime

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

logger = logging.getLogger(__name__)


def admin_required(f):
    """Decorator to ensure the current user is an admin."""

    @requires_auth
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user or not is_admin_user(user):
            abort(403, description="Admin privileges required")
        return f(*args, **kwargs)

    wrapper.__name__ = f.__name__
    return wrapper


@admin_bp.route("/users", methods=["GET"])
@admin_required
def list_users():
    """List all users with basic info and status."""
    session = get_db_session()
    try:
        users = session.execute(
            "SELECT id, username, email, is_active, created_at FROM users ORDER BY created_at DESC"
        ).fetchall()
        users_list = [
            {
                "id": u.id,
                "username": u.username,
                "email": u.email,
                "is_active": u.is_active,
                "created_at": u.created_at.isoformat(),
            }
            for u in users
        ]
        return jsonify({"users": users_list}), 200
    except SQLAlchemyError as e:
        logger.error(f"Error fetching users: {e}")
        abort(500, description="Failed to fetch users")


@admin_bp.route("/users/<int:user_id>", methods=["GET"])
@admin_required
def get_user_detail(user_id: int):
    """Get detailed info about a specific user."""
    session = get_db_session()
    try:
        user = session.execute(
            "SELECT id, username, email, is_active, created_at, last_login FROM users WHERE id = :uid",
            {"uid": user_id},
        ).fetchone()
        if not user:
            abort(404, description="User not found")
        emergency_contacts = get_emergency_contacts_for_user(user_id)
        user_data = {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "is_active": user.is_active,
            "created_at": user.created_at.isoformat(),
            "last_login": user.last_login.isoformat() if user.last_login else None,
            "emergency_contacts": emergency_contacts,
        }
        return jsonify(user_data), 200
    except SQLAlchemyError as e:
        logger.error(f"Error fetching user detail: {e}")
        abort(500, description="Failed to fetch user details")


@admin_bp.route("/rides", methods=["GET"])
@admin_required
def list_rides():
    """List rides with optional filters and pagination."""
    session = get_db_session()
    try:
        # Optional filters
        status = request.args.get("status")
        user_id = request.args.get("user_id", type=int)
        page = request.args.get("page", default=1, type=int)
        per_page = request.args.get("per_page", default=20, type=int)

        query = "SELECT id, driver_id, origin, destination, departure_time, status FROM rides"
        filters = []
        params = {}

        if status:
            filters.append("status = :status")
            params["status"] = status
        if user_id:
            filters.append("(driver_id = :user_id OR id IN (SELECT ride_id FROM ride_passengers WHERE user_id = :user_id))")
            params["user_id"] = user_id

        if filters:
            query += " WHERE " + " AND ".join(filters)

        query += " ORDER BY departure_time DESC LIMIT :limit OFFSET :offset"
        params["limit"] = per_page
        params["offset"] = (page - 1) * per_page

        rides = session.execute(query, params).fetchall()
        rides_list = [
            {
                "id": r.id,
                "driver_id": r.driver_id,
                "origin": r.origin,
                "destination": r.destination,
                "departure_time": r.departure_time.isoformat(),
                "status": r.status,
            }
            for r in rides
        ]
        return jsonify({"rides": rides_list, "page": page, "per_page": per_page}), 200
    except SQLAlchemyError as e:
        logger.error(f"Error fetching rides: {e}")
        abort(500, description="Failed to fetch rides")


@admin_bp.route("/rides/<int:ride_id>", methods=["GET"])
@admin_required
def get_ride_detail(ride_id: int):
    """Get detailed info about a specific ride including reports and live tracking."""
    session = get_db_session()
    try:
        ride = get_ride_by_id(ride_id)
        if not ride:
            abort(404, description="Ride not found")

        reports = get_ride_reports(ride_id)
        live_tracking = get_live_tracking_data_for_ride(ride_id)

        ride_data = {
            "id": ride.id,
            "driver_id": ride.driver_id,
            "origin": ride.origin,
            "destination": ride.destination,
            "departure_time": ride.departure_time.isoformat(),
            "status": ride.status,
            "reports": [r.to_dict() for r in reports],
            "live_tracking": live_tracking,
        }
        return jsonify(ride_data), 200
    except Exception as e:
        logger.error(f"Error fetching ride detail: {e}")
        abort(500, description="Failed to fetch ride details")


@admin_bp.route("/rides/<int:ride_id>/status", methods=["PUT"])
@admin_required
def update_ride_status_endpoint(ride_id: int):
    """Update the status of a ride."""
    session = get_db_session()
    try:
        data = request.get_json()
        if not data or "status" not in data:
            abort(400, description="Missing 'status' in request body")
        new_status = data["status"]
        valid_statuses = {"scheduled", "ongoing", "completed", "cancelled"}
        if new_status not in valid_statuses:
            abort(400, description=f"Invalid status '{new_status}'. Valid statuses: {valid_statuses}")

        ride = get_ride_by_id(ride_id)
        if not ride:
            abort(404, description="Ride not found")

        update_ride_status(ride_id, new_status)
        send_notification_to_user(
            ride.driver_id,
            f"Your ride #{ride_id} status has been updated to '{new_status}'.",
        )
        return jsonify({"message": "Ride status updated"}), 200
    except SQLAlchemyError as e:
        logger.error(f"Error updating ride status: {e}")
        abort(500, description="Failed to update ride status")


@admin_bp.route("/reports/safety", methods=["GET"])
@admin_required
def list_safety_reports():
    """List all safety reports with pagination."""
    try:
        page = request.args.get("page", default=1, type=int)
        per_page = request.args.get("per_page", default=20, type=int)
        reports, total = get_all_safety_reports(page=page, per_page=per_page)
        reports_list = [r.to_dict() for r in reports]
        return jsonify({"reports": reports_list, "total": total, "page": page, "per_page": per_page}), 200
    except Exception as e:
        logger.error(f"Error fetching safety reports: {e}")
        abort(500, description="Failed to fetch safety reports")


@admin_bp.route("/reports/safety/<int:report_id>/resolve", methods=["POST"])
@admin_required
def resolve_safety_report_endpoint(report_id: int):
    """Resolve a safety report."""
    try:
        data = request.get_json() or {}
        resolution_notes = data.get("resolution_notes", "")
        resolved_by = get_current_user().id
        resolved_at = datetime.utcnow()

        success = resolve_safety_report(report_id, resolved_by, resolved_at, resolution_notes)
        if not success:
            abort(404, description="Safety report not found or already resolved")

        return jsonify({"message": "Safety report resolved"}), 200
    except Exception as e:
        logger.error(f"Error resolving safety report: {e}")
        abort(500, description="Failed to resolve safety report")


@admin_bp.route("/disputes/payments", methods=["GET"])
@admin_required
def list_payment_disputes():
    """List all payment disputes with pagination."""
    try:
        page = request.args.get("page", default=1, type=int)
        per_page = request.args.get("per_page", default=20, type=int)
        disputes, total = get_all_payment_disputes(page=page, per_page=per_page)
        disputes_list = [d.to_dict() for d in disputes]
        return jsonify({"disputes": disputes_list, "total": total, "page": page, "per_page": per_page}), 200
    except Exception as e:
        logger.error(f"Error fetching payment disputes: {e}")
        abort(500, description="Failed to fetch payment disputes")


@admin_bp.route("/disputes/payments/<int:dispute_id>/resolve", methods=["POST"])
@admin_required
def resolve_payment_dispute_endpoint(dispute_id: int):
    """Resolve a payment dispute."""
    try:
        data = request.get_json() or {}
        resolution_notes = data.get("resolution_notes", "")
        resolved_by = get_current_user().id
        resolved_at = datetime.utcnow()

        success = resolve_payment_dispute(dispute_id, resolved_by, resolved_at, resolution_notes)
        if not success:
            abort(404, description="Payment dispute not found or already resolved")

        return jsonify({"message": "Payment dispute resolved"}), 200
    except Exception as e:
        logger.error(f"Error resolving payment dispute: {e}")
        abort(500, description="Failed to resolve payment dispute")


@admin_bp.route("/feedback", methods=["GET"])
@admin_required
def list_feedback():
    """List user feedback entries with pagination and optional filters."""
    session = get_db_session()
    try:
        page = request.args.get("page", default=1, type=int)
        per_page = request.args.get("per_page", default=20, type=int)
        user_id = request.args.get("user_id", type=int)
        status = request.args.get("status")

        query = "SELECT id, user_id, feedback_text, created_at, status FROM feedback"
        filters = []
        params = {}

        if user_id:
            filters.append("user_id = :user_id")
            params["user_id"] = user_id
        if status:
            filters.append("status = :status")
            params["status"] = status

        if filters:
            query += " WHERE " + " AND ".join(filters)

        query += " ORDER BY created_at DESC LIMIT :limit OFFSET :offset"
        params["limit"] = per_page
        params["offset"] = (page - 1) * per_page

        feedbacks = session.execute(query, params).fetchall()
        feedback_list = [
            {
                "id": f.id,
                "user_id": f.user_id,
                "feedback_text": f.feedback_text,
                "created_at": f.created_at.isoformat(),
                "status": f.status,
            }
            for f in feedbacks
        ]
        return jsonify({"feedback": feedback_list, "page": page, "per_page": per_page}), 200
    except SQLAlchemyError as e:
        logger.error(f"Error fetching feedback: {e}")
        abort(500, description="Failed to fetch feedback")


@admin_bp.route("/feedback/<int:feedback_id>/status", methods=["PUT"])
@admin_required
def update_feedback_status(feedback_id: int):
    """Update the status of a feedback entry."""
    session = get_db_session()
    try:
        data = request.get_json()
        if not data or "status" not in data:
            abort(400, description="Missing 'status' in request body")
        new_status = data["status"]
        valid_statuses = {"new", "in_progress", "resolved", "dismissed"}
        if new_status not in valid_statuses:
            abort(400, description=f"Invalid status '{new_status}'. Valid statuses: {valid_statuses}")

        result = session.execute(
            "UPDATE feedback SET status = :status WHERE id = :fid",
            {"status": new_status, "fid": feedback_id},
        )
        if result.rowcount == 0:
            abort(404, description="Feedback not found")
        session.commit()
        return jsonify({"message": "Feedback status updated"}), 200
    except SQLAlchemyError as e:
        session.rollback()
        logger.error(f"Error updating feedback status: {e}")
        abort(500, description="Failed to update feedback status")


@admin_bp.route("/analytics/summary", methods=["GET"])
@admin_required
def get_analytics_summary():
    """Provide aggregated analytics data for the admin dashboard."""
    session = get_db_session()
    try:
        # Example aggregated data queries
        total_users = session.execute("SELECT COUNT(*) FROM users").scalar()
        active_rides = session.execute("SELECT COUNT(*) FROM rides WHERE status = 'ongoing'").scalar()
        total_reports = session.execute("SELECT COUNT(*) FROM reports").scalar()
        unresolved_reports = session.execute("SELECT COUNT(*) FROM reports WHERE resolved = false").scalar()
        total_payment_disputes = session.execute("SELECT COUNT(*) FROM payment_disputes").scalar()
        unresolved_payment_disputes = session.execute(
            "SELECT COUNT(*) FROM payment_disputes WHERE resolved = false"
        ).scalar()

        summary = {
            "total_users": total_users,
            "active_rides": active_rides,
            "total_reports": total_reports,
            "unresolved_reports": unresolved_reports,
            "total_payment_disputes": total_payment_disputes,
            "unresolved_payment_disputes": unresolved_payment_disputes,
        }
        return jsonify(summary), 200
    except SQLAlchemyError as e:
        logger.error(f"Error fetching analytics summary: {e}")
        abort(500, description="Failed to fetch analytics summary")


@admin_bp.route("/audit/logs", methods=["GET"])
@admin_required
def get_audit_logs():
    """Retrieve audit logs with pagination and filtering."""
    session = get_db_session()
    try:
        page = request.args.get("page", default=1, type=int)
        per_page = request.args.get("per_page", default=50, type=int)
        user_id = request.args.get("user_id", type=int)
        action_type = request.args.get("action_type")

        query = "SELECT id, user_id, action_type, action_details, timestamp FROM audit_logs"
        filters = []
        params = {}

        if user_id:
            filters.append("user_id = :user_id")
            params["user_id"] = user_id
        if action_type:
            filters.append("action_type = :action_type")
            params["action_type"] = action_type

        if filters:
            query += " WHERE " + " AND ".join(filters)

        query += " ORDER BY timestamp DESC LIMIT :limit OFFSET :offset"
        params["limit"] = per_page
        params["offset"] = (page - 1) * per_page

        logs = session.execute(query, params).fetchall()
        logs_list = [
            {
                "id": log.id,
                "user_id": log.user_id,
                "action_type": log.action_type,
                "action_details": log.action_details,
                "timestamp": log.timestamp.isoformat(),
            }
            for log in logs
        ]
        return jsonify({"audit_logs": logs_list, "page": page, "per_page": per_page}), 200
    except SQLAlchemyError as e:
        logger.error(f"Error fetching audit logs: {e}")
        abort(500, description="Failed to fetch audit logs")


# Register blueprint in app.py as:
# app.register_blueprint(admin_bp)