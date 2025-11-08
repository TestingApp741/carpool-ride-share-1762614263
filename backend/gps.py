import logging
import time
from typing import Dict, Optional, List, Tuple

import requests
from flask import Blueprint, request, jsonify, current_app, abort
from flask_socketio import SocketIO, emit, join_room, leave_room

from backend.auth import requires_auth, get_current_user
from backend.rides import get_ride_by_id, update_ride_route, Ride
from backend.messaging import notify_ride_participants
from backend.database import get_db_session

# Initialize Flask Blueprint for GPS module
gps_bp = Blueprint('gps', __name__, url_prefix='/gps')

# Initialize SocketIO for real-time communication (assumed initialized in app.py)
socketio: SocketIO = current_app.extensions.get('socketio')
if socketio is None:
    raise RuntimeError("SocketIO instance not found in Flask app extensions")

# Logger setup
logger = logging.getLogger(__name__)

# Constants for external map service API
MAP_SERVICE_BASE_URL = "https://maps.googleapis.com/maps/api"
MAP_SERVICE_API_KEY = current_app.config.get('MAP_SERVICE_API_KEY')

if not MAP_SERVICE_API_KEY:
    logger.warning("MAP_SERVICE_API_KEY not configured; external map service calls will fail")


class MapServiceError(Exception):
    """Custom exception for map service errors."""


class MapServiceFacade:
    """
    Facade for interacting with external map service APIs.
    Supports route optimization and geocoding.
    """

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.session = requests.Session()

    def optimize_route(self, waypoints: List[Tuple[float, float]]) -> Dict:
        """
        Calls external map service to optimize route given waypoints.
        Returns optimized route data including ordered waypoints and route polyline.
        """
        if not waypoints or len(waypoints) < 2:
            raise ValueError("At least two waypoints are required for route optimization")

        try:
            origin = f"{waypoints[0][0]},{waypoints[0][1]}"
            destination = f"{waypoints[-1][0]},{waypoints[-1][1]}"
            intermediate = waypoints[1:-1]
            waypoints_str = '|'.join(f"{lat},{lng}" for lat, lng in intermediate)

            params = {
                "origin": origin,
                "destination": destination,
                "waypoints": f"optimize:true|{waypoints_str}" if intermediate else "",
                "key": self.api_key,
                "mode": "driving",
            }

            url = f"{MAP_SERVICE_BASE_URL}/directions/json"
            response = self.session.get(url, params=params, timeout=5)
            response.raise_for_status()
            data = response.json()

            if data.get("status") != "OK":
                raise MapServiceError(f"Map service error: {data.get('status')} - {data.get('error_message')}")

            route = data["routes"][0]
            optimized_order = route.get("waypoint_order", list(range(len(waypoints) - 2)))
            optimized_waypoints = [waypoints[0]] + [intermediate[i] for i in optimized_order] + [waypoints[-1]]

            return {
                "optimized_waypoints": optimized_waypoints,
                "overview_polyline": route.get("overview_polyline", {}).get("points", ""),
                "legs": route.get("legs", []),
                "summary": route.get("summary", ""),
            }

        except (requests.RequestException, KeyError, IndexError) as e:
            logger.error(f"Failed to optimize route: {e}")
            raise MapServiceError("Failed to optimize route due to external service error") from e

    def geocode(self, address: str) -> Optional[Dict[str, float]]:
        """
        Geocode an address string to latitude and longitude.
        Returns dict with 'lat' and 'lng' or None if not found.
        """
        try:
            params = {"address": address, "key": self.api_key}
            url = f"{MAP_SERVICE_BASE_URL}/geocode/json"
            response = self.session.get(url, params=params, timeout=5)
            response.raise_for_status()
            data = response.json()

            if data.get("status") != "OK" or not data.get("results"):
                return None

            location = data["results"][0]["geometry"]["location"]
            return {"lat": location["lat"], "lng": location["lng"]}

        except requests.RequestException as e:
            logger.error(f"Geocoding failed for address '{address}': {e}")
            return None


map_service = MapServiceFacade(MAP_SERVICE_API_KEY)


# In-memory store for live tracking sessions: ride_id -> dict(user_id -> last_location)
_live_tracking_sessions: Dict[int, Dict[int, Dict[str, float]]] = {}


@gps_bp.route('/route/optimize', methods=['POST'])
@requires_auth
def optimize_route():
    """
    Optimize a route for a ride given waypoints.
    Expects JSON payload:
    {
        "ride_id": int,
        "waypoints": [{"lat": float, "lng": float}, ...]
    }
    Returns optimized route details.
    """
    user = get_current_user()
    data = request.get_json(force=True)

    ride_id = data.get("ride_id")
    waypoints = data.get("waypoints")

    if not ride_id or not isinstance(waypoints, list) or len(waypoints) < 2:
        return jsonify({"error": "Invalid input: ride_id and at least two waypoints required"}), 400

    # Validate waypoints format
    try:
        parsed_waypoints = [(float(wp["lat"]), float(wp["lng"])) for wp in waypoints]
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Waypoints must be list of objects with 'lat' and 'lng' floats"}), 400

    # Verify ride exists and user is authorized (driver or passenger)
    ride: Optional[Ride] = get_ride_by_id(ride_id)
    if not ride:
        return jsonify({"error": "Ride not found"}), 404

    if user.id not in ride.participant_user_ids:
        return jsonify({"error": "User not authorized for this ride"}), 403

    try:
        optimized_data = map_service.optimize_route(parsed_waypoints)
    except MapServiceError as e:
        return jsonify({"error": str(e)}), 502

    # Update ride route in DB asynchronously or synchronously here
    try:
        update_ride_route(ride_id, optimized_data["optimized_waypoints"], optimized_data["overview_polyline"])
    except Exception as e:
        logger.error(f"Failed to update ride route for ride {ride_id}: {e}")

    return jsonify({
        "ride_id": ride_id,
        "optimized_waypoints": [
            {"lat": lat, "lng": lng} for lat, lng in optimized_data["optimized_waypoints"]
        ],
        "overview_polyline": optimized_data["overview_polyline"],
        "summary": optimized_data["summary"],
        "legs": optimized_data["legs"],
    })


