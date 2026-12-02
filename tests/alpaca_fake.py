"""A scripted stand-in for the Alpaca order endpoints (httpx.post / get /
delete). One order; every response is scripted so a test can say exactly what
the broker did. Nothing here touches the network."""

import httpx

NEW = {"status": "new", "filled_qty": "0"}
FILLED = {"status": "filled", "filled_qty": "10", "filled_avg_price": "100.5"}
CANCELED = {"status": "canceled", "filled_qty": "0"}


def _seq(value):
    if value is None:
        return []
    if isinstance(value, tuple) and value and isinstance(value[0], int):
        return [value]  # one (status, body) response
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _pick(seq: list):
    return seq.pop(0) if len(seq) > 1 else seq[0]


class FakeAlpaca:
    """gets: bodies for GET /v2/orders/{id} (an Exception instance is raised).
    after_delete: bodies used once a DELETE has been received.
    post: the submit response(s): None (accepted, id 'alp-1'), an Exception
    instance (raised), or (status, body-or-text).
    lookup: responses for GET /v2/orders:by_client_order_id, same shapes
    (default: 404). delete_statuses: DELETE status codes in order.
    Each list repeats its last entry."""

    def __init__(
        self,
        gets=(NEW,),
        *,
        after_delete=None,
        delete_statuses=(204,),
        delete_raises=False,
        post=None,
        lookup=((404, {}),),
    ):
        self.gets = _seq(gets)
        self.after_delete = _seq(after_delete)
        self.delete_statuses = _seq(delete_statuses)
        self.delete_raises = delete_raises
        self.post_script = _seq(post) or [None]
        self.lookup_script = _seq(lookup)
        self.deleted = False
        self.calls: list[tuple[str, str]] = []
        self.posted: list[dict] = []
        self.lookup_params: list[dict] = []
        self.post_timeouts: list = []

    def install(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        monkeypatch.setattr(httpx, "post", self.post)
        monkeypatch.setattr(httpx, "get", self.get)
        monkeypatch.setattr(httpx, "delete", self.delete)
        return self

    @staticmethod
    def _resp(url, status, body):
        if isinstance(body, str):
            return httpx.Response(status, text=body, request=httpx.Request("GET", url))
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    def post(self, url, *, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url))
        self.posted.append(json)
        self.post_timeouts.append(timeout)
        item = _pick(self.post_script)
        if isinstance(item, Exception):
            raise item
        if item is None:
            return self._resp(url, 200, {"id": "alp-1"})
        return self._resp(url, item[0], item[1])

    def get(self, url, *, params=None, headers=None, timeout=None):
        if "by_client_order_id" in url:
            self.calls.append(("LOOKUP", url))
            self.lookup_params.append(params or {})
            item = _pick(self.lookup_script)
            if isinstance(item, Exception):
                raise item
            return self._resp(url, item[0], item[1])
        self.calls.append(("GET", url))
        script = self.after_delete if self.deleted and self.after_delete else self.gets
        item = _pick(script)
        if isinstance(item, Exception):
            raise item
        return self._resp(url, 200, item)

    def delete(self, url, *, headers=None, timeout=None):
        self.calls.append(("DELETE", url))
        if self.delete_raises:
            raise httpx.ConnectError("down")
        self.deleted = True
        return self._resp(url, _pick(self.delete_statuses), {})

    def verbs(self):
        return [v for v, _ in self.calls]
