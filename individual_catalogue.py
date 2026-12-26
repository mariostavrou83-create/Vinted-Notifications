"""A single public guest session per market with thread-local HTTP clients.

Only the anonymous catalogue poller uses this coordinator. No seller or
buying account is involved. Workers do not share mutable requests sessions.
"""
import threading

from pyVintedVN.requester import Requester


class GuestCatalogue:
    def __init__(self):
        self.lock = threading.Lock()
        self.markets = {}

    def requester(self):
        return _Worker(self)


class _Worker(Requester):
    def __init__(self, catalogue):
        self.catalogue = catalogue
        self.generation = None
        super().__init__(shared_config=True)

    def set_cookies(self):
        # One handshake per guest session, even if multiple workers see a
        # genuine expiry together. The ordinary requester checks the shared
        # provider deadline before both the handshake and the catalogue GET.
        with self.catalogue.lock:
            key = self.locale
            settings = self._session_config, tuple(sorted(self.session.proxies.items()))
            current = self.catalogue.markets.get(key)
            if current is not None:
                config, generation, headers, cookies = current
                cookies.clear_expired_cookies()
                if (config == settings and self.generation is not generation
                        and cookies.get("access_token_web")):
                    self.session.cookies = cookies.copy()
                    self.HEADER = headers.copy()
                    self.session.headers.update(self.HEADER)
                    self.generation = generation
                    return
                del self.catalogue.markets[key]
            super().set_cookies()
            self.generation = object()
            self.catalogue.markets[key] = (
                settings, self.generation, self.HEADER.copy(), self.session.cookies.copy(),
            )
