"use strict";

// The mobile module shell: prove the device credential works by
// reading the instance status, and keep the service worker (which
// is the auto-update channel) registered and current.

function setText(id, text) {
  document.getElementById(id).textContent = text;
}

function refreshStatus() {
  fetch("/mobile/api/status", { credentials: "same-origin" })
    .then(function (resp) {
      if (resp.status === 401) {
        setText("status", "not paired");
        setText(
          "detail",
          "This device has no pairing with the instance. Scan the QR " +
            "code on the computer's dashboard to pair it."
        );
        return null;
      }
      return resp.json();
    })
    .then(function (data) {
      if (!data) return;
      setText("instance", data.instance);
      setText("status", "paired — instance reachable");
      setText("version", data.module_version);
      setText(
        "detail",
        "Device " + data.device.id + " · paired " +
          new Date(data.device.created_at * 1000).toLocaleString()
      );
    })
    .catch(function () {
      setText("status", "instance unreachable");
      setText(
        "detail",
        "The module only works on your local network/WiFi — check " +
          "this phone is on the same network as the computer."
      );
    });
}

if ("serviceWorker" in navigator) {
  navigator.serviceWorker
    .register("/mobile/sw.js", { scope: "/mobile/" })
    .catch(function () {
      /* The module still works without the worker; it just will not
         auto-update in the background. */
    });
}

refreshStatus();