@gps_bp.route('/geocode', methods=['GET'])
@requires_auth
def geocode_address():
    """
    Geocode an address query parameter to lat/lng.
    Query param: address
    """
    address = request.args.get("address", "").strip()
    if not address:
        return jsonify({"error": "Missing 'address' query parameter"}), 400

    location = map_service.geocode(address)
    if location is None:
        return jsonify({"error": "Address not found"}), 404

    return jsonify({"address": address, "location": location})


@gps_bp.route('/tracking/start', methods=['POST'])
@requires_auth
def start_live_tracking():
    """
    Start live GPS tracking for a ride.
    Payload:
    {
        "ride_id": int
    }
    """
    user = get_current_user()
    data = request.get_json(force=True)
    ride_id = data.get("ride_id")

    if not ride_id:
        return jsonify({"error": "Missing ride_id"}), 400

    ride: Optional[Ride] = get_ride_by_id(ride_id)
    if not ride:
        return jsonify({"error": "Ride not found"}), 404

    if user.id not in ride.participant_user_ids:
        return jsonify({"error": "User not authorized for this ride"}), 403

    # Initialize tracking session if not exists
    if ride_id not in _live_tracking_sessions:
        _live_tracking_sessions[ride_id] = {}

    # Add user to tracking session with empty last location
    _live_tracking_sessions[ride_id][user.id] = {}

    # Join SocketIO room for this ride to receive updates
    join_room(f"ride_{ride_id}")

    logger.info(f"User {user.id} started live tracking for ride {ride_id}")
    return jsonify({"message": "Live tracking started", "ride_id": ride_id})


@gps_bp.route('/tracking/stop', methods=['POST'])
@requires_auth
def stop_live_tracking():
    """
    Stop live GPS tracking for a ride.
    Payload:
    {
        "ride_id": int
    }
    """
    user = get_current_user()
    data = request.get_json(force=True)
    ride_id = data.get("ride_id")

    if not ride_id:
        return jsonify({"error": "Missing ride_id"}), 400

    if ride_id in _live_tracking_sessions and user.id in _live_tracking_sessions[ride_id]:
        del _live_tracking_sessions[ride_id][user.id]
        if not _live_tracking_sessions[ride_id]:
            del _live_tracking_sessions[ride_id]

    leave_room(f"ride_{ride_id}")

    logger.info(f"User {user.id} stopped live tracking for ride {ride_id}")
    return jsonify({"message": "Live tracking stopped", "ride_id": ride_id})


@socketio.on('gps_update')
@requires_auth
def handle_gps_update(data):
    """
    Handle incoming GPS location updates from clients via WebSocket.
    Expected data:
    {
        "ride_id": int,
        "lat": float,
        "lng": float,
        "timestamp": int (optional, epoch ms)
    }
    Broadcasts location update to other participants in the ride.
    """
    user = get_current_user()
    ride_id = data.get("ride_id")
    lat = data.get("lat")
    lng = data.get("lng")
    timestamp = data.get("timestamp", int(time.time() * 1000))

    if not all([ride_id, lat, lng]):
        emit('error', {'error': 'Missing ride_id, lat, or lng in GPS update'})
        return

    # Validate ride and user participation
    ride: Optional[Ride] = get_ride_by_id(ride_id)
    if not ride:
        emit('error', {'error': 'Ride not found'})
        return

    if user.id not in ride.participant_user_ids:
        emit('error', {'error': 'User not authorized for this ride'})
        return

    # Update in-memory tracking data
    if ride_id not in _live_tracking_sessions:
        _live_tracking_sessions[ride_id] = {}

    _live_tracking_sessions[ride_id][user.id] = {
        "lat": lat,
        "lng": lng,
        "timestamp": timestamp,
    }

    # Broadcast to other participants except sender
    emit('gps_update', {
        "user_id": user.id,
        "lat": lat,
        "lng": lng,
        "timestamp": timestamp,
    }, room=f"ride_{ride_id}", include_self=False)

    logger.debug(f"Received GPS update from user {user.id} for ride {ride_id}: ({lat}, {lng})")


@gps_bp.route('/tracking/status/<int:ride_id>', methods=['GET'])
@requires_auth
def get_live_tracking_status(ride_id: int):
    """
    Get current live GPS locations of all participants in a ride.
    """
    user = get_current_user()
    ride: Optional[Ride] = get_ride_by_id(ride_id)
    if not ride:
        return jsonify({"error": "Ride not found"}), 404

    if user.id not in ride.participant_user_ids:
        return jsonify({"error": "User not authorized for this ride"}), 403

    participants_locations = _live_tracking_sessions.get(ride_id, {})

    # Return locations excluding users without location data
    locations = {
        str(uid): loc for uid, loc in participants_locations.items() if loc
    }

    return jsonify({
        "ride_id": ride_id,
        "locations": locations,
    })


# Register blueprint in app.py or main application factory as:
# app.register_blueprint(gps_bp)
# socketio.init_app(app)  # Ensure socketio is initialized with Flask app

# End of backend/gps.py module