// Older releases cached public images and warehouse documents together.
self.addEventListener("activate", (event) => {
  event.waitUntil(caches.delete("media-images"));
});
