import logging
from datetime import datetime
from decimal import Decimal
from typing import List, Optional, Dict, Any

from flask import Blueprint, request, jsonify, current_app
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.auth import requires_auth, get_current_user
from backend.database import get_db_session, Transaction, User, Ride, PaymentMethod
from backend.notifications import notify_user_payment_status
from backend.rides import get_ride_by_id, calculate_cost_sharing

payments_bp = Blueprint('payments', __name__, url_prefix='/api/payments')

logger = logging.getLogger(__name__)


class PaymentGatewayInterface:
    """Abstract payment gateway interface."""

    def process_payment(self, user: User, amount: Decimal, payment_method: PaymentMethod, metadata: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError("Must implement process_payment method.")


class StripePaymentGateway(PaymentGatewayInterface):
    """Stripe payment gateway implementation."""

    def __init__(self, api_key: str):
        self.api_key = api_key
        # Initialize Stripe SDK here if needed

    def process_payment(self, user: User, amount: Decimal, payment_method: PaymentMethod, metadata: Dict[str, Any]) -> Dict[str, Any]:
        # Simulated payment processing logic
        # In production, integrate with Stripe SDK securely
        try:
            # Example: stripe.Charge.create(...)
            # Here we simulate success response
            transaction_id = f"stripe_txn_{datetime.utcnow().timestamp()}"
            logger.debug(f"Processed Stripe payment for user {user.id} amount {amount} with transaction id {transaction_id}")
            return {
                "success": True,
                "transaction_id": transaction_id,
                "message": "Payment processed successfully."
            }
        except Exception as e:
            logger.error(f"Stripe payment processing failed: {e}")
            return {
                "success": False,
                "error": str(e)
            }


class PaymentProcessor:
    """Facade for payment processing supporting multiple gateways."""

    def __init__(self, gateway: PaymentGatewayInterface):
        self.gateway = gateway

    def process(self, user: User, amount: Decimal, payment_method: PaymentMethod, metadata: Dict[str, Any]) -> Dict[str, Any]:
        return self.gateway.process_payment(user, amount, payment_method, metadata)


def validate_payment_request(data: Dict[str, Any]) -> Optional[str]:
    if 'ride_id' not in data:
        return "Missing 'ride_id' in request data."
    if 'payment_method_id' not in data:
        return "Missing 'payment_method_id' in request data."
    if 'amount' not in data:
        return "Missing 'amount' in request data."
    try:
        Decimal(str(data['amount']))
    except Exception:
        return "'amount' must be a valid decimal number."
    return None


@payments_bp.route('/process', methods=['POST'])
@requires_auth
def process_payment():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required."}), 401

    data = request.get_json()
    if not data:
        return jsonify({"error": "Invalid JSON payload."}), 400

    validation_error = validate_payment_request(data)
    if validation_error:
        return jsonify({"error": validation_error}), 400

    ride_id = data['ride_id']
    payment_method_id = data['payment_method_id']
    amount = Decimal(str(data['amount']))

    db: Session = get_db_session()
    try:
        ride: Optional[Ride] = get_ride_by_id(db, ride_id)
        if not ride:
            return jsonify({"error": "Ride not found."}), 404

        if user.id not in [p.id for p in ride.participants]:
            return jsonify({"error": "User is not a participant of the ride."}), 403

        payment_method: Optional[PaymentMethod] = db.query(PaymentMethod).filter_by(id=payment_method_id, user_id=user.id).one_or_none()
        if not payment_method:
            return jsonify({"error": "Payment method not found or unauthorized."}), 404

        # Calculate expected cost share to validate amount
        expected_shares = calculate_cost_sharing(ride)
        expected_amount = expected_shares.get(user.id)
        if expected_amount is None:
            return jsonify({"error": "Cost sharing information unavailable for user."}), 400

        if amount != expected_amount:
            return jsonify({"error": "Payment amount does not match expected cost share."}), 400

        # Initialize payment gateway (example with Stripe)
        stripe_api_key = current_app.config.get('STRIPE_API_KEY')
        if not stripe_api_key:
            logger.error("Stripe API key not configured.")
            return jsonify({"error": "Payment gateway configuration error."}), 500

        payment_gateway = StripePaymentGateway(api_key=stripe_api_key)
        processor = PaymentProcessor(payment_gateway)

        metadata = {
            "ride_id": ride_id,
            "user_id": user.id,
            "payment_method_id": payment_method_id,
            "timestamp": datetime.utcnow().isoformat()
        }

        result = processor.process(user, amount, payment_method, metadata)

        if not result.get("success"):
            logger.warning(f"Payment failed for user {user.id} on ride {ride_id}: {result.get('error')}")
            notify_user_payment_status(user.id, False, result.get("error", "Payment failed"))
            return jsonify({"error": "Payment processing failed.", "details": result.get("error")}), 502

        # Record transaction in DB
        transaction = Transaction(
            user_id=user.id,
            ride_id=ride_id,
            amount=amount,
            payment_method_id=payment_method_id,
            transaction_id=result.get("transaction_id"),
            status="completed",
            timestamp=datetime.utcnow()
        )
        db.add(transaction)
        db.commit()

        notify_user_payment_status(user.id, True, "Payment successful.")

        return jsonify({
            "message": "Payment processed successfully.",
            "transaction_id": transaction.transaction_id,
            "amount": str(amount),
            "ride_id": ride_id
        }), 200

    except SQLAlchemyError as e:
        db.rollback()
        logger.error(f"Database error during payment processing: {e}")
        return jsonify({"error": "Internal server error."}), 500
    except Exception as e:
        logger.exception(f"Unexpected error during payment processing: {e}")
        return jsonify({"error": "Internal server error."}), 500


@payments_bp.route('/history', methods=['GET'])
@requires_auth
def get_transaction_history():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required."}), 401

    db: Session = get_db_session()
    try:
        # Pagination parameters
        page = request.args.get('page', default=1, type=int)
        per_page = request.args.get('per_page', default=20, type=int)
        if per_page > 100:
            per_page = 100  # Limit max page size

        query = db.query(Transaction).filter(Transaction.user_id == user.id).order_by(Transaction.timestamp.desc())
        total = query.count()
        transactions: List[Transaction] = query.offset((page - 1) * per_page).limit(per_page).all()

        history = []
        for txn in transactions:
            history.append({
                "transaction_id": txn.transaction_id,
                "ride_id": txn.ride_id,
                "amount": str(txn.amount),
                "payment_method_id": txn.payment_method_id,
                "status": txn.status,
                "timestamp": txn.timestamp.isoformat()
            })

        return jsonify({
            "page": page,
            "per_page": per_page,
            "total": total,
            "transactions": history
        }), 200

    except SQLAlchemyError as e:
        logger.error(f"Database error fetching transaction history for user {user.id}: {e}")
        return jsonify({"error": "Internal server error."}), 500
    except Exception as e:
        logger.exception(f"Unexpected error fetching transaction history: {e}")
        return jsonify({"error": "Internal server error."}), 500


@payments_bp.route('/cost-sharing/<int:ride_id>', methods=['GET'])
@requires_auth
def get_cost_sharing(ride_id: int):
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required."}), 401

    db: Session = get_db_session()
    try:
        ride: Optional[Ride] = get_ride_by_id(db, ride_id)
        if not ride:
            return jsonify({"error": "Ride not found."}), 404

        if user.id not in [p.id for p in ride.participants]:
            return jsonify({"error": "User is not a participant of the ride."}), 403

        shares = calculate_cost_sharing(ride)
        # Format shares as user_id -> string decimal for JSON serialization
        formatted_shares = {str(uid): str(amount) for uid, amount in shares.items()}

        return jsonify({
            "ride_id": ride_id,
            "cost_sharing": formatted_shares
        }), 200

    except SQLAlchemyError as e:
        logger.error(f"Database error fetching cost sharing for ride {ride_id}: {e}")
        return jsonify({"error": "Internal server error."}), 500
    except Exception as e:
        logger.exception(f"Unexpected error fetching cost sharing: {e}")
        return jsonify({"error": "Internal server error."}), 500