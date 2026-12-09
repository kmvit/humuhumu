"""Explicit tenant scope for the original single-venue regression suite."""
from evotor_queue.cloud_queue import Queue as UnscopedQueue

class Queue(UnscopedQueue):
    def __init__(self, path):
        super().__init__(path)
        self.register_venue({'venue_id':'demo.padacha.ru','venue_host':'demo.padacha.ru','venue_name':'Demo'})
    def transact(self, action, body, *, venue='demo.padacha.ru'):
        return super().transact(action, body, venue=venue)
    def command_status(self, cid, *, venue='demo.padacha.ru'):
        return super().command_status(cid, venue=venue)
