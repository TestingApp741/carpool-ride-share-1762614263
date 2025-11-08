import { io } from "https://cdn.socket.io/4.5.4/socket.io.esm.min.js";

const App = (() => {
  // Configuration and state
  const config = {
    wsUrl: null,
    authToken: null,
    reconnectInterval: 3000,
    maxReconnectAttempts: 10,
    mapboxAccessToken: null,
    apiBaseUrl: null,
  };

  let socket = null;
  let reconnectAttempts = 0;
  let reconnectTimeoutId = null;

  // DOM Elements cache
  const dom = {
    messageList: null,
    messageForm: null,
    messageInput: null,
    rideMapContainer: null,
    joinRideButton: null,
    notificationsContainer: null,
    userProfileMenu: null,
    logoutButton: null,
    loadingSpinner: null,
  };

  // Map and tracking state
  let map = null;
  let userMarker = null;
  let rideRouteLayerId = null;
  let liveTrackingRoom = null;

  // Utility: Log with prefix
  const log = (...args) => console.log("[App]", ...args);

  // Utility: Show notification message
  const notify = (message, type = "info", timeout = 5000) => {
    if (!dom.notificationsContainer) return;
    const notif = document.createElement("div");
    notif.className = `notification notification-${type}`;
    notif.textContent = message;
    dom.notificationsContainer.appendChild(notif);
    setTimeout(() => {
      notif.classList.add("fade-out");
      notif.addEventListener("transitionend", () => notif.remove());
    }, timeout);
  };

  // Utility: Throttle function calls
  const throttle = (func, limit) => {
    let inThrottle;
    return function () {
      const args = arguments;
      const context = this;
      if (!inThrottle) {
        func.apply(context, args);
        inThrottle = true;
        setTimeout(() => (inThrottle = false), limit);
      }
    };
  };

  // Initialize WebSocket connection with reconnection logic
  const initWebSocket = () => {
    if (!config.wsUrl || !config.authToken) {
      log("WebSocket URL or auth token missing, cannot connect.");
      return;
    }

    socket = io(config.wsUrl, {
      auth: { token: config.authToken },
      transports: ["websocket"],
      reconnection: false,
    });

    socket.on("connect", () => {
      log("WebSocket connected");
      reconnectAttempts = 0;
      if (liveTrackingRoom) {
        socket.emit("join_tracking_room", liveTrackingRoom);
      }
    });

    socket.on("disconnect", (reason) => {
      log("WebSocket disconnected:", reason);
      if (reason !== "io client disconnect") {
        attemptReconnect();
      }
    });

    socket.on("connect_error", (error) => {
      log("WebSocket connection error:", error.message);
      attemptReconnect();
    });

    socket.on("message", handleIncomingMessage);
    socket.on("ride_update", handleRideUpdate);
    socket.on("tracking_update", handleTrackingUpdate);
    socket.on("notification", handleNotification);
  };

  // Attempt to reconnect with exponential backoff capped at max attempts
  const attemptReconnect = () => {
    if (reconnectAttempts >= config.maxReconnectAttempts) {
      notify("Unable to reconnect to server. Please refresh the page.", "error", 10000);
      return;
    }
    reconnectAttempts++;
    const delay = config.reconnectInterval * reconnectAttempts;
    log(`Attempting reconnect #${reconnectAttempts} in ${delay}ms`);
    reconnectTimeoutId = setTimeout(() => {
      if (socket) {
        socket.connect();
      }
    }, delay);
  };

  // Handle incoming chat messages
  const handleIncomingMessage = (data) => {
    if (!data || !data.message || !dom.messageList) return;
    const msgEl = document.createElement("li");
    msgEl.className = "chat-message";
    msgEl.textContent = `${data.sender}: ${data.message}`;
    dom.messageList.appendChild(msgEl);
    dom.messageList.scrollTop = dom.messageList.scrollHeight;
  };

  // Handle ride status or details update
  const handleRideUpdate = (data) => {
    if (!data) return;
    log("Ride update received:", data);
    // Update UI elements accordingly
    // For example, update ride status badge, passenger list, etc.
    // This depends on the page context and DOM structure
    // Example:
    const rideStatusEl = document.querySelector("#ride-status");
    if (rideStatusEl && data.status) {
      rideStatusEl.textContent = data.status;
      rideStatusEl.className = `ride-status ride-status-${data.status.toLowerCase()}`;
    }
    // Update passenger list if provided
    if (data.passengers && Array.isArray(data.passengers)) {
      const passengerListEl = document.querySelector("#passenger-list");
      if (passengerListEl) {
        passengerListEl.innerHTML = "";
        data.passengers.forEach((p) => {
          const li = document.createElement("li");
          li.textContent = p.name || "Unknown";
          passengerListEl.appendChild(li);
        });
      }
    }
  };

  // Handle live GPS tracking updates
  const handleTrackingUpdate = (data) => {
    if (!data || !data.latitude || !data.longitude) return;
    if (!map) return;

    const { latitude, longitude } = data;
    const lngLat = [longitude, latitude];

    if (!userMarker) {
      userMarker = new mapboxgl.Marker({ color: "#007cbf" })
        .setLngLat(lngLat)
        .addTo(map);
    } else {
      userMarker.setLngLat(lngLat);
    }

    // Optionally center map on user location with throttling
    throttledCenterMap(lngLat);
  };

  // Throttled map centering to avoid jank
  const throttledCenterMap = throttle((lngLat) => {
    if (map) {
      map.easeTo({ center: lngLat, duration: 1000 });
    }
  }, 2000);

  // Handle generic notifications from server
  const handleNotification = (data) => {
    if (!data || !data.message) return;
    notify(data.message, data.type || "info");
  };

  // Send chat message via WebSocket
  const sendMessage = (message) => {
    if (!socket || !message || message.trim() === "") return;
    socket.emit("message", { message: message.trim() });
  };

  // Initialize map with Mapbox GL JS
  const initMap = () => {
    if (!config.mapboxAccessToken || !dom.rideMapContainer) return;

    mapboxgl.accessToken = config.mapboxAccessToken;
    map = new mapboxgl.Map({
      container: dom.rideMapContainer,
      style: "mapbox://styles/mapbox/streets-v11",
      center: [-122.4194, 37.7749], // Default to San Francisco
      zoom: 12,
    });

    map.addControl(new mapboxgl.NavigationControl());

    map.on("load", () => {
      log("Map loaded");
      // Optionally load route or other layers here
    });
  };

  // Load ride route on map from GeoJSON or coordinates array
  const loadRideRoute = (routeCoordinates) => {
    if (!map || !Array.isArray(routeCoordinates) || routeCoordinates.length === 0) return;

    if (map.getSource("ride-route")) {
      map.getSource("ride-route").setData({
        type: "Feature",
        geometry: {
          type: "LineString",
          coordinates: routeCoordinates,
        },
      });
    } else {
      map.addSource("ride-route", {
        type: "geojson",
        data: {
          type: "Feature",
          geometry: {
            type: "LineString",
            coordinates: routeCoordinates,
          },
        },
      });

      map.addLayer({
        id: "ride-route",
        type: "line",
        source: "ride-route",
        layout: {
          "line-join": "round",
          "line-cap": "round",
        },
        paint: {
          "line-color": "#007cbf",
          "line-width": 5,
        },
      });
    }

    // Fit map bounds to route
    const bounds = routeCoordinates.reduce(
      (b, coord) => b.extend(coord),
      new mapboxgl.LngLatBounds(routeCoordinates[0], routeCoordinates[0])
    );
    map.fitBounds(bounds, { padding: 50 });
  };

  // Join live tracking room for a specific ride
  const joinLiveTracking = (rideId) => {
    if (!socket || !rideId) return;
    liveTrackingRoom = `ride_tracking_${rideId}`;
    socket.emit("join_tracking_room", liveTrackingRoom);
    log(`Joined live tracking room: ${liveTrackingRoom}`);
  };

  // Leave live tracking room
  const leaveLiveTracking = () => {
    if (!socket || !liveTrackingRoom) return;
    socket.emit("leave_tracking_room", liveTrackingRoom);
    log(`Left live tracking room: ${liveTrackingRoom}`);
    liveTrackingRoom = null;
  };

  // Bind UI event listeners
  const bindUIEvents = () => {
    if (dom.messageForm && dom.messageInput) {
      dom.messageForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const msg = dom.messageInput.value;
        if (msg.trim() === "") return;
        sendMessage(msg);
        dom.messageInput.value = "";
      });
    }

    if (dom.joinRideButton) {
      dom.joinRideButton.addEventListener("click", async () => {
        const rideId = dom.joinRideButton.dataset.rideId;
        if (!rideId) return;
        try {
          dom.joinRideButton.disabled = true;
          dom.joinRideButton.textContent = "Joining...";
          const response = await fetch(`${config.apiBaseUrl}/rides/${rideId}/join`, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Authorization: `Bearer ${config.authToken}`,
            },
          });
          if (!response.ok) {
            const errorData = await response.json();
            notify(errorData.message || "Failed to join ride", "error");
          } else {
            notify("Successfully joined the ride", "success");
            // Optionally refresh ride details or UI
            window.location.reload();
          }
        } catch (err) {
          notify("Network error while joining ride", "error");
          log("Join ride error:", err);
        } finally {
          dom.joinRideButton.disabled = false;
          dom.joinRideButton.textContent = "Join Ride";
        }
      });
    }

    if (dom.logoutButton) {
      dom.logoutButton.addEventListener("click", async () => {
        try {
          const response = await fetch(`${config.apiBaseUrl}/auth/logout`, {
            method: "POST",
            headers: {
              Authorization: `Bearer ${config.authToken}`,
            },
          });
          if (response.ok) {
            window.location.href = "/login";
          } else {
            notify("Logout failed", "error");
          }
        } catch (err) {
          notify("Network error during logout", "error");
          log("Logout error:", err);
        }
      });
    }
  };

  // Cache DOM elements for later use
  const cacheDOMElements = () => {
    dom.messageList = document.querySelector("#message-list");
    dom.messageForm = document.querySelector("#message-form");
    dom.messageInput = document.querySelector("#message-input");
    dom.rideMapContainer = document.querySelector("#ride-map");
    dom.joinRideButton = document.querySelector("#join-ride-btn");
    dom.notificationsContainer = document.querySelector("#notifications");
    dom.userProfileMenu = document.querySelector("#user-profile-menu");
    dom.logoutButton = document.querySelector("#logout-btn");
    dom.loadingSpinner = document.querySelector("#loading-spinner");
  };

  // Initialize the app with config options
  const init = (options) => {
    if (!options) throw new Error("Initialization options are required");

    config.wsUrl = options.wsUrl || null;
    config.authToken = options.authToken || null;
    config.mapboxAccessToken = options.mapboxAccessToken || null;
    config.apiBaseUrl = options.apiBaseUrl || "";

    cacheDOMElements();
    bindUIEvents();
    initWebSocket();
    initMap();

    // If on ride detail page with route data, load route
    if (options.rideRouteCoordinates && Array.isArray(options.rideRouteCoordinates)) {
      loadRideRoute(options.rideRouteCoordinates);
    }

    // If live tracking ride ID provided, join tracking room
    if (options.liveTrackingRideId) {
      joinLiveTracking(options.liveTrackingRideId);
    }

    log("App initialized");
  };

  // Cleanup on page unload
  const cleanup = () => {
    if (socket) {
      socket.disconnect();
      socket = null;
    }
    if (reconnectTimeoutId) {
      clearTimeout(reconnectTimeoutId);
      reconnectTimeoutId = null;
    }
  };

  // Public API
  return {
    init,
    cleanup,
    sendMessage,
    joinLiveTracking,
    leaveLiveTracking,
  };
})();

// Auto-initialize if global config is present
document.addEventListener("DOMContentLoaded", () => {
  if (window.CARPOOL_APP_CONFIG) {
    try {
      App.init(window.CARPOOL_APP_CONFIG);
    } catch (err) {
      console.error("Failed to initialize app:", err);
    }
  }
});

window.addEventListener("beforeunload", () => {
  App.cleanup();
});

export default App;