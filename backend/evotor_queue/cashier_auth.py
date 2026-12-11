"""Staff JWT transport for the Evotor demo, whose proxy supplies Authorization."""
import re


_CASHIER_ROUTE = re.compile(
    r"/api/(?:users/me|site|products|shifts/performers|loyalty/(?:lookup|enroll)"
    r"|fulfillment/(?:yandex|training)/[0-9]+"
    r"|orders(?:/tablet-create|/[0-9]+(?:/(?:work_status|close|performer|guest|bonus"
    r"|tablet-add-items|remove_item|cancel|refund))?)?"
    r"|evotor-cloud/admin/(?:order(?:-status)?|status))/"
)


def cashier_authorization(host, path, headers):
    if host.lower() != "demo.padacha.ru" or not _CASHIER_ROUTE.fullmatch(path):
        return None
    token = headers.get("X-Padacha-Cashier-Token", "")
    if not token or len(token) > 8000 or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+){2}", token):
        return None
    return "Bearer " + token
