"""HTTP-контракт API экспресс-доставки Яндекса (v2)."""

import httpx


class YandexDeliveryClient:
    base_url = "https://b2b.taxi.yandex.net/b2b/cargo/integration/v2/"

    def __init__(self, http: httpx.Client):
        self.http = http

    @classmethod
    def connect(cls, oauth_token: str, *, transport: httpx.BaseTransport | None = None):
        if not oauth_token.strip():
            raise ValueError("Для API Яндекс Доставки нужен OAuth-токен.")
        return cls(httpx.Client(
            base_url=cls.base_url,
            headers={"Authorization": f"Bearer {oauth_token}", "Accept-Language": "ru"},
            timeout=10,
            transport=transport,
        ))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def _request(self, method, path, *, params=None, body=None):
        response = self.http.request(method, path, params=params, json=body)
        response.raise_for_status()
        return response.json()

    def offers(self, body):
        return self._request("POST", "offers/calculate", body=body)

    def create(self, request_id, body):
        return self._request("POST", "claims/create", params={"request_id": request_id}, body=body)

    def info(self, claim_id):
        return self._request("POST", "claims/info", params={"claim_id": claim_id})

    def accept(self, claim_id, version):
        return self._request("POST", "claims/accept", params={"claim_id": claim_id}, body={"version": version})

    def cancel_info(self, claim_id):
        return self._request("POST", "claims/cancel-info", params={"claim_id": claim_id})

    def cancel(self, claim_id, version, cancel_state):
        return self._request("POST", "claims/cancel", params={"claim_id": claim_id}, body={
            "version": version, "cancel_state": cancel_state,
        })

    def tracking_links(self, claim_id):
        return self._request("GET", "claims/tracking-links", params={"claim_id": claim_id})

    def journal(self, cursor=None):
        return self._request("POST", "claims/journal", body={"cursor": cursor} if cursor else {})


class DeliveryAddressNotFound(Exception):
    pass


def saved_credentials(config):
    from payments.secrets import decrypt

    return decrypt(config.yandex_credentials)


def can_use_yandex(config, site):
    from payments.receipt import parse_contact

    credentials = saved_credentials(config)
    return bool(credentials.get("token") and credentials.get("geocoder_key") and site.address and site.email
                and parse_contact(site.phone) and "@" not in site.phone)


def geocode_address(address, key):
    response = httpx.get(
        "https://geocode-maps.yandex.ru/v1/",
        params={"apikey": key, "geocode": address, "format": "json", "lang": "ru_RU", "results": 1},
        timeout=5,
    )
    response.raise_for_status()
    try:
        feature = response.json()["response"]["GeoObjectCollection"]["featureMember"][0]["GeoObject"]
        metadata = feature["metaDataProperty"]["GeocoderMetaData"]
        if metadata["kind"] == "house" and metadata["precision"] == "exact":
            longitude, latitude = map(float, feature["Point"]["pos"].split())
            if -180 <= longitude <= 180 and -90 <= latitude <= 90:
                return {"fullname": metadata["text"], "coordinates": [longitude, latitude]}
    except (ValueError, KeyError, TypeError, IndexError):
        pass
    raise DeliveryAddressNotFound
