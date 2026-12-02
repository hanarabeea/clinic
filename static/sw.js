// DigiClinic: the minimum a phone needs to install the site as an app. Nothing is cached (pages hold medical data):
// every request goes to the server as usual.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
