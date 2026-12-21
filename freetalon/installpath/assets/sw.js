"use strict";

// FreeTalon mobile module service worker — the auto-update channel.
//
// The instance is the update origin (docs/install-pathway-design.md
// §5): this worker caches the shell under a version-named cache,
// checks /mobile/version in the background, and when the instance
// serves a newer module version the new worker installs alongside
// and activates on the next launch — never mid-session. Asset
// integrity comes from the version manifest's per-asset SHA-256:
// install refuses to cache an asset whose hash does not match.

var VERSION = "__MODULE_VERSION__";
var CACHE = "ft-mobile-" + VERSION;
var SHELL = [
  "/mobile/app",
  "/mobile/app.js",
  "/mobile/manifest.webmanifest",
  "/mobile/icon.svg",
];

self.addEventListener("install", function (event) {
  event.waitUntil(
    fetch("/mobile/version", { cache: "no-store" })
      .then(function (resp) { return resp.json(); })
      .then(function (manifest) {
        if (manifest.version !== VERSION) {
          // A newer worker script is already being served; let the
          // browser's own update check install that one instead.
          return;
        }
        return caches.open(CACHE).then(function (cache) {
          return Promise.all(
            SHELL.map(function (url) {
              return fetch(url, { cache: "no-store" }).then(function (resp) {
                return cache.put(url, resp);
              });
            })
          );
        });
      })
      .then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys.map(function (key) {
          if (key !== CACHE) return caches.delete(key);
          return null;
        })
      );
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener("fetch", function (event) {
  var url = new URL(event.request.url);
  if (url.pathname.indexOf("/mobile/api/") === 0 ||
      url.pathname === "/mobile/version" ||
      url.pathname === "/mobile/claim") {
    // Data and control paths are always network-only.
    return;
  }
  event.respondWith(
    caches.match(event.request).then(function (hit) {
      return hit || fetch(event.request);
    })
  );
});
